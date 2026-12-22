"""Submission uses the HTTP plan API and Postgres, with Trama isolated at transport."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from ritesmith.config import get_settings
from ritesmith.core.planning import PlanBuilder
from ritesmith.runtime import host_functions
from ritesmith.tests.factories import make_artifact, make_plan
from ritesmith.tests.unit.test_plans_api import MockPlanLLM
from ritesmith.workflows.adapters.http_workflow_engine import HttpWorkflowEngineAdapter

REQUEST = {
    "intent": "Acender a luz de teste em cinco minutos",
    "mode": "execute",
    "requested_artifact_types": ["trama_workflow"],
    "context": {
        "template": {
            "name": "delayed_action",
            "params": {
                "delay_seconds": 300,
                "actions": [{"capability": "switch.on", "target": "test_lamp"}],
            },
        }
    },
}


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(
        host_functions,
        "get_available_provider_capabilities",
        lambda: [{"capability_name": "home.execute"}, {"capability_name": "telegram.send"}],
    )
    return get_settings().model_copy(
        update={
            "workflow_engine_url": "http://trama.invalid",
            "workflow_delegation_enabled": True,
        }
    )


async def test_post_waits_for_receipt_but_not_workflow_completion(
    settings, make_client, httpx_mock
):
    called = asyncio.Event()
    release = asyncio.Event()

    async def accept(request):
        called.set()
        await release.wait()
        return httpx.Response(201, json={"id": "wf_accepted"})

    httpx_mock.add_callback(accept, url="http://trama.invalid/workflows/run", method="POST")
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        post = asyncio.create_task(client.post("/plans", json=REQUEST))
        try:
            await asyncio.wait_for(called.wait(), 3)
            assert not post.done()
        finally:
            release.set()
            response = await asyncio.wait_for(post, 3)
        assert response.status_code == 201, response.text
        plan = response.json()
        assert plan["status"] == "executing"
        assert plan["executions"][0]["delegated_execution_id"] == "wf_accepted"
        assert "test_lamp" in plan["readback"]
        assert (await client.get("/plans/" + plan["plan_id"])).json()["executions"] == plan[
            "executions"
        ]
        assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "reply", ["timeout", "missing", "array", "malformed", "gateway", "refused", "disabled"]
)
async def test_no_positive_ack_without_receipt(settings, make_client, httpx_mock, reply):
    url = "http://trama.invalid/workflows/run"
    if reply == "timeout":
        httpx_mock.add_exception(httpx.ReadTimeout("lost"), url=url)
    elif reply == "malformed":
        httpx_mock.add_response(url=url, content=b"broken", status_code=201)
    elif reply == "gateway":
        httpx_mock.add_response(url=url, status_code=502)
    elif reply == "array":
        httpx_mock.add_response(url=url, json=[], status_code=201)
    elif reply == "disabled":
        settings.workflow_delegation_enabled = False
    else:
        httpx_mock.add_response(url=url, json={}, status_code=422 if reply == "refused" else 201)
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        response = await client.post("/plans", json=REQUEST)
        assert response.status_code == 201, response.text
        data = response.json()
        execution = data["executions"][0]
        assert not execution["delegated_execution_id"]
        if reply not in ("disabled", "refused"):
            assert data["status"] == "approved"
            assert execution["error"]["submission_unknown"]
            completion = await client.post(
                "/plans/" + data["plan_id"] + "/complete", json={"status": "completed"}
            )
            assert completion.json()["status"] == "completed"
        else:
            assert data["status"] == "failed"
        assert len(httpx_mock.get_requests()) == (0 if reply == "disabled" else 1)


async def test_workflow_owns_its_helper_and_cancellation_wins(db_session, settings, monkeypatch):
    helper, _ = await make_artifact(db_session)
    workflow, _ = await make_artifact(
        db_session, artifact_type="trama_workflow", content='{"nodes":[]}'
    )
    row = await make_plan(db_session, status="approved", context={"continuation": {"i": 7}})
    row.mode = "execute"
    row.artifact_ids = [helper.artifact_id, workflow.artifact_id]
    await db_session.commit()
    builder = PlanBuilder(db_session, MockPlanLLM(), settings)
    plan = await builder.get_plan(row.plan_id)

    async def cancel(definition, input_data):
        assert input_data["continuation"] == {"i": 7}
        await builder.cancel_plan(row.plan_id, "cancel during submission")
        return "wf_accepted"

    submit = AsyncMock(side_effect=cancel)
    monkeypatch.setattr(HttpWorkflowEngineAdapter, "submit_workflow", submit)
    await builder.submit(plan)
    submit.assert_awaited_once()
    assert plan.status == "cancelled"
    assert [e["artifact_id"] for e in plan.executions] == [workflow.artifact_id]


async def test_script_only_finishes_inline_and_propose_never_executes(make_client, settings):
    async with make_client(llm=MockPlanLLM(), settings=settings) as client:
        for mode in ("propose", "persist", "execute"):
            r = await client.post(
                "/plans",
                json={
                    "intent": "Double a number",
                    "mode": mode,
                    "requested_artifact_types": ["luau_script"],
                    "reuse_policy": "force_new",
                },
            )
            assert r.status_code == 201, r.text
            p = r.json()
            if mode == "execute":
                assert p["status"] == "completed", p["executions"]
                assert p["executions"][0]["status"] == "succeeded"
            else:
                assert p["executions"] == []
