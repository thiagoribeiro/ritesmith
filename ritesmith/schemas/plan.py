from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ritesmith.schemas.artifact import Artifact, ValidationResult
from ritesmith.workflows.examples import WORKFLOW_CONTEXT_SCHEMA, validate_examples


class PlanStatus(StrEnum):
    draft = "draft"
    proposed = "proposed"
    validating = "validating"
    blocked = "blocked"
    approved = "approved"
    rejected = "rejected"
    persisted = "persisted"
    executing = "executing"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"
    superseded = "superseded"  # replaced by a re-plan


class GenerationMode(StrEnum):
    propose = "propose"
    generate = "generate"
    validate_only = "validate_only"
    persist = "persist"
    execute = "execute"


class ReusePolicy(StrEnum):
    prefer_reuse = "prefer_reuse"
    force_new = "force_new"
    reuse_or_generate = "reuse_or_generate"


class PlanConstraints(BaseModel):
    allow_shell: bool = False
    allow_network: bool = True
    allow_filesystem: bool = False
    allow_workflow_creation: bool = True
    require_approval_for_execution: bool = False
    max_runtime_seconds: int | None = None
    polling_interval_seconds: int | None = None
    allowed_capabilities: list[str] | None = None
    denied_capabilities: list[str] | None = None

    model_config = ConfigDict(extra="allow")


class PlanStep(BaseModel):
    step_id: str
    title: str
    description: str | None = None
    status: str  # pending | running | completed | failed | skipped
    artifact_id: str | None = None
    capability_id: str | None = None
    details: dict | None = None


class PolicyDecision(BaseModel):
    decision: str  # allow | deny | require_approval
    reason: str | None = None
    required_approvals: list[str] | None = None
    blocked_capabilities: list[str] | None = None


class Plan(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    plan_id: str
    status: PlanStatus
    intent: str
    summary: str | None = None
    steps: list[PlanStep] = []
    artifacts: list[Artifact] = []
    validations: list[ValidationResult] = []
    policy_decision: PolicyDecision | None = None
    created_at: datetime
    updated_at: datetime
    approved_at: datetime | None = None
    metadata: dict | None = None
    # {execution_id, artifact_id, status, delegated_execution_id (Trama id), error}
    executions: list[dict] = []
    # What the plan's workflows will do, derived from their graphs (never from the
    # intent). Callers show this to the user as the confirmation.
    readback: str | None = None
    # Intent verification of this plan (only on creation): verdict match | mismatch |
    # unsure | error, reason, mode (shadow | enforce). See core/intent_verification.py.
    verification: dict | None = None


class CreatePlanRequest(BaseModel):
    intent: str = Field(..., min_length=1)
    requested_artifact_types: list[str] | None = None
    mode: GenerationMode = GenerationMode.propose
    reuse_policy: ReusePolicy = ReusePolicy.prefer_reuse
    constraints: PlanConstraints | None = None
    context: dict | None = Field(default=None, json_schema_extra=WORKFLOW_CONTEXT_SCHEMA)

    _validate_examples = field_validator("context")(validate_examples)
    replan_budget: int = Field(default=2, ge=0, le=5)
    callback_url: str | None = None


class CancelPlanRequest(BaseModel):
    reason: str | None = None


class CompletePlanRequest(BaseModel):
    status: str = "completed"  # "completed", "failed" or "rejected" (approval gate)
    summary: str | None = None


class ApprovePlanRequest(BaseModel):
    comment: str | None = None


class RejectPlanRequest(BaseModel):
    reason: str | None = None


class PersistArtifactsRequest(BaseModel):
    status: str = "validated"
