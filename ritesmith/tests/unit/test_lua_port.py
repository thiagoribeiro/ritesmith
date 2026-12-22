"""Legacy lua_script artifacts are ported to Luau and keep working by their old id."""

import asyncio

from ritesmith.config import Settings
from ritesmith.core.execution import ExecutionService
from ritesmith.core.lua_port import port_lua_artifacts
from ritesmith.registry.models import Artifact as ArtifactORM
from ritesmith.schemas.execution import CreateExecutionRequest, ExecutionStatus
from ritesmith.tests.factories import make_artifact, make_generation_job, unique
from ritesmith.tests.fakes.llm import ScriptedLLM, repair_response, script_response

PORTED = (
    "function run(input: { [string]: any }, context: { [string]: any }) "
    'return { answer = "ported" } end'
)
SETTINGS = Settings(require_tests_min_risk="off", generation_parallel_tests=False)


async def test_port_replaces_and_redirects_legacy_script(db_session, monkeypatch):
    monkeypatch.setattr("ritesmith.core.generation.luau_available", lambda: True)
    goal = unique("legacy goal")
    legacy, _ = await make_artifact(
        db_session,
        artifact_type="lua_script",
        content="function run(input, context) return { answer = 'lua' } end",
    )
    await make_generation_job(db_session, goal=goal, final_artifact_id=legacy.artifact_id)
    llm = ScriptedLLM().queue("generate_luau", script_response(PORTED))
    llm.queue("repair_luau", *[repair_response(PORTED)] * 3)

    dry = await port_lua_artifacts(db_session, llm, SETTINGS, dry_run=True)
    assert legacy.artifact_id in dry.pending and not llm.calls

    report = await port_lua_artifacts(db_session, llm, SETTINGS)
    assert legacy.artifact_id in report.ported, report.failed
    replacement = report.ported[legacy.artifact_id]
    assert llm.called("generate_luau")[0]["goal"] == goal

    row = await db_session.get(ArtifactORM, legacy.artifact_id)
    await db_session.refresh(row)
    assert row.status in ("deprecated", "archived")
    # Ported once: a second run finds nothing left to do.
    assert legacy.artifact_id not in (await port_lua_artifacts(db_session, llm, SETTINGS)).ported

    result = await ExecutionService(db=db_session, settings=SETTINGS).create_execution(
        CreateExecutionRequest(artifact_id=legacy.artifact_id, input={})
    )
    assert result.artifact_id == replacement
    assert result.status == ExecutionStatus.succeeded, result.error
    assert result.output == {"answer": "ported"}


async def test_unported_legacy_script_fails_and_is_retired(db_session, monkeypatch):
    regenerated = []

    async def regen(self, artifact_id, version_orm):
        regenerated.append(artifact_id)

    monkeypatch.setattr(ExecutionService, "_background_regen", regen)
    legacy, _ = await make_artifact(
        db_session,
        artifact_type="lua_script",
        content="function run(input, context) return {} end",
    )
    result = await ExecutionService(db=db_session, settings=SETTINGS).create_execution(
        CreateExecutionRequest(artifact_id=legacy.artifact_id, input={})
    )
    assert result.status == ExecutionStatus.failed
    assert "no longer supported" in result.error["message"]
    await asyncio.sleep(0)
    assert regenerated == [legacy.artifact_id]
