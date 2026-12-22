"""The one way to approve: a standard gate at the start of a plan's Trama workflow.

When execution policy asks for a human decision, a plan is not parked: its workflow is
delegated with this gate in front of it. The gate asks for approval on the approval
service (the NimChat connector), sleeps until the decision (the service wakes the
workflow when the card is resolved), and only then runs the plan's own steps.

    rs_approval_request  → POST {approval}/approvals             (idempotent per plan)
    rs_approval_read     → GET  {approval}/approvals/{plan_id}
    rs_approval_decision → pending: rs_approval_wait → rs_approval_read
                           approved: rs_approval_confirm → the plan's entrypoint
                           anything else: rs_approval_rejected (plan → rejected)
    rs_approval_confirm  → POST {ritesmith}/plans/{plan_id}/approval

Trama only orders the steps. RiteSmith attests the approval itself: the confirm call
re-reads the decision from the approval service and records ``plans.approved_at``,
and privileged callbacks for the plan are refused until it is set.

Scripts that need approval run as a one-step workflow behind the same gate.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx

from ritesmith.config import Settings

log = logging.getLogger(__name__)

ENTRY = "rs_approval_request"
_WAIT_SECONDS = 300  # a fallback poll; the approval service wakes the workflow on decision


def _request(url: str, verb: str, token: str | None, body: dict | None = None) -> dict:
    request = {
        "url": url,
        "verb": verb,
        "headers": {"Content-Type": "application/json"},
    }
    if token:
        request["headers"]["Authorization"] = f"Bearer {token}"
    if body is not None:
        request["body"] = body
    return request


def _task(node_id: str, request: dict, next_: str, codes=(200,)) -> dict:
    return {
        "id": node_id,
        "kind": "task",
        "next": next_,
        "action": {"mode": "sync", "request": request, "successStatusCodes": list(codes)},
    }


def gate_nodes(
    *,
    settings: Settings,
    plan_id: str,
    then: str,
    title: str,
    capabilities: list[str],
    route: dict | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """The gate's nodes; ``then`` is the node that runs once the plan is approved."""
    approval = settings.approval_url.rstrip("/")
    base = (settings.public_url or "http://ritesmith:8081").rstrip("/")
    expires = (now or datetime.now(UTC)) + timedelta(minutes=settings.approval_ttl_minutes)
    request_body = {
        "plan_id": plan_id,
        "workflow_id": "{{sagaId}}",
        "title": title[:300],
        "capabilities": sorted(capabilities),
        "expires_at": expires.isoformat(),
    }
    if route:
        request_body["route"] = {k: route[k] for k in ("room_id", "owner_id") if k in route}
    return [
        _task(
            ENTRY,
            _request(f"{approval}/approvals", "POST", settings.approval_token, request_body),
            "rs_approval_read",
            codes=(200, 201),
        ),
        _task(
            "rs_approval_read",
            _request(f"{approval}/approvals/{plan_id}", "GET", settings.approval_token),
            "rs_approval_decision",
        ),
        {
            "id": "rs_approval_decision",
            "kind": "switch",
            "cases": [
                {
                    "name": "pending",
                    "when": {"==": [{"var": "prev.body.status"}, "pending"]},
                    "target": "rs_approval_wait",
                },
                {
                    "name": "approved",
                    "when": {"==": [{"var": "prev.body.status"}, "approved"]},
                    "target": "rs_approval_confirm",
                },
            ],
            "default": "rs_approval_rejected",
        },
        {
            "id": "rs_approval_wait",
            "kind": "sleep",
            "durationSeconds": _WAIT_SECONDS,
            "next": "rs_approval_read",
        },
        _task(
            "rs_approval_confirm",
            _request(f"{base}/plans/{plan_id}/approval", "POST", settings.trama_token, {}),
            then,
        ),
        _task(
            "rs_approval_rejected",
            _request(
                f"{base}/plans/{plan_id}/complete",
                "POST",
                settings.trama_token,
                {"status": "rejected", "summary": "Aprovação recusada ou expirada"},
            ),
            "end",
        ),
    ]


def gated(definition: dict, **gate) -> dict:
    """Put the gate in front of a workflow definition."""
    gated_definition = dict(definition)
    first = definition.get("entrypoint") or "end"
    gated_definition["nodes"] = [
        *gate_nodes(then=first, **gate),
        *(definition.get("nodes") or []),
    ]
    gated_definition["entrypoint"] = ENTRY
    return gated_definition


def script_workflow(*, artifact_id: str, input_data: dict | None) -> dict:
    """A script as a one-step workflow, so it can run behind the gate.

    The step calls the script through /trama/execute, which approves a helper of a
    human-approved plan at its pinned version (see routes/trama.py). Placeholders are
    resolved and the plan bound by ExecutionService._run_workflow.
    """
    from ritesmith.core.workflow_generation import _inject_completion_step

    request = _request(
        "__RS_BASE_URL__/trama/execute",
        "POST",
        "__TRAMA_TOKEN__",
        {"artifact_id": artifact_id, "input": input_data or {}},
    )
    definition = {
        "name": f"approved_script_{artifact_id}",
        "version": "1.0.0",
        "entrypoint": "run_script",
        "nodes": [_task("run_script", request, "end")],
    }
    return _inject_completion_step(definition)


async def decision(settings: Settings, plan_id: str) -> str:
    """The approval service's current decision for a plan: pending, approved, rejected
    or expired. Anything unreadable is "unknown" (never approved)."""
    if not settings.approval_url:
        return "unknown"
    headers = (
        {"Authorization": f"Bearer {settings.approval_token}"} if settings.approval_token else {}
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.approval_url.rstrip('/')}/approvals/{plan_id}", headers=headers
            )
        if resp.status_code != 200:
            return "unknown"
        status = resp.json().get("status")
    except (httpx.HTTPError, ValueError, AttributeError):
        log.warning("approval decision unreadable plan=%s", plan_id)
        return "unknown"
    return status if status in ("pending", "approved", "rejected", "expired") else "unknown"
