"""Import explicitly allowed, read-only MCP tools into both execution surfaces.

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
from typing import Any

from ritesmith.config import ExternalMCPConfig
from ritesmith.plugin_api import HostFunctionDef, MCPToolDef, ToolProvider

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

            transport = sse_client(
                self.config.url, headers=self.config.headers, timeout=5
            )
        else:
            from mcp.client.streamable_http import streamablehttp_client

            transport = streamablehttp_client(
                self.config.url, headers=self.config.headers, timeout=5
            )
        try:
            async with transport as streams:
                async with ClientSession(streams[0], streams[1]) as session:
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
    texts = [item.text for item in result.content if item.type == "text"]
    data = getattr(result, "structuredContent", None)
    if data is None:
        if not texts:
            raise RuntimeError("MCP tool returned no text or structured data")
        if len(texts) == 1:
            try:
                data = json.loads(texts[0])
            except ValueError:
                data = texts[0]
        else:
            data = texts
    output = {"data": data, "text": texts}
    if len(json.dumps(output, ensure_ascii=False).encode()) > _MAX_RESULT_BYTES:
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
        self._contract_only = False

    def discover(self):
        """Only locally configured read-only tools enter the registry."""
        contracts = {}
        for tool in self.client.list_tools():
            alias = self.config.read_only_tools.get(tool.name)
            if alias is None:
                continue
            annotations = getattr(tool, "annotations", None)
            if annotations and (
                annotations.destructiveHint is True or annotations.readOnlyHint is False
            ):
                log.warning("MCP tool rejected by read-only policy: %s.%s", self.namespace, alias)
                continue
            contracts[alias] = {
                "description": (tool.description or tool.name)[:2000],
                "input_schema": tool.inputSchema,
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "data": getattr(tool, "outputSchema", None) or {},
                        "text": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["data", "text"],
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
            for alias in self.config.read_only_tools.values()
            if f"{self.namespace}.{alias}" in registry
        }

    def is_available(self) -> bool:
        return bool(self._contracts)

    def _invoke(self, alias: str, args: dict) -> dict:
        if self._contract_only:
            raise RuntimeError("External MCP validation requires a fixture")
        if alias not in self._contracts:
            raise RuntimeError("MCP tool not registered")
        remote = next(name for name, value in self.config.read_only_tools.items() if value == alias)
        return _result_data(self.client.call(remote, args))

    def _host_callable(self, alias: str):
        def invoke(**args):
            return self._invoke(alias, args)

        return invoke

    def _mcp_callable(self, alias: str):
        async def invoke(**args):
            return await asyncio.to_thread(self._invoke, alias, args)

        return invoke

    def lua_functions(self) -> dict[str, HostFunctionDef]:
        return {
            f"{self.namespace}.{alias}": HostFunctionDef(
                name=f"{self.namespace}.{alias}",
                profile=self.profile,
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
            )
            for alias, contract in self._contracts.items()
        ]
