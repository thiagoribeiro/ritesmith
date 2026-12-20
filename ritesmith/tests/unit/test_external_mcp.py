"""The imported MCP contract is identical on the direct and artifact paths."""

import asyncio
from unittest.mock import Mock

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
        Tool(name="query-prometheus", description="Query metrics", inputSchema=schema,
             annotations=ToolAnnotations(readOnlyHint=True)),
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
    result = {"data": {"value": 42}, "text": ['{"value":42}']}
    assert host.callable(expr="up") == result
    assert asyncio.run(direct.fn(expr="up")) == result
    assert provider.client.call.call_count == 2
    provider.client.call.assert_called_with("query-prometheus", {"expr": "up"})


def test_structured_content_and_worker_contract_only():
    provider = _provider()
    provider.client.call.return_value = CallToolResult(
        content=[], structuredContent={"value": 9}
    )
    host = provider.lua_functions()["mcp_metrics.query"]
    assert host.callable(expr="up") == {"data": {"value": 9}, "text": []}
    provider.hydrate({
        host.name: {
            "description": host.description,
            "input_schema": host.input_schema,
            "output_schema": host.output_schema,
        },
        "mcp_metrics.unconfigured": {},
    })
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
