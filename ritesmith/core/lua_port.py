"""Port legacy lua_script artifacts to luau_script.

The Lua runtime is gone. Each live lua_script artifact is regenerated in Luau from
its original goal (the GenerationJob that produced it, else its description), with
the same input/output contract and runtime profile. On success the legacy artifact
is deprecated and records ``ported_to`` in its version metadata, so executions that
still use the old id (stored workflows, clients) run the replacement instead.

Run it once per deployment, before or right after upgrading:

    python scripts/port_lua_artifacts.py --dry-run
    python scripts/port_lua_artifacts.py
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.config import Settings
from ritesmith.core.exceptions import InvalidTransitionError
from ritesmith.registry.models import Artifact, ArtifactVersion, GenerationJob

log = logging.getLogger(__name__)

_SKIP_STATUSES = ("archived", "rejected")  # retired: nothing runs them


@dataclass
class PortReport:
    ported: dict[str, str] = field(default_factory=dict)  # legacy id → luau id
    failed: dict[str, str] = field(default_factory=dict)  # legacy id → reason
    pending: list[str] = field(default_factory=list)  # dry run: what would be ported


async def _legacy(db: AsyncSession) -> list[tuple[Artifact, ArtifactVersion]]:
    rows = await db.execute(
        select(Artifact, ArtifactVersion)
        .join(
            ArtifactVersion,
            (Artifact.artifact_id == ArtifactVersion.artifact_id)
            & (Artifact.current_version == ArtifactVersion.version),
        )
        .where(Artifact.artifact_type == "lua_script", Artifact.status.not_in(_SKIP_STATUSES))
        .order_by(Artifact.created_at)
    )
    return [
        (artifact, version)
        for artifact, version in rows.all()
        if not (version.metadata_ or {}).get("ported_to")
    ]


async def _goal(db: AsyncSession, artifact: Artifact) -> str:
    job = (
        await db.execute(
            select(GenerationJob)
            .where(GenerationJob.final_artifact_id == artifact.artifact_id)
            .order_by(GenerationJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return (
        (job.goal if job else None)
        or artifact.usage_description
        or artifact.description
        or artifact.name
    )


async def port_lua_artifacts(
    db: AsyncSession,
    llm,
    settings: Settings,
    *,
    dry_run: bool = False,
    limit: int | None = None,
) -> PortReport:
    from ritesmith.core.generation import GenerationService
    from ritesmith.registry.service import RegistryService
    from ritesmith.schemas.generation import GenerateScriptRequest, ScriptConstraints

    report = PortReport()
    legacy = await _legacy(db)
    for artifact, version in legacy[:limit]:
        if dry_run:
            report.pending.append(artifact.artifact_id)
            continue
        meta = dict(version.metadata_ or {})
        try:
            generated = await GenerationService(db, llm, settings).generate_script(
                GenerateScriptRequest(
                    intent=await _goal(db, artifact),
                    save=True,
                    input_schema=version.input_schema,
                    output_schema=version.output_schema,
                    constraints=ScriptConstraints(
                        runtime_profile=meta.get("runtime_profile", "transform_only"),
                        reuse_policy="force_new",
                    ),
                )
            )
            replacement = generated.artifact.artifact_id
            if not replacement or generated.artifact.artifact_type != "luau_script":
                raise RuntimeError("generation did not persist a luau_script")
        except Exception as exc:
            await db.rollback()
            report.failed[artifact.artifact_id] = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("lua port failed artifact=%s: %s", artifact.artifact_id, exc)
            continue
        version.metadata_ = {**meta, "ported_to": replacement}
        if artifact.status != "deprecated":
            try:
                await RegistryService(db).update_artifact_status(artifact.artifact_id, "deprecated")
            except InvalidTransitionError:  # e.g. never approved: retire it instead
                await RegistryService(db).update_artifact_status(artifact.artifact_id, "archived")
        await db.commit()
        report.ported[artifact.artifact_id] = replacement
        log.info("lua port artifact=%s -> %s", artifact.artifact_id, replacement)
    return report
