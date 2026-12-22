"""Close workflow delegations whose acceptance Trama never confirmed.

A submission whose reply was lost stays ``waiting`` with ``submission_unknown``
so a late Trama callback can still complete its plan. That uncertainty must not
last forever: after ``submission_unknown_ttl_seconds`` the execution is closed,
its external MCP grants stop working (see /trama/execute) and an open plan is
failed with a callback, so clients stop showing it as possibly active.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.config import Settings
from ritesmith.registry.models import Execution as ExecutionORM
from ritesmith.registry.models import Plan as PlanORM

log = logging.getLogger(__name__)

UNCONFIRMED_SUMMARY = "O executor não confirmou o recebimento do workflow"
_INTERVAL_SECONDS = 60


def submission_expired(execution, settings: Settings, now: datetime | None = None) -> bool:
    """True for an unconfirmed submission older than the configured window."""
    error = execution.error_json or {}
    if not error.get("submission_unknown") or execution.delegated_execution_id:
        return False
    created = execution.created_at
    if created is None:
        return True
    now = now or datetime.now(UTC)
    return now - created >= timedelta(seconds=settings.submission_unknown_ttl_seconds)


async def expire_unconfirmed_submissions(db: AsyncSession, settings: Settings) -> int:
    """Close expired unconfirmed submissions, one per transaction. Returns how many."""
    from ritesmith.core.audit import AuditLogger
    from ritesmith.core.planning import PlanBuilder
    from ritesmith.schemas.plan import PlanStatus

    builder = PlanBuilder(db=db, llm=None, settings=settings, audit=AuditLogger(db))
    closed = 0
    while True:
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=settings.submission_unknown_ttl_seconds)
        execution = (
            await db.execute(
                select(ExecutionORM)
                .where(
                    ExecutionORM.status == "waiting",
                    ExecutionORM.delegated_execution_id.is_(None),
                    ExecutionORM.error_json["submission_unknown"].as_boolean().is_(True),
                    ExecutionORM.created_at <= cutoff,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if execution is None:
            await db.commit()
            return closed
        plan = None
        if execution.plan_id:
            plan = (
                await db.execute(
                    select(PlanORM).where(PlanORM.plan_id == execution.plan_id).with_for_update()
                )
            ).scalar_one_or_none()
        # A late callback may already have completed the plan: keep its outcome.
        succeeded = plan is not None and plan.status == PlanStatus.completed
        execution.status = "succeeded" if succeeded else "failed"
        execution.error_json = {
            **(execution.error_json or {}),
            "submission_unconfirmed": not succeeded,
        }
        execution.finished_at = now
        await db.flush()
        if plan is not None and plan.status in (PlanStatus.approved, PlanStatus.executing):
            await builder._finish(plan, PlanStatus.failed, UNCONFIRMED_SUMMARY)  # commits
        else:
            await db.commit()
        closed += 1
        log.warning(
            "submission_unconfirmed execution=%s plan=%s", execution.execution_id, execution.plan_id
        )


async def run_forever(settings: Settings) -> None:
    from ritesmith.storage.postgres import AsyncSessionLocal

    while True:
        await asyncio.sleep(_INTERVAL_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                await expire_unconfirmed_submissions(db, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("submission reaper failed: %s", type(exc).__name__)
