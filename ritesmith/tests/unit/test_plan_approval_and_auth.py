"""Follow-ups to #37: REST auth, human plan approval, unconfirmed submissions."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ritesmith.config import Settings, get_settings
from ritesmith.core.approval import issue_approval_token, issue_grant_token
from ritesmith.core.execution import _bind_to_plan
from ritesmith.core.planning import PlanBuilder
from ritesmith.core.submissions import (
    UNCONFIRMED_SUMMARY,
    expire_unconfirmed_submissions,
    submission_expired,
)
from ritesmith.registry.models import Execution as ExecutionORM
from ritesmith.runtime import external_mcp_policy
from ritesmith.schemas.plan import PlanStatus
from ritesmith.tests.factories import make_artifact, make_plan
from ritesmith.tests.unit.test_plans_api import MockHighRiskLLM, MockPlanLLM


def _settings(**update) -> Settings:
    return get_settings().model_copy(update=update)


# ── REST authentication ───────────────────────────────────────────────────────


async def test_every_rest_router_requires_the_service_token(make_client):
    settings = _settings(api_token="svc", trama_token="trama")
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        assert (await client.get("/health")).status_code == 200
        for method, path in [
            ("get", "/plans"),
            ("post", "/plans"),
            ("get", "/capabilities"),
            ("get", "/artifacts"),
            ("get", "/executions/exec_missing"),
            ("post", "/generate/script"),
        ]:
            resp = await getattr(client, method)(path)
            assert resp.status_code == 401, (method, path, resp.status_code)
        ok = await client.get("/plans", headers={"Authorization": "Bearer svc"})
        assert ok.status_code == 200
        # The Trama token is not a general REST credential.
        assert (
            await client.get("/plans", headers={"Authorization": "Bearer trama"})
        ).status_code == 401


async def test_plan_execute_cannot_bypass_the_token(make_client):
    settings = _settings(api_token="svc")
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        resp = await client.post("/plans", json={"intent": "double a number", "mode": "execute"})
        assert resp.status_code == 401


async def test_workflow_completion_accepts_the_trama_token(db_session, make_client):
    settings = _settings(api_token="svc", trama_token="trama")
    plan = await make_plan(db_session, status="executing")
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        url = f"/plans/{plan.plan_id}/complete"
        assert (await client.post(url, json={"status": "completed"})).status_code == 401
        resp = await client.post(
            url, json={"status": "completed"}, headers={"Authorization": "Bearer trama"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "completed"


def test_bound_workflow_authenticates_its_completion_callbacks():
    definition = {
        "nodes": [
            {"action": {"request": {"url": "http://rs/trama/execute"}}},
            {"action": {"request": {"url": "http://rs/plans/plan_a/complete"}}},
        ]
    }
    bound = _bind_to_plan(definition, "plan_a", "http://rs", "trama")
    execute, complete = (n["action"]["request"] for n in bound["nodes"])
    assert "Authorization" not in execute["headers"]
    assert execute["headers"]["X-RS-Plan"] == "plan_a"
    assert complete["headers"]["Authorization"] == "Bearer trama"
    assert bound["onFailureCallback"]["headers"]["Authorization"] == "Bearer trama"


def test_grant_and_approval_tokens_are_domain_separated():
    settings = _settings(approval_secret="secret")
    assert issue_grant_token(settings, "art_a:1") != issue_approval_token(settings, "art_a", 1)


# ── Human approval of execute-mode plans ──────────────────────────────────────


async def test_execute_plan_needing_approval_is_blocked_without_an_approval_service(
    make_client,
):
    async with make_client(llm=MockHighRiskLLM()) as client:
        created = await client.post(
            "/plans",
            json={
                "intent": "risky without a gate",
                "mode": "execute",
                "requested_artifact_types": ["luau_script"],
                "reuse_policy": "force_new",
            },
        )
        assert created.status_code == 201, created.text
        plan = created.json()
        assert plan["status"] == "blocked"
        assert "RITESMITH_APPROVAL_URL" in plan["policy_decision"]["reason"]
        assert plan["executions"] == []


async def test_plan_needing_approval_runs_behind_the_gate(db_session, monkeypatch):
    from ritesmith.core import approval_gate

    artifact, version = await make_artifact(db_session, risk_level="high")
    row = await make_plan(db_session, status="approved")
    row.mode = "execute"
    row.artifact_ids = [artifact.artifact_id]
    row.context = {"approval": {"room_id": "!room", "owner_id": "@me", "ignored": 1}}
    row.steps = [
        {
            "step_id": "step_1",
            "title": "script",
            "status": "completed",
            "artifact_id": artifact.artifact_id,
            "details": {"version": version.version},
        }
    ]
    await db_session.commit()
    settings = _settings(
        approval_url="http://approvals.test",
        approval_token="appr",
        trama_token="trama",
        public_url="http://rs",
        workflow_delegation_enabled=True,
        workflow_engine_url="http://trama.test",
    )
    delegated = []

    async def delegate(self, definition, input_data=None):
        delegated.append(definition)
        return "wf_gate"

    monkeypatch.setattr("ritesmith.core.delegation.DelegationService.delegate", delegate)
    builder = PlanBuilder(db_session, MockPlanLLM(), settings)
    plan = await builder.get_plan(row.plan_id)
    await builder.submit(plan)

    # Delegated, not executed: the gate asks first.
    assert plan.status == PlanStatus.executing
    assert plan.executions[0]["delegated_execution_id"] == "wf_gate"
    (definition,) = delegated
    assert definition["entrypoint"] == approval_gate.ENTRY
    nodes = {n["id"]: n for n in definition["nodes"]}
    ask = nodes[approval_gate.ENTRY]["action"]["request"]
    assert ask["url"] == "http://approvals.test/approvals"
    assert ask["headers"]["Authorization"] == "Bearer appr"
    assert ask["body"]["plan_id"] == row.plan_id
    assert ask["body"]["route"] == {"room_id": "!room", "owner_id": "@me"}
    assert nodes["rs_approval_confirm"]["next"] == "run_script"
    run = nodes["run_script"]["action"]["request"]
    assert run["body"]["artifact_id"] == artifact.artifact_id
    assert run["headers"]["X-RS-Plan"] == row.plan_id

    # RiteSmith confirms only what the approval service reports.
    monkeypatch.setattr(approval_gate, "decision", _decision("pending"))
    with pytest.raises(Exception, match="pending"):
        await builder.confirm_approval(row.plan_id)
    monkeypatch.setattr(approval_gate, "decision", _decision("approved"))
    confirmed = await builder.confirm_approval(row.plan_id)
    assert confirmed.approved_at is not None


def _decision(status):
    async def decision(settings, plan_id):
        return status

    return decision


async def test_gate_rejection_closes_the_plan(db_session, make_client):
    plan = await make_plan(db_session, status="executing")
    settings = _settings(api_token="svc", trama_token="trama")
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        resp = await client.post(
            f"/plans/{plan.plan_id}/complete",
            json={"status": "rejected", "summary": "Aprovação recusada ou expirada"},
            headers={"Authorization": "Bearer trama"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "rejected"


def test_privileged_callbacks_wait_for_a_confirmed_approval():
    from ritesmith.api.routes.trama import _awaits_approval

    needs = {"decision": "require_approval", "reason": "x"}
    assert _awaits_approval(SimpleNamespace(policy_decision=needs, approved_at=None))
    assert not _awaits_approval(
        SimpleNamespace(policy_decision=needs, approved_at=datetime.now(UTC))
    )
    assert not _awaits_approval(
        SimpleNamespace(policy_decision={"decision": "allow"}, approved_at=None)
    )
    assert not _awaits_approval(None)


async def test_execute_plans_are_not_approved_by_the_endpoint(db_session):
    from ritesmith.schemas.plan import ApprovePlanRequest

    row = await make_plan(db_session, status="proposed")
    row.mode = "execute"
    await db_session.flush()
    builder = PlanBuilder(db_session, MockPlanLLM(), get_settings())
    with pytest.raises(Exception, match="approval gate"):
        await builder.approve_plan(row.plan_id, ApprovePlanRequest())


async def test_approved_plan_also_approves_its_pinned_helper(db_session, make_client):
    helper, version = await make_artifact(db_session, risk_level="high")
    row = await make_plan(db_session, status="executing")
    row.mode = "execute"
    row.approved_at = datetime.now(UTC)
    row.artifact_ids = [helper.artifact_id]
    row.steps = [
        {
            "step_id": "step_1",
            "title": "helper",
            "status": "completed",
            "artifact_id": helper.artifact_id,
            "details": {"version": version.version},
        }
    ]
    await db_session.flush()
    settings = _settings(trama_token="trama")
    headers = {"Authorization": "Bearer trama", "X-RS-Plan": row.plan_id}
    body = {"artifact_id": helper.artifact_id, "input": {}}
    async with make_client(settings=settings) as client:
        resp = await client.post("/trama/execute", json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        # Without human approval the helper still needs its own.
        row.approved_at = None
        await db_session.flush()
        resp = await client.post("/trama/execute", json=body, headers=headers)
        assert resp.status_code == 422
        assert resp.json()["detail"]["requires_approval"] is True


# ── Unconfirmed submissions ───────────────────────────────────────────────────


def test_submission_expiry_window():
    settings = _settings(submission_unknown_ttl_seconds=60)
    now = datetime.now(UTC)
    unknown = SimpleNamespace(
        error_json={"submission_unknown": True},
        delegated_execution_id=None,
        created_at=now - timedelta(seconds=30),
    )
    assert not submission_expired(unknown, settings, now)
    assert submission_expired(unknown, settings, now + timedelta(seconds=31))
    confirmed = SimpleNamespace(
        error_json=None, delegated_execution_id="wf_1", created_at=now - timedelta(days=1)
    )
    assert not submission_expired(confirmed, settings, now)


async def test_reaper_fails_expired_unconfirmed_submission(db_session):
    artifact, version = await make_artifact(
        db_session, artifact_type="trama_workflow", content='{"nodes":[]}'
    )
    plan = await make_plan(db_session, status="approved")
    stale = ExecutionORM(
        execution_id=f"exec_{plan.plan_id}",
        artifact_id=artifact.artifact_id,
        artifact_version=version.version,
        runtime="trama",
        plan_id=plan.plan_id,
        status="waiting",
        error_json={"submission_unknown": True},
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    db_session.add(stale)
    await db_session.flush()
    settings = _settings(submission_unknown_ttl_seconds=60)
    assert await expire_unconfirmed_submissions(db_session, settings) >= 1
    await db_session.refresh(stale)
    await db_session.refresh(plan)
    assert stale.status == "failed"
    assert stale.error_json["submission_unconfirmed"] is True
    assert plan.status == "failed"
    assert plan.summary == UNCONFIRMED_SUMMARY


# ── Approval display ──────────────────────────────────────────────────────────


@pytest.fixture
def privileged_write(monkeypatch):
    policy = SimpleNamespace(profile="side_effects", privileged=True, risk="high")
    monkeypatch.setattr(
        external_mcp_policy,
        "policy_for",
        lambda name: policy if name == "mcp_example.write" else None,
    )


async def test_workflow_lists_its_privileged_capabilities(
    db_session, make_client, privileged_write
):
    body = {"capability_name": "mcp_example.write", "input": {}}
    definition = {
        "nodes": [{"action": {"request": {"url": "http://rs/trama/execute", "body": body}}}]
    }
    artifact, _ = await make_artifact(
        db_session, artifact_type="trama_workflow", content=json.dumps(definition)
    )
    async with make_client() as client:
        got = await client.get(f"/artifacts/{artifact.artifact_id}")
        assert got.json()["privileged_capabilities"] == ["mcp_example.write"]


async def test_scripts_cannot_reference_privileged_tools(privileged_write):
    from ritesmith.core.validation import ValidationPipeline

    source = "function run() return tools.mcp_example.write({value = 1}) end"
    result = await ValidationPipeline(get_settings()).run(
        source, "luau_script", profile="side_effects"
    )
    assert not result.valid
    assert any(c.name == "external_mcp_privileged_in_script" for c in result.checks)


def test_write_approval_flag_keeps_declared_risk(privileged_write, monkeypatch):
    from ritesmith.runtime.external_mcp_policy import risk_floor

    assert risk_floor({"mcp_example.write"}, "low") == "high"
    from ritesmith import config

    monkeypatch.setattr(
        config, "get_settings", lambda: _settings(external_mcp_writes_require_approval=False)
    )
    assert risk_floor({"mcp_example.write"}, "low") == "low"
