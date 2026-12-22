from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.api.deps import get_plan_builder
from ritesmith.core.planning import PlanBuilder
from ritesmith.registry.models import AuditEvent
from ritesmith.schemas.plan import (
    ApprovePlanRequest,
    CancelPlanRequest,
    CompletePlanRequest,
    CreatePlanRequest,
    GenerationMode,
    Plan,
    PlanStatus,
    RejectPlanRequest,
)
from ritesmith.storage.postgres import get_db

router = APIRouter(prefix="/plans", tags=["plans"])


@router.get("", response_model=list[Plan])
async def list_plans(
    status: list[str] | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    builder: PlanBuilder = Depends(get_plan_builder),
) -> list[Plan]:
    return await builder.list_plans(status=status, limit=limit)


@router.post("", response_model=Plan, status_code=201)
async def create_plan(
    req: CreatePlanRequest,
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    plan = await builder.build_plan(req)
    if req.mode == GenerationMode.execute and plan.status == PlanStatus.approved:
        await builder.submit(plan)
    return plan


@router.get("/{plan_id}", response_model=Plan)
async def get_plan(
    plan_id: str,
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.get_plan(plan_id)


@router.get("/{plan_id}/transcript")
async def get_plan_transcript(plan_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    """Tool calls of an agent-mode generation, including generations that failed (422)."""
    rows = (
        await db.execute(
            select(AuditEvent)
            .where(
                AuditEvent.event_type == "generation.agent_transcript",
                AuditEvent.entity_type == "plan",
                AuditEvent.entity_id == plan_id,
            )
            .order_by(AuditEvent.created_at)
        )
    ).scalars()
    attempts = [{"at": r.created_at.isoformat(), **(r.payload or {})} for r in rows]
    if not attempts:
        raise HTTPException(status_code=404, detail=f"No agent transcript for {plan_id}")
    return {"plan_id": plan_id, "attempts": attempts}


@router.post("/{plan_id}/approve", response_model=Plan)
async def approve_plan(
    plan_id: str,
    req: ApprovePlanRequest = ApprovePlanRequest(),
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.approve_plan(plan_id, req)


@router.post("/{plan_id}/approval", response_model=Plan)
async def confirm_approval(
    plan_id: str,
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    """The approval gate's confirm step (Trama token): RiteSmith re-reads the decision
    from the approval service and records it."""
    return await builder.confirm_approval(plan_id)


@router.post("/{plan_id}/reject", response_model=Plan)
async def reject_plan(
    plan_id: str,
    req: RejectPlanRequest = RejectPlanRequest(),
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.reject_plan(plan_id, req)


@router.post("/{plan_id}/cancel", response_model=Plan)
async def cancel_plan(
    plan_id: str,
    req: CancelPlanRequest = CancelPlanRequest(),
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.cancel_plan(plan_id, req.reason)


@router.post("/{plan_id}/complete", response_model=Plan)
async def complete_plan(
    plan_id: str,
    req: CompletePlanRequest = CompletePlanRequest(),
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.complete_plan(plan_id, req)


@router.post("/{plan_id}/artifacts", response_model=Plan)
async def persist_artifacts(
    plan_id: str,
    builder: PlanBuilder = Depends(get_plan_builder),
) -> Plan:
    return await builder.persist_artifacts(plan_id)
