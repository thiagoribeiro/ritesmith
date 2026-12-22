"""The imported MCP contract is identical on the direct and artifact paths."""

import asyncio
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from ritesmith.config import ExternalMCPConfig
from ritesmith.runtime.providers.external_mcp import ExternalMCPProvider


def _provider():
    cfg = ExternalMCPConfig(
        name="metrics",
        url="http://mcp.example/sse",
        read_only_tools={"query-prometheus": "query", "write": "write"},
    )
    provider = ExternalMCPProvider(cfg)
    schema = {"type": "object", "properties": {"expr": {"type": "string"}}, "required": ["expr"]}
    provider.client = Mock()
    provider.client.list_tools.return_value = [
        Tool(
            name="query-prometheus",
            description="Query metrics",
            inputSchema=schema,
            annotations=ToolAnnotations(readOnlyHint=True),
        ),
        Tool(name="write", inputSchema=schema, annotations=ToolAnnotations(destructiveHint=True)),
        Tool(name="not-allowlisted", inputSchema=schema),
    ]
    provider.client.call.return_value = CallToolResult(
        content=[TextContent(type="text", text='{"value":42}')]
    )
    provider.discover()
    return provider


def test_external_mcp_dual_surface():
    provider = _provider()
    host = provider.lua_functions()["mcp_metrics.query"]
    (direct,) = provider.mcp_tools()
    assert set(provider.lua_functions()) == {"mcp_metrics.query"}
    assert host.profile == "readonly_network"
    assert direct.name == "mcp_metrics__query"
    assert direct.input_schema == host.input_schema
    result = {"data": {"value": 42}}
    assert host.callable(expr="up") == result
    assert asyncio.run(direct.fn(expr="up")) == result
    assert provider.client.call.call_count == 2
    provider.client.call.assert_called_with("query-prometheus", {"expr": "up"})


def test_structured_content_and_worker_contract_only():
    provider = _provider()
    provider.client.call.return_value = CallToolResult(content=[], structuredContent={"value": 9})
    host = provider.lua_functions()["mcp_metrics.query"]
    assert host.callable(expr="up") == {"data": {"value": 9}}
    provider.hydrate(
        {
            host.name: {
                "description": host.description,
                "input_schema": host.input_schema,
                "output_schema": host.output_schema,
            },
            "mcp_metrics.unconfigured": {},
        }
    )
    assert set(provider.lua_functions()) == {host.name}
    try:
        provider.lua_functions()[host.name].callable(expr="up")
    except RuntimeError as exc:
        assert "fixture" in str(exc)
    else:
        raise AssertionError("isolated validation must not make a live MCP call")


def test_external_mcp_error_is_not_a_success():
    provider = _provider()
    provider.client.call.return_value = CallToolResult(
        isError=True, content=[TextContent(type="text", text="failed")]
    )
    try:
        provider.lua_functions()["mcp_metrics.query"].callable(expr="up")
    except RuntimeError as exc:
        assert "error" in str(exc)
    else:
        raise AssertionError("upstream errors must not become successful results")


def test_privileged_external_mcp_requires_runtime_grant_and_direct_auth():
    from types import SimpleNamespace
    from unittest.mock import patch

    from ritesmith.runtime.external_mcp_policy import direct_authenticated, grant_execution

    cfg = ExternalMCPConfig(
        name="calendar",
        url="http://mcp.example/sse",
        tools={
            "create": {
                "alias": "create",
                "effect": "write",
                "profile": "side_effects",
                "direct": True,
                "risk_level": "low",
            },
            "delete": {
                "alias": "delete",
                "effect": "destructive",
                "profile": "side_effects",
                "risk_level": "critical",
                "direct": True,
            },
        },
    )
    provider = ExternalMCPProvider(cfg)
    provider.client = Mock()
    provider.client.list_tools.return_value = [
        Tool(
            name="create",
            inputSchema={"type": "object"},
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
        ),
        Tool(
            name="delete",
            inputSchema={"type": "object"},
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
        ),
    ]
    provider.client.call.return_value = CallToolResult(
        content=[TextContent(type="text", text='{"ok":true}')]
    )
    provider.discover()
    host = provider.lua_functions()["mcp_calendar.create"]
    assert host.profile == "side_effects"
    assert provider.policy_for(host.name).risk == "high"  # cannot downgrade to low
    try:
        host.callable()
    except PermissionError:
        pass
    else:
        raise AssertionError("planning/validation cannot mutate")
    provider.client.call.assert_not_called()
    with grant_execution({host.name}):
        assert host.callable()["data"] == {"ok": True}
    with grant_execution({"mcp_calendar.delete"}):
        try:
            provider.lua_functions()["mcp_calendar.delete"].callable()
        except PermissionError:
            pass
        else:
            raise AssertionError("critical effects must remain blocked")
    with patch(
        "ritesmith.runtime.providers.external_mcp.get_settings",
        return_value=SimpleNamespace(mcp_access_token=None),
    ):
        assert provider.mcp_tools() == []
    with patch(
        "ritesmith.runtime.providers.external_mcp.get_settings",
        return_value=SimpleNamespace(mcp_access_token="test-secret"),
    ):
        (direct,) = provider.mcp_tools()
        token = direct_authenticated.set(True)
        try:
            # With approval required (default), a privileged direct call is refused.
            with pytest.raises(PermissionError, match="direct_call plan"):
                asyncio.run(direct.fn())
        finally:
            direct_authenticated.reset(token)
    with patch(
        "ritesmith.runtime.providers.external_mcp.get_settings",
        return_value=SimpleNamespace(
            mcp_access_token="test-secret", external_mcp_writes_require_approval=False
        ),
    ):
        (direct,) = provider.mcp_tools()
        assert direct.read_only is False and direct.privileged
        try:
            asyncio.run(direct.fn())
        except PermissionError:
            pass
        else:
            raise AssertionError("an unauthenticated direct client cannot mutate")
        token = direct_authenticated.set(True)
        try:
            assert asyncio.run(direct.fn())["data"] == {"ok": True}
        finally:
            direct_authenticated.reset(token)
    assert provider.client.call.call_count == 2


def test_workflow_grant_is_scoped_to_capability_plan_and_endpoint():
    from types import SimpleNamespace
    from unittest.mock import patch

    from ritesmith.config import Settings
    from ritesmith.runtime.external_mcp_policy import (
        bind_workflow_grants,
        check_workflow_grant,
        risk_floor,
        workflow_grants,
    )

    settings = Settings(public_url="http://rs:8081", approval_secret="test")
    name = "mcp_home.activate"
    definition = {
        "nodes": [
            {
                "action": {
                    "request": {
                        "url": "http://rs:8081/trama/execute",
                        "body": {"capability_name": name},
                    }
                }
            }
        ]
    }
    policy = SimpleNamespace(privileged=True, risk="high")
    with patch("ritesmith.runtime.external_mcp_policy.policy_for", return_value=policy):
        assert workflow_grants(definition) == {name}
        assert risk_floor({name}) == "high"
        bind_workflow_grants(definition, settings, "exec_a", "plan_a")
        request = definition["nodes"][0]["action"]["request"]
        grant = request["headers"]["X-RS-MCP-Grant"]
        assert check_workflow_grant(settings, "exec_a", "plan_a", name, grant)
        assert not check_workflow_grant(settings, "exec_a", "plan_a", "mcp_home.delete", grant)
        assert not check_workflow_grant(settings, "exec_b", "plan_a", name, grant)
        assert not check_workflow_grant(settings, "exec_a", "plan_b", name, grant)
        request["url"] = "http://other/trama/execute"
        try:
            bind_workflow_grants(definition, settings, "exec_a", "plan_a")
        except PermissionError:
            pass
        else:
            raise AssertionError("grant must not be sent to another host")


def test_http_mcp_fails_closed_without_service_token_and_rejects_wrong_token():
    from types import SimpleNamespace
    from unittest.mock import patch

    from ritesmith.api.mcp_handler import mcp_app

    async def request(secret, supplied, path):
        events = []

        async def send(message):
            events.append(message)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [(b"authorization", supplied)],
        }
        with patch(
            "ritesmith.config.get_settings", return_value=SimpleNamespace(mcp_access_token=secret)
        ):
            await mcp_app(scope, receive, send)
        return events[0]["status"]

    for path in ("/sse", "/messages/"):
        assert asyncio.run(request(None, b"", path)) == 503
        assert asyncio.run(request("expected", b"Bearer wrong", path)) == 401


def test_result_is_not_duplicated_and_size_limit_is_enforced(monkeypatch):
    import pytest

    from ritesmith.runtime.providers import external_mcp

    data = {"value": "é" * 100}
    result = CallToolResult(
        structuredContent=data,
        content=[TextContent(type="text", text="redundant upstream payload")],
    )
    normalized = external_mcp._result_data(result)
    assert normalized == {"data": data}
    assert normalized["data"] is result.structuredContent
    monkeypatch.setattr(external_mcp, "_MAX_RESULT_BYTES", 150)
    with pytest.raises(RuntimeError, match="size limit"):
        external_mcp._result_data(result)


def test_policy_profile_and_runtime_references_are_fail_closed(monkeypatch):
    from ritesmith.runtime.external_mcp_policy import artifact_grants, privileged_references
    from ritesmith.runtime.providers import PROVIDERS

    provider = ExternalMCPProvider(
        ExternalMCPConfig(
            name="example",
            url="http://mcp.example/sse",
            tools={"write": {"alias": "write", "effect": "write", "profile": "side_effects"}},
        )
    )
    provider.client = Mock()
    provider.client.list_tools.return_value = [Tool(name="write", inputSchema={"type": "object"})]
    provider.discover()
    monkeypatch.setattr("ritesmith.runtime.providers.PROVIDERS", [*PROVIDERS, provider])
    source = "return tools.mcp_example.write({})"
    assert privileged_references(source) == {"mcp_example.write"}
    # Scripts never receive grants; only workflows do.
    assert artifact_grants("luau_script", source, "side_effects") == set()
