import re
import secrets

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.config import Settings, get_settings
from ritesmith.core.audit import AuditLogger
from ritesmith.core.execution import ExecutionService
from ritesmith.core.generation import GenerationService
from ritesmith.core.generation_dispatcher import GenerationDispatcher
from ritesmith.core.idempotency import IdempotencyService
from ritesmith.core.planning import PlanBuilder
from ritesmith.core.workflow_generation import WorkflowGenerationService
from ritesmith.llm.base import LLMProvider
from ritesmith.llm.openai_provider import OpenAIProvider
from ritesmith.storage.postgres import get_db

# Called by Trama with the Trama token: completion callbacks and the approval gate's confirm.
_PLAN_COMPLETION = re.compile(r"^/plans/[^/]+/(?:complete|approval)$")


def _bearer_matches(supplied: str, secret: str | None) -> bool:
    return bool(secret) and secrets.compare_digest(supplied.encode(), f"Bearer {secret}".encode())


def require_service_token(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Authenticate REST callers when RITESMITH_API_TOKEN is configured.

    Applied to every REST router except /health, /metrics, /trama (own token) and
    /mcp (own token). A workflow's completion callback (rs_complete and
    onFailureCallback) may instead present the Trama token, which RiteSmith binds
    into the workflow at execution time.
    """
    if not settings.api_token:
        return
    supplied = request.headers.get("Authorization", "")
    if _bearer_matches(supplied, settings.api_token):
        return
    if _PLAN_COMPLETION.match(request.url.path) and _bearer_matches(supplied, settings.trama_token):
        return
    raise HTTPException(401, "Invalid service token", headers={"WWW-Authenticate": "Bearer"})


def get_audit(db: AsyncSession = Depends(get_db)) -> AuditLogger:
    return AuditLogger(db)


def get_idempotency(db: AsyncSession = Depends(get_db)) -> IdempotencyService:
    return IdempotencyService(db)


def get_llm_provider(request: Request, settings: Settings = Depends(get_settings)) -> LLMProvider:
    if not hasattr(request.app.state, "llm_provider"):
        request.app.state.llm_provider = OpenAIProvider(settings)
    return request.app.state.llm_provider


def get_generation_service(
    db: AsyncSession = Depends(get_db),
    llm: LLMProvider = Depends(get_llm_provider),
    settings: Settings = Depends(get_settings),
    audit: AuditLogger = Depends(get_audit),
) -> GenerationService:
    return GenerationService(db=db, llm=llm, settings=settings, audit=audit)


def get_plan_builder(
    db: AsyncSession = Depends(get_db),
    llm: LLMProvider = Depends(get_llm_provider),
    settings: Settings = Depends(get_settings),
    audit: AuditLogger = Depends(get_audit),
) -> PlanBuilder:
    return PlanBuilder(db=db, llm=llm, settings=settings, audit=audit)


def get_execution_service(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    audit: AuditLogger = Depends(get_audit),
) -> ExecutionService:
    return ExecutionService(db=db, settings=settings, audit=audit)


def get_generation_dispatcher(
    db: AsyncSession = Depends(get_db),
    llm: LLMProvider = Depends(get_llm_provider),
    settings: Settings = Depends(get_settings),
    audit: AuditLogger = Depends(get_audit),
) -> GenerationDispatcher:
    return GenerationDispatcher(db=db, llm=llm, settings=settings, audit=audit)


def get_workflow_generation_service(
    db: AsyncSession = Depends(get_db),
    llm: LLMProvider = Depends(get_llm_provider),
    settings: Settings = Depends(get_settings),
    audit: AuditLogger = Depends(get_audit),
) -> WorkflowGenerationService:
    return WorkflowGenerationService(db=db, llm=llm, settings=settings, audit=audit)
