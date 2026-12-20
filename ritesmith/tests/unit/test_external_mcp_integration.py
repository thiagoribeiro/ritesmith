"""Exercise the real MCP transports, policy service, and LunarDyson execution."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.routing import Mount

from ritesmith.config import ExternalMCPConfig, Settings, get_settings
from ritesmith.core.approval import issue_approval_token
from ritesmith.core.execution import ExecutionService
from ritesmith.runtime import host_functions, luau, providers
from ritesmith.runtime.providers.external_mcp import ExternalMCPProvider, RemoteMCP
from ritesmith.schemas.execution import CreateExecutionRequest, ExecutionStatus
from ritesmith.tests.factories import make_artifact, make_plan


@asynccontextmanager
async def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="auto"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        task.result()
                        raise RuntimeError("Test MCP server did not start")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)


@pytest.fixture
def register_provider(monkeypatch):
    registered = []

    def register(provider):
        registered.append(provider)
        monkeypatch.setattr(providers, "PROVIDERS", [*providers.PROVIDERS, provider])
        # The embedded MCP server imports the list by name.
        monkeypatch.setattr("ritesmith.api.mcp_handler.PROVIDERS", providers.PROVIDERS)
        host_functions.refresh_provider_functions(provider)
        luau.shutdown_executor()

    yield register
    for provider in registered:
        provider._contracts.clear()
        host_functions.refresh_provider_functions(provider)
    luau.shutdown_executor()


@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
async def test_real_mcp_and_approved_luau(transport, db_session, register_provider, monkeypatch):
    if not luau.luau_available():
        pytest.skip("LunarDyson is required")
    # Never use real upstream credentials or tools in integration tests.
    # This test deliberately runs two independent ASGI servers on the same loop.
    # sse-starlette's process-wide shutdown watcher otherwise closes both servers'
    # streams when either test server stops. Each client is explicitly closed below.
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)
    upstream = FastMCP("Test MCP")
    calls = []

    @upstream.tool()
    def read(value: int) -> dict:
        return {"value": value}

    @upstream.tool()
    def write(value: int) -> dict:
        calls.append(value)
        return {"value": value}

    app, path = (
        (upstream.sse_app(), "/sse")
        if transport == "sse"
        else (upstream.streamable_http_app(), "/mcp")
    )
    monkeypatch.setenv("RITESMITH_MCP_ACCESS_TOKEN", "test-service-token")
    get_settings.cache_clear()
    settings = get_settings()
    async with serve(app) as base:
        provider = ExternalMCPProvider(
            ExternalMCPConfig(
                name="example",
                url=base + path,
                transport=transport,
                read_only_tools={"read": "read"},
                tools={
                    "write": {
                        "alias": "write",
                        "effect": "write",
                        "profile": "side_effects",
                        "direct": True,
                    }
                },
            )
        )
        try:
            await asyncio.to_thread(provider.discover)
            register_provider(provider)
            from ritesmith.api.mcp_handler import mcp_app

            async with serve(Starlette(routes=[Mount("/mcp", app=mcp_app)])) as bridge:
                remote = RemoteMCP(
                    ExternalMCPConfig(
                        name="bridge",
                        url=bridge + "/mcp/sse",
                        headers={"Authorization": "Bearer test-service-token"},
                    )
                )
                try:
                    tools = {t.name: t for t in await asyncio.to_thread(remote.list_tools)}
                    assert tools["mcp_example__read"].annotations.readOnlyHint is True
                    assert tools["mcp_example__write"].meta["ritesmith/privileged"] is True
                    read_result = await asyncio.to_thread(
                        remote.call, "mcp_example__read", {"value": 3}
                    )
                    assert json.loads(read_result.content[0].text) == {"data": {"value": 3}}
                    direct = await asyncio.to_thread(
                        remote.call, "mcp_example__write", {"value": 4}
                    )
                    assert not direct.isError
                    assert calls == [4]
                finally:
                    await asyncio.to_thread(remote.close)

            source = "function run() return tools.mcp_example.write({value=7}) end"
            runtime = luau.LuauScriptRuntime(settings)
            denied = await runtime.execute(source, {}, {}, profile="side_effects")
            assert denied.error and "authorization" in denied.error
            assert calls == [4]

            artifact, version = await make_artifact(
                db_session,
                artifact_type="luau_script",
                content=source,
                risk_level="low",
                runtime_profile="side_effects",
            )
            service = ExecutionService(db=db_session, settings=settings)
            request = CreateExecutionRequest(artifact_id=artifact.artifact_id)
            assert (await service.create_execution(request)).status == ExecutionStatus.waiting
            token = issue_approval_token(settings, artifact.artifact_id, version.version)
            approved = request.model_copy(update={"approval_token": token})
            dry = await service.create_execution(approved.model_copy(update={"dry_run": True}))
            assert dry.status == ExecutionStatus.succeeded
            assert calls == [4]
            result = await service.create_execution(approved)
            assert result.status == ExecutionStatus.succeeded, result.error
            assert result.output == {"data": {"value": 7}}
            assert calls == [4, 7]
            after = await runtime.execute(source, {}, {}, profile="side_effects")
            assert after.error and "authorization" in after.error
            assert calls == [4, 7]
        finally:
            await asyncio.to_thread(provider.client.close)


async def test_trama_callback_requires_live_approved_execution(
    db_session, make_client, register_provider
):
    from unittest.mock import Mock

    from mcp.types import CallToolResult, Tool

    provider = ExternalMCPProvider(
        ExternalMCPConfig(
            name="example",
            url="http://mcp.example/sse",
            tools={"write": {"alias": "write", "effect": "write", "profile": "side_effects"}},
        )
    )
    provider.client = Mock()
    provider.client.list_tools.return_value = [Tool(name="write", inputSchema={"type": "object"})]
    provider.client.call.return_value = CallToolResult(content=[], structuredContent={"ok": True})
    provider.discover()
    register_provider(provider)
    settings = Settings(
        trama_token="test-trama", approval_secret="test-approval", public_url="http://rs"
    )
    plan = await make_plan(db_session, status="approved")
    body = {"capability_name": "mcp_example.write", "input": {}}
    definition = {
        "nodes": [{"action": {"request": {"url": "http://rs/trama/execute", "body": body}}}]
    }
    artifact, version = await make_artifact(
        db_session,
        artifact_type="trama_workflow",
        content=json.dumps(definition),
        risk_level="low",
    )
    # Capture the outgoing workflow at the transport boundary instead of calling a real Trama.
    settings.workflow_delegation_enabled = True
    settings.workflow_engine_url = "http://trama.example"
    service = ExecutionService(db=db_session, settings=settings)
    from unittest.mock import patch

    with patch(
        "ritesmith.core.delegation.DelegationService.delegate", new_callable=AsyncMock
    ) as delegate:
        delegate.return_value = "trama-test"
        request = CreateExecutionRequest(artifact_id=artifact.artifact_id, plan_id=plan.plan_id)
        assert (await service.create_execution(request)).status == ExecutionStatus.waiting
        delegate.assert_not_awaited()
        token = issue_approval_token(settings, artifact.artifact_id, version.version)
        await service.create_execution(request.model_copy(update={"approval_token": token}))
        outgoing = delegate.call_args.args[0]["nodes"][0]["action"]["request"]
    headers = {**outgoing["headers"], "Authorization": "Bearer test-trama"}
    async with make_client(settings=settings) as client:
        resp = await client.post(
            "/trama/execute", json=body, headers={"Authorization": "Bearer test-trama"}
        )
        assert resp.status_code == 403
        resp = await client.post(
            "/trama/execute", json=body, headers={**headers, "X-RS-MCP-Grant": "forged"}
        )
        assert resp.status_code == 403
        provider.client.call.assert_not_called()
        resp = await client.post("/trama/execute", json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["output"] == {"data": {"ok": True}}
        plan.status = "cancelled"
        await db_session.flush()
        resp = await client.post("/trama/execute", json=body, headers=headers)
        assert resp.status_code == 409
        provider.client.call.assert_called_once()
