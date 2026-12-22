"""Runtime-only grants for explicitly classified external MCP capabilities.

One way per need: a privileged (write or sensitive) external tool runs either as an
authenticated direct MCP call, or as a step of an approved Trama workflow. Scripts
never receive grants; validation rejects scripts that reference privileged tools.

A declaration, tool discovery result, script input or workflow body is not a grant.
Only authenticated direct calls and signed Trama callbacks may set the context.
Contexts default empty in planners, scripts and validation workers.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import re

from ritesmith.schemas.artifact import RiskLevel

execution_grants: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "external_mcp_execution_grants", default=frozenset()
)
direct_authenticated: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "external_mcp_direct_authenticated", default=False
)
_RISK = tuple(RiskLevel)
_REFERENCE = re.compile(r"(?<![\w.])(?:tools\.)?(mcp_[A-Za-z0-9_]+\.[A-Za-z_][A-Za-z0-9_]*)")


@contextlib.contextmanager
def grant_execution(names):
    token = execution_grants.set(frozenset(names))
    try:
        yield
    finally:
        execution_grants.reset(token)


def policy_for(name):
    from ritesmith.runtime.providers import provider_for
    from ritesmith.runtime.providers.external_mcp import ExternalMCPProvider

    provider = provider_for(name.split(".", 1)[0])
    return provider.policy_for(name) if isinstance(provider, ExternalMCPProvider) else None


def privileged(name):
    policy = policy_for(name)
    return policy is not None and policy.privileged


def risk_floor(names, declared="low"):
    """Declared risk raised to that of the privileged tools used.

    RITESMITH_EXTERNAL_MCP_WRITES_REQUIRE_APPROVAL=false keeps the declared risk, so
    workflows using privileged tools run without a human approval. Critical tools
    stay denied at the call boundary either way.
    """
    from ritesmith.config import get_settings

    declared = declared if declared in _RISK else "low"
    if not get_settings().external_mcp_writes_require_approval:
        return declared
    risks = [declared]
    risks.extend(policy.risk for name in names if (policy := policy_for(name)) is not None)
    return max(risks, key=_RISK.index)


def privileged_references(content):
    """Fully qualified privileged tool names a script mentions. Scripts may use none."""
    return {name for name in _REFERENCE.findall(content or "") if privileged(name)}


def artifact_grants(artifact_type, content, profile=None):
    """Privileged external capabilities an artifact would receive when executed.

    Only workflows receive grants; a script calling a privileged tool is denied.
    """
    if artifact_type == "trama_workflow":
        return workflow_grants(content)
    return set()


def effective_risk(artifact_type, content, declared="low", profile=None):
    """Risk used by policy, raised to the floor of the privileged tools it references.

    Plan building and execution must agree: a plan approved on a lower declared risk
    would otherwise be refused at execution time.
    """
    return risk_floor(artifact_grants(artifact_type, content, profile), declared or "low")


def external_requests(value):
    """Find concrete Trama capability requests, including compensation steps."""
    if isinstance(value, dict):
        body = value.get("body")
        if (
            "/trama/execute" in str(value.get("url", ""))
            and isinstance(body, dict)
            and isinstance(body.get("capability_name"), str)
            and privileged(body["capability_name"])
        ):
            yield value, body["capability_name"]
        for child in value.values():
            yield from external_requests(child)
    elif isinstance(value, list):
        for child in value:
            yield from external_requests(child)


def workflow_grants(definition):
    if isinstance(definition, str):
        try:
            definition = json.loads(definition)
        except ValueError:
            return set()
    return {name for _, name in external_requests(definition)}


def _grant_key(execution_id, plan_id, name):
    return f"external-mcp:{execution_id}:{plan_id or ''}:{name}"


def bind_workflow_grants(definition, settings, execution_id, plan_id):
    from ritesmith.core.approval import issue_grant_token

    endpoint = (settings.public_url or "http://ritesmith:8081").rstrip("/") + "/trama/execute"
    for request, name in external_requests(definition):
        if request.get("url") != endpoint:
            raise PermissionError("Refusing to send an external MCP grant to another endpoint")
        headers = request.setdefault("headers", {})
        headers["X-RS-MCP-Execution"] = execution_id
        headers["X-RS-MCP-Grant"] = issue_grant_token(
            settings, _grant_key(execution_id, plan_id, name)
        )
        if plan_id:
            headers["X-RS-Plan"] = plan_id
    return definition


def check_workflow_grant(settings, execution_id, plan_id, name, token):
    from ritesmith.core.approval import verify_grant_token

    return bool(
        execution_id
        and token
        and verify_grant_token(settings, _grant_key(execution_id, plan_id, name), token)
    )
