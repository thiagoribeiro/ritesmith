"""Trama → RiteSmith integration endpoints.

POST /trama/execute — called by Trama workflow task nodes to invoke RiteSmith
capabilities (tool provider functions or registered Lua artifacts) without
calling external APIs directly.

Auth: Bearer token from RITESMITH_TRAMA_TOKEN config variable. The token is
embedded in generated workflow definitions at generation time.
"""

import asyncio

from fastapi import APIRouter, Depends, Header, HTTPException

from ritesmith.api.deps import get_execution_service
from ritesmith.config import Settings, get_settings
from ritesmith.core.execution import ExecutionService
from ritesmith.runtime.host_functions import get_capability
from ritesmith.runtime.providers.base import invoke_capability
from ritesmith.schemas.execution import (
    CreateExecutionRequest,
    TramaExecuteRequest,
    TramaExecuteResponse,
)
from ritesmith.workflows.semantic_validation import unknown_inputs

router = APIRouter(prefix="/trama", tags=["trama"])


@router.post("/execute", response_model=TramaExecuteResponse)
async def trama_execute(
    req: TramaExecuteRequest,
    authorization: str = Header(...),
    x_rs_plan: str | None = Header(None),
    x_rs_mcp_execution: str | None = Header(None),
    x_rs_mcp_grant: str | None = Header(None),
    service: ExecutionService = Depends(get_execution_service),
    settings: Settings = Depends(get_settings),
) -> TramaExecuteResponse:
    if not settings.trama_token:
        raise HTTPException(
            status_code=503, detail="Trama integration not configured — set RITESMITH_TRAMA_TOKEN"
        )
    if authorization != f"Bearer {settings.trama_token}":
        raise HTTPException(status_code=401, detail="Invalid token")

    # Kill switch: workflows started for a plan carry X-RS-Plan on every call
    # (injected at execution time). Once the plan is cancelled, refuse — the
    # task fails and the workflow stops instead of running out its iterations.
    plan_row = None
    status = None
    if x_rs_plan:
        from sqlalchemy import select

        from ritesmith.registry.models import Plan as PlanORM

        plan_row = (
            await service.db.execute(select(PlanORM).where(PlanORM.plan_id == x_rs_plan))
        ).scalar_one_or_none()
        status = plan_row.status if plan_row else None
        if status == "cancelled":
            raise HTTPException(status_code=409, detail=f"Plan {x_rs_plan} was cancelled")

    if req.capability_name:
        cap = get_capability(req.capability_name)
        if not cap:
            raise HTTPException(
                status_code=404, detail=f"Unknown capability: {req.capability_name}"
            )
        args = req.input or {}
        schema = getattr(cap, "input_schema", None)
        # A contract violation is a 422: Trama does not retry it, unlike a 500.
        unknown = unknown_inputs(schema, args)
        missing = [k for k in (schema or {}).get("required", []) if k not in args]
        if unknown or missing:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "invalid_input",
                    "capability": req.capability_name,
                    "unknown": unknown,
                    "missing": missing,
                    "accepted": sorted((schema or {}).get("properties", {})),
                },
            )
        from ritesmith.runtime.external_mcp_policy import (
            check_workflow_grant,
            grant_execution,
            privileged,
        )

        needs_grant = privileged(req.capability_name)
        if needs_grant and x_rs_plan and status not in ("approved", "executing", "persisted"):
            raise HTTPException(status_code=403, detail="Plan is not authorized to execute")
        if needs_grant and not check_workflow_grant(
            settings, x_rs_mcp_execution, x_rs_plan, req.capability_name, x_rs_mcp_grant
        ):
            raise HTTPException(status_code=403, detail="External MCP execution grant required")
        if needs_grant:
            from sqlalchemy import select

            from ritesmith.core.submissions import submission_expired
            from ritesmith.registry.models import Execution as ExecutionORM

            execution = (
                await service.db.execute(
                    select(ExecutionORM).where(ExecutionORM.execution_id == x_rs_mcp_execution)
                )
            ).scalar_one_or_none()
            if (
                execution is None
                or execution.status not in ("running", "waiting")
                or execution.plan_id != (x_rs_plan or None)
                or execution.dry_run
                # An unconfirmed submission keeps its grants only for a bounded window.
                or submission_expired(execution, settings)
            ):
                raise HTTPException(status_code=403, detail="External MCP execution is not active")
            if _awaits_approval(plan_row):
                # The gate's confirm step records the human decision before any privileged call.
                raise HTTPException(status_code=403, detail="Plan approval required")
        try:
            with grant_execution({req.capability_name} if needs_grant else set()):
                result = await asyncio.to_thread(invoke_capability, cap.callable, args)
        except TypeError as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "invalid_input",
                    "capability": req.capability_name,
                    "message": str(e),
                },
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
        if isinstance(result, dict):
            return TramaExecuteResponse(output=result)
        return TramaExecuteResponse(output={"result": result})

    if req.artifact_id:
        version, approval_token = _plan_approval(settings, plan_row, req.artifact_id)
        exec_ = await service.create_execution(
            CreateExecutionRequest(
                artifact_id=req.artifact_id,
                version=version,
                input=req.input,
                approval_token=approval_token,
            )
        )
        if exec_.status == "waiting" and exec_.delegated_execution_id:
            # A child workflow was admitted by Trama: that is this step's success.
            return TramaExecuteResponse(
                output={
                    "execution_id": exec_.execution_id,
                    "status": exec_.status,
                    "delegated_execution_id": exec_.delegated_execution_id,
                }
            )
        if exec_.status != "succeeded":
            # An empty 200 lets Trama advance despite rejection or missing approval.
            # An effect may already have been sent, so use a non-retryable response.
            raise HTTPException(
                status_code=422,
                detail={
                    "execution_id": exec_.execution_id,
                    "status": exec_.status,
                    "requires_approval": bool((exec_.error or {}).get("requires_approval")),
                },
            )
        return TramaExecuteResponse(output=exec_.output or {})

    raise HTTPException(status_code=422, detail="Either capability_name or artifact_id is required")


def _plan_approval(settings: Settings, plan_row, artifact_id: str) -> tuple[int | None, str | None]:
    """A human-approved plan also approves the helper artifacts its workflow calls.

    Only artifacts that belong to the plan, at the version pinned when it was built,
    and only while the plan is live. Anything else runs under ordinary policy.
    """
    from ritesmith.core.approval import issue_approval_token
    from ritesmith.core.planning import _pinned_versions

    if (
        plan_row is None
        or plan_row.approved_at is None
        or plan_row.status not in ("approved", "executing")
        or artifact_id not in (plan_row.artifact_ids or [])
    ):
        return None, None
    version = _pinned_versions(plan_row).get(artifact_id)
    if version is None:
        return None, None
    return version, issue_approval_token(settings, artifact_id, version)


def _awaits_approval(plan_row) -> bool:
    """A plan whose policy asked for a human decision that RiteSmith has not confirmed."""
    if plan_row is None or plan_row.approved_at is not None:
        return False
    return (plan_row.policy_decision or {}).get("decision") == "require_approval"
