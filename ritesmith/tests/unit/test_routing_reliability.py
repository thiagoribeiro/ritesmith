"""Exercise service boundaries using actual PostgreSQL transactions."""

import asyncio

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ritesmith.config import Settings, get_settings
from ritesmith.core.execution import ExecutionService
from ritesmith.observability.metrics import http_request_duration
from ritesmith.registry.models import Artifact, Execution, IdempotencyKey
from ritesmith.schemas.execution import CreateExecutionRequest
from ritesmith.tests.factories import make_artifact, unique


@pytest.mark.asyncio
async def test_racing_replays_reserve_one_execution(db_engine):
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as db:
        artifact, _ = await make_artifact(db)
        await db.commit()
    key = unique()
    request = CreateExecutionRequest(artifact_id=artifact.artifact_id, idempotency_key=key)
    barrier = asyncio.Barrier(2)

    async def submit(race=False):
        async with sessions() as db:
            service = ExecutionService(db, get_settings())
            if race:
                lookup = service._find_by_idempotency_key

                async def synchronized(k):
                    record = await lookup(k)
                    if record is None:
                        await asyncio.wait_for(barrier.wait(), timeout=5)
                    return record

                service._find_by_idempotency_key = synchronized
            result = await service.create_execution(request)
            await db.commit()
            return result.execution_id

    try:
        first, second = await asyncio.gather(submit(True), submit(True))
        assert first == second
        assert set(await asyncio.gather(*(submit() for _ in range(50)))) == {first}
        async with sessions() as db:
            record = (
                await db.scalars(select(Execution).where(Execution.idempotency_key == key))
            ).one()
            assert record.execution_id == first
            assert record.status == "succeeded"
    finally:
        # Independent commits are visible outside the per-test rollback fixture.
        async with sessions.begin() as db:
            await db.execute(delete(IdempotencyKey).where(IdempotencyKey.key == key))
            await db.execute(delete(Execution).where(Execution.idempotency_key == key))
            await db.execute(delete(Artifact).where(Artifact.artifact_id == artifact.artifact_id))


@pytest.mark.asyncio
async def test_disabled_workflow_has_no_receipt(db_session):
    artifact, _ = await make_artifact(
        db_session, artifact_type="trama_workflow", content='{"nodes":[]}'
    )
    settings = get_settings().model_copy(
        update={"workflow_delegation_enabled": False, "workflow_engine_url": None}
    )
    result = await ExecutionService(db_session, settings).create_execution(
        CreateExecutionRequest(artifact_id=artifact.artifact_id)
    )
    assert result.status == "failed"
    assert not result.delegated_execution_id


@pytest.mark.asyncio
async def test_unapproved_child_cannot_acknowledge_workflow(db_session, make_client):
    artifact, _ = await make_artifact(db_session, risk_level="high")
    settings = get_settings().model_copy(update={"trama_token": unique()})
    async with make_client(settings=settings) as client:
        resp = await client.post(
            "/trama/execute",
            json={"artifact_id": artifact.artifact_id},
            headers={"Authorization": f"Bearer {settings.trama_token}"},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_execution_id_does_not_create_a_new_histogram(client):
    before = len(http_request_duration._metrics)
    for _ in range(10):
        resp = await client.get(f"/executions/{unique()}")
        assert resp.status_code == 404
    assert len(http_request_duration._metrics) <= before + 1


def test_global_mcp_name_collision():
    servers = [
        {
            "name": server,
            "url": "https://example.invalid",
            "tools": {
                "echo": {
                    "alias": alias,
                    "effect": "read",
                    "profile": profile,
                    "direct": True,
                }
            },
        }
        for server, alias, profile in [
            ("room", "test__echo", "readonly_network"),
            ("room__test", "echo", "sensitive_personal"),
        ]
    ]
    with pytest.raises(ValueError, match="Duplicate MCP tool name"):
        Settings(mcp_servers=servers)


@pytest.mark.asyncio
async def test_configured_token_required_for_approval_and_execution(db_session, make_client):
    artifact, _ = await make_artifact(db_session)
    settings = get_settings().model_copy(update={"api_token": unique()})
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    path = f"/artifacts/{artifact.artifact_id}/versions/1/approve"
    async with make_client(settings=settings) as client:
        assert (await client.post(path)).status_code == 401
        assert (
            await client.post(
                "/executions",
                headers={"Authorization": "Bearer wrong"},
                json={"artifact_id": artifact.artifact_id},
            )
        ).status_code == 401
        assert (await client.post(path, headers=headers)).status_code == 200
        assert (
            await client.post(
                "/executions", headers=headers, json={"artifact_id": artifact.artifact_id}
            )
        ).status_code == 201
