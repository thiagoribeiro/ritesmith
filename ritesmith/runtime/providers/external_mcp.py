"""Import explicitly classified MCP tools into both execution surfaces.

The upstream session lives on an I/O thread: async MCP callers, Lua/Luau host
functions and generation probes all use the same client without nesting event
loops or starting another model. No retry of a dispatched tool call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout

from ritesmith.config import ExternalMCPConfig, get_settings
from ritesmith.plugin_api import HostFunctionDef, MCPToolDef, ToolProvider
from ritesmith.schemas.artifact import RiskLevel

log = logging.getLogger(__name__)
_MAX_PAGES = 20
_MAX_RESULT_BYTES = 512 * 1024
_TIMEOUT = 20.0


class RemoteMCP:
    def __init__(self, config: ExternalMCPConfig):
        self.config = config
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._session = None

    async def _own(self):
        from mcp import ClientSession

        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        if self.config.transport == "sse":
            from mcp.client.sse import sse_client

            transport = sse_client(self.config.url, headers=self.config.headers, timeout=5)
        else:
            from mcp.client.streamable_http import streamablehttp_client

            transport = streamablehttp_client(
                self.config.url, headers=self.config.headers, timeout=5
            )
        try:
            async with (
                transport as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await asyncio.wait_for(session.initialize(), timeout=8)
                self._session = session
                self._ready.set()
                await self._stop.wait()
        finally:
            self._session = None
            self._ready.set()

    def _run(self):
        try:
            asyncio.run(self._own())
        except Exception:
            # Client exceptions may include authorization headers or signed URLs.
            log.warning("external MCP session ended: %s", self.config.name)
        finally:
            self._ready.set()

    def _request(self, operation: Callable):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._ready.clear()
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name=f"mcp-{self.config.name}"
                )
                self._thread.start()
            if not self._ready.wait(10) or self._session is None:
                raise RuntimeError(f"MCP {self.config.name} unavailable")
            loop, session = self._loop, self._session
            coro = operation(session)
            try:
                future = asyncio.run_coroutine_threadsafe(coro, loop)
            except RuntimeError:
                coro.close()
                raise RuntimeError(f"MCP {self.config.name} unavailable") from None
        try:
            return future.result(timeout=_TIMEOUT)
        except FutureTimeout:
            future.cancel()
            self.close()
            raise TimeoutError(f"MCP {self.config.name} timed out") from None
        except Exception:
            self.close()
            raise RuntimeError(f"MCP {self.config.name} request failed") from None

    def close(self):
        loop, stop, thread = self._loop, self._stop, self._thread
        if loop is not None and stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

    def list_tools(self):
        async def discover(session):
            tools = []
            cursor = None
            for _ in range(_MAX_PAGES):
                page = await session.list_tools(cursor=cursor)
                tools.extend(page.tools)
                cursor = page.nextCursor
                if not cursor:
                    return tools
            raise RuntimeError("MCP catalog page limit exceeded")

        return self._request(discover)

    def call(self, name: str, args: dict):
        async def invoke(session):
            return await session.call_tool(name, args)

        return self._request(invoke)


def _result_data(result) -> dict:
    if result.isError:
        raise RuntimeError("Upstream MCP tool returned an error")
    data = getattr(result, "structuredContent", None)
    if data is None:
        texts = [item.text for item in result.content if item.type == "text"]
        if not texts:
            raise RuntimeError("MCP tool returned no text or structured data")
        if sum(len(item.encode("utf-8")) for item in texts) > _MAX_RESULT_BYTES:
            raise RuntimeError("MCP tool result exceeds size limit")
        if len(texts) == 1:
            try:
                data = json.loads(texts[0])
            except ValueError:
                data = texts[0]
        else:
            data = texts
    output = {"data": data}
    # Incremental size accounting, without assembling an entire duplicate JSON buffer.
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).iterencode(output):
        size += len(chunk.encode("utf-8"))
        if size > _MAX_RESULT_BYTES:
            raise RuntimeError("MCP tool result exceeds size limit")
    return output


class ExternalMCPProvider(ToolProvider):
    profile = "readonly_network"
    risk_level = "low"
    side_effects = "external_read"

    def __init__(self, config: ExternalMCPConfig):
        self.config = config
        self.namespace = f"mcp_{config.name}"
        self.client = RemoteMCP(config)
        self._contracts: dict[str, dict] = {}
        self._remote_policies = config.policies
        self._policies = {policy.alias: policy for policy in self._remote_policies.values()}
        self._remote_names = {
            policy.alias: remote for remote, policy in self._remote_policies.items()
        }
        self._contract_only = False

    def discover(self):
        """Only locally configured tools enter the registry; annotations cannot grant access."""
        contracts = {}
        for tool in self.client.list_tools():
            policy = self._remote_policies.get(tool.name)
            if policy is None:
                continue
            alias = policy.alias
            annotations = getattr(tool, "annotations", None)
            if annotations and (
                (policy.effect == "read" and annotations.readOnlyHint is False)
                or (policy.effect != "destructive" and annotations.destructiveHint is True)
            ):
                log.warning("MCP tool contradicts local policy: %s.%s", self.namespace, alias)
                continue
            contracts[alias] = {
                "description": (
                    f"[{policy.effect}; profile={policy.profile}; risk={policy.risk}] "
                    + (tool.description or tool.name)[:1800]
                ),
                "input_schema": tool.inputSchema,
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "data": getattr(tool, "outputSchema", None) or {},
                    },
                    "required": ["data"],
                },
            }
        self._contracts = contracts

    def hydrate(self, registry: dict):
        """Copy the parent's discovered contracts into a spawned validation worker.

        Validation uses fixtures, not the live upstream. Only configured aliases
        may be hydrated; no new tools can be added by a generated artifact.
        """
        self._contract_only = True
        self._contracts = {
            alias: registry[f"{self.namespace}.{alias}"]
            for alias in self._policies
            if f"{self.namespace}.{alias}" in registry
        }

    def is_available(self) -> bool:
        return bool(self._contracts)

    def _invoke(self, alias: str, args: dict) -> dict:
        if self._contract_only:
            raise RuntimeError("External MCP validation requires a fixture")
        if alias not in self._contracts:
            raise RuntimeError("MCP tool not registered")
        from ritesmith.runtime.external_mcp_policy import execution_grants

        policy = self._policies[alias]
        if policy.risk == "critical":
            raise PermissionError("Critical external MCP capability denied")
        if policy.privileged and f"{self.namespace}.{alias}" not in execution_grants.get():
            raise PermissionError("External MCP capability requires execution authorization")
        return _result_data(self.client.call(self._remote_names[alias], args))

    def _host_callable(self, alias: str):
        def invoke(**args):
            return self._invoke(alias, args)

        return invoke

    def _mcp_callable(self, alias: str):
        async def invoke(**args):
            from ritesmith.runtime.external_mcp_policy import direct_authenticated, grant_execution

            policy = self._policies[alias]
            if policy.privileged:
                settings = get_settings()
                if (
                    not policy.direct
                    or not settings.mcp_access_token
                    or not direct_authenticated.get()
                ):
                    raise PermissionError("Privileged direct MCP call is not authorized")
                if getattr(settings, "external_mcp_writes_require_approval", True):
                    # One way to approve: run it as a plan (direct_call recipe), behind
                    # the approval gate.
                    raise PermissionError(
                        "Privileged MCP tools need approval: run them as a direct_call plan"
                    )
                with grant_execution({f"{self.namespace}.{alias}"}):
                    return await asyncio.to_thread(self._invoke, alias, args)
            return await asyncio.to_thread(self._invoke, alias, args)

        return invoke

    def lua_functions(self) -> dict[str, HostFunctionDef]:
        return {
            f"{self.namespace}.{alias}": HostFunctionDef(
                name=f"{self.namespace}.{alias}",
                profile=self._policies[alias].profile,
                callable=self._host_callable(alias),
                description=contract["description"],
                input_schema=contract["input_schema"],
                output_schema=contract["output_schema"],
            )
            for alias, contract in self._contracts.items()
        }

    def mcp_tools(self) -> list[MCPToolDef]:
        return [
            MCPToolDef(
                name=f"{self.namespace}__{alias}",
                description=contract["description"],
                input_schema=contract["input_schema"],
                fn=self._mcp_callable(alias),
                read_only=self._policies[alias].effect == "read",
                destructive=self._policies[alias].effect == "destructive",
                privileged=self._policies[alias].privileged,
            )
            for alias, contract in self._contracts.items()
            if self._policies[alias].direct
            and self._policies[alias].risk != "critical"
            and (not self._policies[alias].privileged or get_settings().mcp_access_token)
        ]

    def policy_for(self, capability: str):
        namespace, _, alias = capability.partition(".")
        if namespace == self.namespace and alias in self._contracts:
            return self._policies[alias]
        return None

    def manifest(self):
        manifest = super().manifest()
        policies = {
            f"{self.namespace}.{alias}": {
                "profile": self._policies[alias].profile,
                "effect": self._policies[alias].effect,
                "risk_level": self._policies[alias].risk,
                "direct": self._policies[alias].direct,
            }
            for alias in self._contracts
        }
        manifest["tool_policies"] = policies
        if policies:
            profiles = {p["profile"] for p in policies.values()}
            effects = {p["effect"] for p in policies.values()}
            manifest["profile"] = next(iter(profiles)) if len(profiles) == 1 else "mixed"
            manifest["side_effects"] = next(iter(effects)) if len(effects) == 1 else "mixed"
            manifest["risk_level"] = max(
                (p["risk_level"] for p in policies.values()),
                key=tuple(RiskLevel).index,
            )
        return manifest

    def capabilities(self):
        return [
            {
                "name": f"{self.namespace}.{alias}",
                "kind": "script_function",
                "description": contract["description"],
                "risk_level": self._policies[alias].risk,
                "side_effects": self._policies[alias].effect,
                "tags": [self.namespace],
            }
            for alias, contract in self._contracts.items()
        ]
