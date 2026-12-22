"""PlanBuilder — orquestrador central do ciclo intent → artifact(s) → policy → plan.

Fluxo principal (build_plan):
1. Analisa intent via LLM (analyze_intent) → IntentAnalysis
2. Busca FTS por artifacts reutilizáveis
3. Para cada artifact type necessário:
   - reuse_policy=prefer_reuse e bom match → reusa
   - Caso contrário → GenerationService.generate_script()
4. Avalia política via PolicyEngine para cada artifact
5. Determina status do plano: blocked | proposed | approved
6. Persiste Plan (sempre) + artifacts (se mode=persist ou execute)
7. Retorna Plan schema
"""

import json
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.api.routes.artifacts import _build_artifact
from ritesmith.config import Settings
from ritesmith.core.audit import AuditLogger
from ritesmith.core.exceptions import InvalidTransitionError, NotFoundError
from ritesmith.core.execution import ExecutionService
from ritesmith.core.generation import GenerationService
from ritesmith.core.generation_budget import bounded_generation
from ritesmith.core.ids import generate_id
from ritesmith.core.policy import PolicyEngine
from ritesmith.core.proposal import prepare_proposal
from ritesmith.core.workflow_generation import WorkflowGenerationService
from ritesmith.llm.base import IntentAnalysis, LLMProvider
from ritesmith.observability.generation import current_trace, stage
from ritesmith.registry.models import Artifact as ArtifactORM
from ritesmith.registry.models import ArtifactVersion as ArtifactVersionORM
from ritesmith.registry.models import Execution as ExecutionORM
from ritesmith.registry.models import Plan as PlanORM
from ritesmith.registry.service import RegistryService
from ritesmith.runtime.external_mcp_policy import effective_risk
from ritesmith.schemas.artifact import Artifact, ArtifactStatus, ValidationResult
from ritesmith.schemas.execution import CreateExecutionRequest, ExecutionStatus
from ritesmith.schemas.generation import (
    GenerateScriptRequest,
    GenerateWorkflowRequest,
    ScriptConstraints,
)
from ritesmith.schemas.plan import (
    ApprovePlanRequest,
    CompletePlanRequest,
    CreatePlanRequest,
    GenerationMode,
    Plan,
    PlanConstraints,
    PlanStatus,
    PlanStep,
    PolicyDecision,
    RejectPlanRequest,
    ReusePolicy,
)
from ritesmith.schemas.policy import PolicyDecisionValue, PolicyEvaluationRequest

# The intent model may say "lua_script" for "a script": scripts are always Luau.
_SCRIPT_ALIASES = {"lua_script": "luau_script"}

_PRIVATE_URL_PREFIXES = (
    "http://localhost",
    "https://localhost",
    "http://127.",
    "https://127.",
    "http://10.",
    "https://10.",
    "http://172.16.",
    "https://172.16.",
    "http://192.168.",
    "https://192.168.",
    "http://0.0.0.0",
    "https://0.0.0.0",
    "http://[::1]",
    "https://[::1]",
)


def _is_safe_callback_url(url: str, allowed_hosts: Iterable[str] = ()) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    if allowed_hosts and urlparse(url).hostname in set(allowed_hosts):
        return True
    return not any(url.startswith(p) for p in _PRIVATE_URL_PREFIXES)


def _pinned_versions(row: PlanORM) -> dict[str, int]:
    """Artifact versions recorded when the plan was built (absent on older plans)."""
    pinned: dict[str, int] = {}
    for step in row.steps or []:
        version = (step.get("details") or {}).get("version")
        if step.get("artifact_id") and type(version) is int:
            pinned[step["artifact_id"]] = version
    return pinned


def _parse_allowed_hosts(raw: str) -> tuple[str, ...]:
    return tuple(h.strip() for h in raw.split(",") if h.strip())


_CALLBACK_ATTEMPTS = 3


async def _fire_callback(
    callback_url: str,
    plan_id: str,
    status: str,
    summary: str | None,
    allowed_hosts: Iterable[str] = (),
    extra: dict | None = None,
) -> None:
    import asyncio
    import logging

    import httpx

    log = logging.getLogger(__name__)
    if not _is_safe_callback_url(callback_url, allowed_hosts):
        log.warning("plan.callback blocked unsafe url plan=%s url=%r", plan_id, callback_url)
        return
    body = {"plan_id": plan_id, "status": status, "summary": summary or ""}
    if extra:
        body.update({k: v for k, v in extra.items() if k not in body})
    for attempt in range(1, _CALLBACK_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(callback_url, json=body)
            if resp.status_code < 500:
                log.info(
                    "plan.callback fired plan=%s status=%s http=%s",
                    plan_id,
                    status,
                    resp.status_code,
                )
                return
            log.warning(
                "plan.callback http=%s plan=%s attempt=%d", resp.status_code, plan_id, attempt
            )
        except Exception as exc:
            log.warning("plan.callback failed plan=%s attempt=%d: %s", plan_id, attempt, exc)
        if attempt < _CALLBACK_ATTEMPTS:
            await asyncio.sleep(2**attempt)


_ALLOWED_TRANSITIONS: dict[PlanStatus, set[PlanStatus]] = {
    PlanStatus.draft: {PlanStatus.proposed, PlanStatus.blocked},
    PlanStatus.proposed: {
        PlanStatus.approved,
        PlanStatus.rejected,
        PlanStatus.blocked,
        PlanStatus.cancelled,
    },
    PlanStatus.approved: {
        PlanStatus.persisted,
        PlanStatus.executing,
        PlanStatus.completed,
        PlanStatus.failed,
        PlanStatus.rejected,
        PlanStatus.cancelled,
    },
    PlanStatus.persisted: {
        PlanStatus.executing,
        PlanStatus.completed,
        PlanStatus.failed,
        PlanStatus.cancelled,
    },
    PlanStatus.executing: {
        PlanStatus.completed,
        PlanStatus.failed,
        PlanStatus.rejected,
        PlanStatus.cancelled,
    },
    PlanStatus.failed: {PlanStatus.superseded},
}


def plan_readback(artifacts: list[Artifact], start: datetime, settings: Settings) -> str | None:
    """Readback of every workflow in the plan; None when there is none to describe."""
    from ritesmith.workflows.readback import describe

    parts = []
    for artifact in artifacts:
        if artifact.artifact_type.value != "trama_workflow" or not artifact.content:
            continue
        try:
            definition = json.loads(artifact.content)
            parts.append(describe(definition, start=start, timezone=settings.local_timezone).text)
        except Exception:  # a readback must never break plan creation
            logging.getLogger(__name__).warning(
                "readback failed artifact=%s", artifact.artifact_id, exc_info=True
            )
    return "\n".join(parts) or None


class PlanBuilder:
    def __init__(
        self,
        db: AsyncSession,
        llm: LLMProvider,
        settings: Settings,
        audit: AuditLogger | None = None,
    ):
        self.db = db
        self.llm = llm
        self.settings = settings
        self.audit = audit
        self.registry = RegistryService(db)
        self.policy = PolicyEngine(settings)
        self._generation_service = GenerationService(db=db, llm=llm, settings=settings, audit=audit)
        self._workflow_service = WorkflowGenerationService(
            db=db, llm=llm, settings=settings, audit=audit
        )

    @bounded_generation
    async def build_plan(self, req: CreatePlanRequest) -> Plan:
        constraints = req.constraints or PlanConstraints()
        plan_id = generate_id("plan")

        proposal = None
        recall = None
        reusable = None
        if (
            req.requested_artifact_types
            or "presence_reminder" in (req.context or {})
            or (
                self.settings.generation_semantic_workflows
                and (req.context or {}).get("workflow_continuation", {}).get("intent") == req.intent
            )
        ):
            explicit_types = [
                _SCRIPT_ALIASES.get(t, t)
                for t in req.requested_artifact_types or ["trama_workflow"]
            ]
            intent_analysis = IntentAnalysis(
                artifact_types=explicit_types,
                requires_workflow="trama_workflow" in explicit_types,
                requires_lua="luau_script" in explicit_types,
                requires_network=constraints.allow_network,
                summary=req.intent,
            )
        else:
            profile = (
                "trusted_internal"
                if self.settings.casp_providers
                else "readonly_network"
                if constraints.allow_network
                else "transform_only"
            )
            proposal, recall, reusable = await prepare_proposal(
                self.db,
                self.llm,
                self.settings,
                goal=req.intent,
                constraints={**constraints.model_dump(), "reuse_policy": req.reuse_policy.value},
                context=req.context,
                profile=profile,
                audit=self.audit,
                plan_id=plan_id,
            )
            if reusable is not None:
                kind = reusable.artifact.artifact_type.value
                intent_analysis = IntentAnalysis(
                    artifact_types=[kind],
                    requires_workflow=kind == "trama_workflow",
                    requires_lua=kind == "luau_script",
                    summary=req.intent,
                )
            elif proposal is not None:
                initial_proposal, proposal_stats = proposal
                intent_analysis = initial_proposal.analysis
            else:
                with stage("intent", "mixed"):
                    intent_analysis, _ = await self.llm.analyze_intent(
                        goal=req.intent, constraints=constraints.model_dump(), context=req.context
                    )

        # 2. Determine which artifact types to generate.
        artifact_types = [
            _SCRIPT_ALIASES.get(t, t)
            for t in req.requested_artifact_types
            or intent_analysis.artifact_types
            or ["luau_script"]
        ]
        # A workflow can reference a script generated by the same proposal.
        artifact_types = sorted(dict.fromkeys(artifact_types), key=lambda t: t != "luau_script")

        trace = current_trace.get()
        if trace is not None:
            trace.has_dependencies = len(artifact_types) > 1
        # 3. Search for reusable artifacts and generate
        steps: list[PlanStep] = []
        artifacts: list[Artifact] = []
        validations: list[ValidationResult] = []
        policy_decisions: list[PolicyDecision] = []
        any_blocked = False
        any_requires_approval = False

        for i, artifact_type in enumerate(artifact_types):
            step_id = f"step_{i + 1}"

            if artifact_type == "luau_script":
                step, artifact, validation = await self._handle_lua_artifact(
                    req=req,
                    constraints=constraints,
                    plan_id=plan_id,
                    step_id=step_id,
                    artifact_type=artifact_type,
                    intent_analysis=intent_analysis,
                    initial=(initial_proposal.script, proposal_stats)
                    if proposal is not None and initial_proposal.script is not None
                    else None,
                    recall=recall,
                    pre_reused=reusable,
                    initial_tests=(initial_proposal._test_cases, initial_proposal._tests_attempted)
                    if proposal is not None
                    else None,
                )
            elif artifact_type == "trama_workflow":
                step, artifact, validation = await self._handle_workflow_artifact(
                    req=req,
                    plan_id=plan_id,
                    step_id=step_id,
                    initial=(initial_proposal.workflow, proposal_stats)
                    if proposal is not None and initial_proposal.workflow is not None
                    else None,
                    recall=recall,
                    pre_reused=reusable,
                    available_scripts=[
                        a for a in artifacts if a.artifact_type.value == "luau_script"
                    ],
                )
            else:
                step = PlanStep(
                    step_id=step_id,
                    title=f"Generate {artifact_type}",
                    description=f"Unsupported artifact type: {artifact_type}",
                    status="skipped",
                )
                artifact = None
                validation = None

            steps.append(step)
            if step.status == "failed":
                any_blocked = True
            if artifact:
                artifacts.append(artifact)
            if validation:
                validations.append(validation)

            # 4. Policy evaluation per artifact
            if artifact:
                # Same inputs as ExecutionService, so an approved plan is not refused later.
                meta = artifact.metadata or {}
                artifact.risk_level = effective_risk(
                    artifact_type, artifact.content, artifact.risk_level, artifact.runtime_profile
                )
                policy_req = PolicyEvaluationRequest(
                    operation="execute",
                    artifact_type=artifact_type,
                    risk_level=artifact.risk_level,
                    runtime_profile=meta.get("runtime_profile"),
                    manual=meta.get("source") == "manual",
                    certification=meta.get("certification"),
                )
                decision = self.policy.evaluate(policy_req)
                plan_decision = PolicyDecision(
                    decision=decision.decision,
                    reason=decision.reason,
                )
                policy_decisions.append(plan_decision)

                if decision.decision == PolicyDecisionValue.deny:
                    any_blocked = True
                    step.status = "blocked"
                elif decision.decision == PolicyDecisionValue.require_approval:
                    any_requires_approval = True

        # 4b. Does what was built do what the user asked, in their own words?
        readback = plan_readback(artifacts, datetime.now(UTC), self.settings)
        verification = await self._verify_intent(req, readback) if not any_blocked else None
        mismatch = (
            verification is not None
            and verification["mode"] == "enforce"
            and verification["verdict"] == "mismatch"
        )
        if mismatch and self._can_regenerate(req, artifacts):
            # One more generation, told exactly what did not match the user's words.
            retry = await self._regenerate_with_feedback(req, plan_id, verification)
            if retry is not None:
                step, artifact, validation = retry
                index = next(
                    i for i, a in enumerate(artifacts) if a.artifact_type.value == "trama_workflow"
                )
                artifacts[index] = artifact
                steps[index] = step  # single-artifact plans only (_can_regenerate)
                if validation:
                    validations.append(validation)
                readback = plan_readback(artifacts, datetime.now(UTC), self.settings)
                first = verification
                verification = await self._verify_intent(req, readback) or first
                verification["retried_after"] = {
                    k: first.get(k) for k in ("verdict", "reason", "built")
                }
                mismatch = verification["verdict"] == "mismatch"
        if mismatch:
            any_blocked = True

        # 5. Determine plan status. An execute-mode plan that needs a human decision is
        # approved to run behind the approval gate; without an approval service it is
        # blocked rather than left waiting for an approval nobody can give.
        needs_human = any_requires_approval or bool(
            req.constraints and req.constraints.require_approval_for_execution
        )
        gate_unavailable = (
            needs_human and req.mode == GenerationMode.execute and not self.settings.approval_url
        )
        if any_blocked or gate_unavailable:
            plan_status = PlanStatus.blocked
        elif needs_human and req.mode != GenerationMode.execute:
            plan_status = PlanStatus.proposed
        else:
            plan_status = PlanStatus.approved

        # Aggregate policy decision
        aggregate_policy: PolicyDecision | None = None
        if policy_decisions:
            decisions = [d.decision for d in policy_decisions]
            if PolicyDecisionValue.deny in decisions:
                aggregate_policy = PolicyDecision(
                    decision=PolicyDecisionValue.deny,
                    reason="One or more artifacts were denied by policy",
                )
            elif PolicyDecisionValue.require_approval in decisions:
                aggregate_policy = PolicyDecision(
                    decision=PolicyDecisionValue.require_approval,
                    reason="One or more artifacts require approval",
                )
            else:
                aggregate_policy = PolicyDecision(
                    decision=PolicyDecisionValue.allow, reason="All artifacts approved by policy"
                )

        if mismatch:
            aggregate_policy = PolicyDecision(
                decision=PolicyDecisionValue.deny,
                reason=f"O que foi construído não corresponde ao pedido: {verification['reason']}",
            )
        elif gate_unavailable:
            aggregate_policy = PolicyDecision(
                decision=PolicyDecisionValue.deny,
                reason="Aprovação indisponível: configure RITESMITH_APPROVAL_URL",
            )
        elif needs_human and not any_blocked:
            # Recorded on the plan: privileged callbacks wait for the gate's confirmation.
            aggregate_policy = PolicyDecision(
                decision=PolicyDecisionValue.require_approval,
                reason=(aggregate_policy.reason if aggregate_policy else "Approval requested"),
            )

        # 6. Persist plan
        save_artifacts = req.mode in (GenerationMode.persist, GenerationMode.execute)
        artifact_ids: list[str] = []

        if save_artifacts:
            persisted = []
            persisted_ids = {}
            for artifact in artifacts:
                if artifact.artifact_type.value == "trama_workflow" and persisted_ids:
                    definition = json.loads(artifact.content)

                    def bind_persisted(value):
                        if isinstance(value, list):
                            for item in value:
                                bind_persisted(item)
                        elif isinstance(value, dict):
                            old = value.get("artifact_id")
                            if old in persisted_ids:
                                value["artifact_id"] = persisted_ids[old]
                            for item in value.values():
                                bind_persisted(item)

                    bind_persisted(definition)
                    for node in definition.get("nodes", []):
                        body = node.get("action", {}).get("request", {}).get("body", {})
                        if isinstance(body, dict) and body.get("artifact_id") in persisted_ids:
                            body["artifact_id"] = persisted_ids[body["artifact_id"]]
                    artifact.content = json.dumps(definition)

                if artifact.status == ArtifactStatus.draft and artifact.content:
                    art_orm, ver_orm = await self.registry.create_artifact(
                        name=artifact.name,
                        artifact_type=artifact.artifact_type.value,
                        content=artifact.content,
                        description=artifact.description,
                        tags=artifact.tags,
                        input_schema=artifact._input_schema,
                        output_schema=artifact._output_schema,
                        risk_level=artifact.risk_level or "low",
                        generated_by_plan_id=plan_id,
                        metadata={
                            **(artifact.metadata or {}),
                            "runtime_profile": artifact.runtime_profile,
                        },
                    )
                    persisted_ids[artifact.artifact_id] = art_orm.artifact_id
                    persisted.append(_build_artifact(art_orm, ver_orm))
                    artifact_ids.append(art_orm.artifact_id)
                else:
                    persisted.append(artifact)
                    if artifact.artifact_id:
                        artifact_ids.append(artifact.artifact_id)
            for step in steps:
                step.artifact_id = persisted_ids.get(step.artifact_id, step.artifact_id)
            artifacts = persisted
        else:
            artifact_ids = [a.artifact_id for a in artifacts if a.artifact_id]

        # Pin the reviewed versions: approval later runs exactly these, not a newer one.
        versions = {a.artifact_id: a.version for a in artifacts if a.artifact_id}
        for step in steps:
            if step.artifact_id in versions:
                step.details = {**(step.details or {}), "version": versions[step.artifact_id]}

        now = datetime.now(UTC)
        plan_orm = PlanORM(
            plan_id=plan_id,
            status=plan_status.value,
            intent=req.intent,
            summary=intent_analysis.summary,
            mode=req.mode.value,
            reuse_policy=req.reuse_policy.value,
            constraints=constraints.model_dump(),
            context=req.context,
            steps=[s.model_dump() for s in steps],
            artifact_ids=artifact_ids if artifact_ids else None,
            policy_decision=aggregate_policy.model_dump() if aggregate_policy else None,
            callback_url=req.callback_url,
            created_at=now,
            updated_at=now,
        )
        self.db.add(plan_orm)
        await self.db.flush()

        if self.audit:
            await self.audit.log_event(
                "plan.created",
                "plan",
                plan_id,
                payload={"intent": req.intent, "status": plan_status, "mode": req.mode},
            )
            if verification is not None:
                await self.audit.log_event(
                    "plan.intent_verified",
                    "plan",
                    plan_id,
                    payload={**verification, "readback": readback, "intent": req.intent},
                )

        await self.db.commit()

        return Plan(
            readback=readback,
            verification=verification,
            plan_id=plan_id,
            status=plan_status,
            intent=req.intent,
            summary=intent_analysis.summary or None,
            steps=steps,
            artifacts=artifacts,
            validations=validations,
            policy_decision=aggregate_policy,
            created_at=now,
            updated_at=now,
        )

    @staticmethod
    def _can_regenerate(req: CreatePlanRequest, artifacts: list[Artifact]) -> bool:
        """Only model-built workflows: a recipe is deterministic, regenerating it changes nothing."""
        from ritesmith.workflows.templates import requested_template

        workflows = [a for a in artifacts if a.artifact_type.value == "trama_workflow"]
        if len(workflows) != 1 or len(artifacts) != 1:
            return False
        try:
            return requested_template(req.context) is None
        except ValueError:
            return False

    async def _regenerate_with_feedback(self, req: CreatePlanRequest, plan_id: str, verification):
        feedback = {
            "reason": verification.get("reason"),
            "requested": verification.get("requested"),
            "built": verification.get("built"),
        }
        retry_req = req.model_copy(
            update={
                "context": {**(req.context or {}), "verifier_feedback": feedback},
                "reuse_policy": ReusePolicy.force_new,
            }
        )
        try:
            return await self._handle_workflow_artifact(
                req=retry_req, plan_id=plan_id, step_id="step_1"
            )
        except Exception as exc:  # keep the first result; the mismatch then blocks it
            logging.getLogger(__name__).warning("regeneration after mismatch failed: %s", exc)
            return None

    @staticmethod
    def _unverified_recipe(req: CreatePlanRequest) -> bool:
        """A recipe whose caller fixed every parameter: nothing for the verifier to check."""
        from ritesmith.workflows.templates import TEMPLATES, requested_template

        try:
            found = requested_template(req.context)
        except ValueError:
            return False
        return found is not None and not TEMPLATES[found[0]].verify

    async def _verify_intent(self, req: CreatePlanRequest, readback: str | None) -> dict | None:
        mode = self.settings.intent_verification
        client = getattr(self.llm, "client", None)
        if mode == "off" or not readback or client is None:
            return None
        if self._unverified_recipe(req):
            return None
        from zoneinfo import ZoneInfo

        from ritesmith.core.intent_verification import verify_intent

        user_request = (req.context or {}).get("user_request") or req.intent
        now_local = datetime.now(ZoneInfo(self.settings.local_timezone)).strftime(
            "%A %Y-%m-%d %H:%M"
        )
        result = await verify_intent(
            client,
            self.settings,
            user_request=user_request,
            intent=req.intent,
            readback=readback,
            now_local=now_local,
        )
        result["mode"] = mode
        result["user_request_given"] = "user_request" in (req.context or {})
        logging.getLogger(__name__).info(
            "intent verification mode=%s verdict=%s reason=%s",
            mode,
            result["verdict"],
            result.get("reason"),
        )
        return result

    async def _handle_lua_artifact(
        self,
        req: CreatePlanRequest,
        constraints: PlanConstraints,
        plan_id: str,
        step_id: str,
        artifact_type: str,
        intent_analysis,
        initial=None,
        recall=None,
        pre_reused=None,
        initial_tests=None,
    ) -> tuple[PlanStep, Artifact | None, ValidationResult | None]:
        explicit_profile = (constraints.model_extra or {}).get("runtime_profile")
        if explicit_profile:
            runtime_profile = explicit_profile
        elif self.settings.casp_providers:
            # CASP configured: always trusted_internal so casp.* host functions are available.
            # The LLM uses them only when the intent involves device control.
            runtime_profile = "trusted_internal"
        elif intent_analysis.requires_network:
            runtime_profile = "readonly_network"
        else:
            runtime_profile = "transform_only"

        # Generate
        gen_req = GenerateScriptRequest(
            intent=req.intent,
            constraints=ScriptConstraints(
                **{
                    **constraints.model_dump(),
                    "runtime_profile": runtime_profile,
                    "reuse_policy": req.reuse_policy.value,
                }
            ),
            context=req.context,
            save=False,
        )
        gen_response = await self._generation_service.generate_script(
            gen_req,
            plan_id=plan_id,
            initial=initial,
            recall=recall,
            pre_reused=pre_reused,
            initial_tests=initial_tests,
            reuse_checked=initial is not None,
        )
        artifact = gen_response.artifact
        validation = gen_response.validation

        step_status = "completed" if (validation is None or validation.valid) else "failed"
        step = PlanStep(
            step_id=step_id,
            title=f"Generate {artifact_type}: {artifact.name}",
            description=artifact.description,
            status=step_status,
            artifact_id=artifact.artifact_id if step_status == "completed" else None,
            details={"reused": gen_response.reused, "generated": True},
        )
        return step, artifact if step_status == "completed" else None, validation

    async def _handle_workflow_artifact(
        self,
        req: CreatePlanRequest,
        plan_id: str,
        step_id: str,
        initial=None,
        recall=None,
        pre_reused=None,
        available_scripts=None,
    ) -> tuple[PlanStep, Artifact | None, ValidationResult | None]:
        scripts = available_scripts or []
        workflow_context = {**(req.context or {})}
        if scripts:
            workflow_context["available_lua_artifacts"] = [
                {
                    "artifact_id": a.artifact_id,
                    "name": a.name,
                    "input_schema": a._input_schema,
                    "output_schema": a._output_schema,
                }
                for a in scripts
            ]
            if initial is not None:
                candidate, stats = initial
                candidate = candidate.model_copy(deep=True)
                by_name = {a.name: a.artifact_id for a in scripts}

                def bind_semantic(value):
                    if isinstance(value, list):
                        for item in value:
                            bind_semantic(item)
                    elif isinstance(value, dict):
                        name = value.get("capability_name")
                        if name in by_name:
                            value["artifact_id"] = by_name[name]
                            value.pop("capability_name")
                        for item in value.values():
                            bind_semantic(item)

                bind_semantic(candidate.definition)
                for node in candidate.definition.get("nodes", []):
                    body = node.get("action", {}).get("request", {}).get("body", {})
                    if isinstance(body, dict) and body.get("capability_name") in by_name:
                        body["artifact_id"] = by_name[body.pop("capability_name")]
                initial = (candidate, stats)
        wf_req = GenerateWorkflowRequest(
            intent=req.intent,
            constraints={
                **(req.constraints.model_dump() if req.constraints else {}),
                "reuse_policy": req.reuse_policy.value,
            },
            context=workflow_context or None,
            save=False,
        )
        gen_resp = await self._workflow_service.generate_workflow(
            wf_req,
            plan_id=plan_id,
            initial=initial,
            recall=recall,
            pre_reused=pre_reused,
            reuse_checked=initial is not None,
            validated_scripts=scripts,
        )
        artifact = gen_resp.artifact
        validation = gen_resp.validation

        step_status = "completed" if (validation is None or validation.valid) else "failed"
        step = PlanStep(
            step_id=step_id,
            title=f"Generate trama_workflow: {artifact.name}",
            description=artifact.description,
            status=step_status,
            artifact_id=artifact.artifact_id if step_status == "completed" else None,
            details={"reused": gen_resp.reused, "generated": True},
        )
        return step, artifact if step_status == "completed" else None, validation

    # ------------------------------------------------------------------
    # Lifecycle transitions
    # ------------------------------------------------------------------

    async def submit(self, plan: Plan) -> None:
        """Wait for Trama admission, never for the scheduled work to finish.

        A plan that needs a human decision is not parked: its root execution is
        delegated behind the approval gate (core/approval_gate.py), which asks in
        NimChat and runs the plan only after RiteSmith confirms the decision.
        """
        row = await self._get_orm(plan.plan_id)
        if row.mode != GenerationMode.execute or row.status != PlanStatus.approved:
            raise InvalidTransitionError("Plan is not ready for execution")
        pinned = _pinned_versions(row)

        # Mixed plans publish scripts as dependencies. Only Trama invokes them.
        workflows = [a for a in plan.artifacts if a.artifact_type == "trama_workflow"]
        roots = workflows or plan.artifacts
        if not roots or any(not a.artifact_id for a in roots):
            await self._finish(row, PlanStatus.failed, "No persisted entry point")
        else:
            service = ExecutionService(db=self.db, settings=self.settings, audit=self.audit)
            service.approval_title = plan.readback or row.intent
            service.force_approval = bool(
                (row.constraints or {}).get("require_approval_for_execution")
            )
            continuation = (row.context or {}).get("continuation")
            payload = {**continuation, "continuation": continuation} if continuation else None
            for artifact in roots:
                result = await service.create_execution(
                    CreateExecutionRequest(
                        artifact_id=artifact.artifact_id,
                        version=pinned.get(artifact.artifact_id, artifact.version),
                        plan_id=plan.plan_id,
                        idempotency_key=f"plan:{plan.plan_id}:{artifact.artifact_id}",
                        input=payload,
                    )
                )
                # No row lock across the network call. Completion or cancellation can win.
                await self.db.refresh(row, with_for_update=True)
                if row.status != PlanStatus.approved:
                    break
                if result.status == ExecutionStatus.waiting and result.delegated_execution_id:
                    row.status = PlanStatus.executing
                    row.updated_at = datetime.now(UTC)
                    await self.db.commit()
                    break
                error = result.error or {}
                if error.get("submission_unknown"):
                    # Leave the plan intact for a late callback. Do not submit twice.
                    await self.db.commit()
                    break
                if result.status != ExecutionStatus.succeeded:
                    reason = error.get("reason") or error.get("message") or result.status
                    await self._finish(row, PlanStatus.failed, str(reason)[:500])
                    break
            else:
                summary = (
                    json.dumps(result.output, ensure_ascii=False)[:500] if result.output else None
                )
                await self._finish(row, PlanStatus.completed, summary)

        # Keep creation-only readback, verification and the exact artifact versions.
        plan.status = PlanStatus(row.status)
        plan.summary = row.summary
        plan.updated_at = row.updated_at
        plan.policy_decision = (
            PolicyDecision(**row.policy_decision) if row.policy_decision else plan.policy_decision
        )
        plan.executions = await self._executions(plan.plan_id)

    async def get_plan(self, plan_id: str) -> Plan:
        result = await self.db.execute(select(PlanORM).where(PlanORM.plan_id == plan_id))
        plan_orm = result.scalar_one_or_none()
        if not plan_orm:
            raise NotFoundError(f"Plan {plan_id} not found")
        return await self._orm_to_schema(plan_orm)

    async def approve_plan(self, plan_id: str, req: ApprovePlanRequest) -> Plan:
        """Accept a proposal (propose/persist modes). Execute-mode plans are never
        approved here: their human decision is the approval gate (core/approval_gate.py)."""
        plan_orm = await self._get_orm(plan_id)
        if plan_orm.mode == GenerationMode.execute:
            raise InvalidTransitionError(
                "Execute-mode plans are approved through the approval gate, not this endpoint"
            )
        self._assert_transition(plan_orm, PlanStatus.approved)
        plan_orm.status = PlanStatus.approved
        plan_orm.approved_at = datetime.now(UTC)
        plan_orm.updated_at = datetime.now(UTC)

        await self.db.flush()
        if self.audit:
            await self.audit.log_event(
                "plan.approved", "plan", plan_id, payload={"comment": req.comment}
            )
        await self.db.commit()
        return await self._orm_to_schema(plan_orm)

    async def confirm_approval(self, plan_id: str) -> Plan:
        """Called by the approval gate once it reads "approved". RiteSmith re-reads the
        decision from the approval service itself and records it; privileged callbacks
        of the plan are refused until then (routes/trama.py)."""
        from ritesmith.core import approval_gate

        plan_orm = await self._get_orm(plan_id, for_update=True)
        if plan_orm.status not in (PlanStatus.approved, PlanStatus.executing):
            raise InvalidTransitionError(f"Plan is {plan_orm.status}; nothing to approve")
        if plan_orm.approved_at is None:
            status = await approval_gate.decision(self.settings, plan_id)
            if status != "approved":
                raise InvalidTransitionError(f"Approval service reports {status}")
            plan_orm.approved_at = datetime.now(UTC)
            plan_orm.updated_at = plan_orm.approved_at
            await self.db.flush()
            if self.audit:
                await self.audit.log_event(
                    "plan.approved", "plan", plan_id, payload={"via": "gate"}
                )
            await self.db.commit()
        return await self._orm_to_schema(plan_orm)

    async def reject_plan(self, plan_id: str, req: RejectPlanRequest) -> Plan:
        plan_orm = await self._get_orm(plan_id)
        self._assert_transition(plan_orm, PlanStatus.rejected)
        plan_orm.status = PlanStatus.rejected
        plan_orm.updated_at = datetime.now(UTC)
        await self.db.flush()
        if self.audit:
            await self.audit.log_event(
                "plan.rejected", "plan", plan_id, payload={"reason": req.reason}
            )
        await self.db.commit()
        return await self._orm_to_schema(plan_orm)

    async def complete_plan(self, plan_id: str, req: CompletePlanRequest) -> Plan:
        plan_orm = await self._get_orm(plan_id)
        target = {
            "completed": PlanStatus.completed,
            "rejected": PlanStatus.rejected,  # the approval gate's "no"
        }.get(req.status, PlanStatus.failed)
        await self._finish(plan_orm, target, req.summary)
        return await self._orm_to_schema(plan_orm)

    async def cancel_plan(self, plan_id: str, reason: str | None = None) -> Plan:
        """Stop a plan. Running workflows notice on their next /trama/execute call
        (it refuses calls carrying a cancelled plan's X-RS-Plan header) and fail."""
        plan_orm = await self._get_orm(plan_id)
        await self._finish(plan_orm, PlanStatus.cancelled, reason)
        return await self._orm_to_schema(plan_orm)

    async def list_plans(self, status: list[str] | None = None, limit: int = 50) -> list[Plan]:
        stmt = select(PlanORM).order_by(PlanORM.created_at.desc()).limit(min(limit, 200))
        if status:
            stmt = stmt.where(PlanORM.status.in_(status))
        rows = (await self.db.execute(stmt)).scalars().all()
        return [await self._orm_to_schema(p) for p in rows]

    async def _finish(self, plan_orm: PlanORM, target: PlanStatus, summary: str | None) -> None:
        """Move to a terminal status, commit, then fire the plan's callback."""
        import asyncio

        self._assert_transition(plan_orm, target)
        plan_orm.status = target
        plan_orm.updated_at = datetime.now(UTC)
        if summary:
            plan_orm.summary = summary
        await self.db.flush()
        if self.audit:
            await self.audit.log_event(f"plan.{target.value}", "plan", plan_orm.plan_id)
        await self.db.commit()

        if plan_orm.callback_url:
            extra = await self._callback_extra(plan_orm.plan_id)
            asyncio.create_task(
                _fire_callback(
                    plan_orm.callback_url,
                    plan_orm.plan_id,
                    target.value,
                    plan_orm.summary,
                    _parse_allowed_hosts(self.settings.callback_allowed_hosts),
                    extra,
                )
            )

    async def _executions(self, plan_id: str) -> list[dict]:
        rows = (
            (
                await self.db.execute(
                    select(ExecutionORM)
                    .where(ExecutionORM.plan_id == plan_id)
                    .order_by(ExecutionORM.created_at)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "execution_id": e.execution_id,
                "artifact_id": e.artifact_id,
                "status": e.status,
                "delegated_execution_id": e.delegated_execution_id,
                "error": e.error_json,
            }
            for e in rows
        ]

    async def _callback_extra(self, plan_id: str) -> dict:
        execs = await self._executions(plan_id)
        if not execs:
            return {}
        last = execs[-1]
        extra = {
            "execution_id": last["execution_id"],
            "artifact_id": last["artifact_id"],
            "delegated_execution_id": last["delegated_execution_id"],
            "error": last["error"],
        }
        if outcome := await self._outcome(last):
            extra["outcome"] = outcome
        return extra

    async def _outcome(self, execution: dict) -> str | None:
        """What the finished workflow actually did (Trama's step log), for the callback."""
        engine = self.settings.workflow_engine_url
        if not engine or not execution.get("delegated_execution_id"):
            return None
        try:
            from ritesmith.workflows.adapters.http_workflow_engine import (
                HttpWorkflowEngineAdapter,
            )
            from ritesmith.workflows.readback import execution_outcome

            row = (
                await self.db.execute(
                    select(ArtifactVersionORM.content)
                    .join(ArtifactORM, ArtifactORM.artifact_id == ArtifactVersionORM.artifact_id)
                    .where(
                        ArtifactORM.artifact_id == execution["artifact_id"],
                        ArtifactVersionORM.version == ArtifactORM.current_version,
                    )
                )
            ).first()
            if row is None:
                return None
            steps = await HttpWorkflowEngineAdapter(engine).get_steps(
                execution["delegated_execution_id"]
            )
            return execution_outcome(
                json.loads(row[0]), steps, timezone=self.settings.local_timezone
            )
        except Exception:  # an outcome is a nicety; never block the callback
            logging.getLogger(__name__).warning("execution outcome failed", exc_info=True)
            return None

    async def replan(self, failed_plan_id: str, failure_reason: str) -> Plan | None:
        """Create a successor plan when execution fails.

        Returns None if the re-plan budget is exhausted — caller should surface
        the failure to the user instead of retrying.
        """
        failed_orm = await self._get_orm(failed_plan_id)
        context = failed_orm.context or {}
        replan_count = context.get("replan_count", 0)

        if replan_count >= self.settings.casp_max_replan_attempts:
            return None

        self._assert_transition(failed_orm, PlanStatus.superseded)
        failed_orm.status = PlanStatus.superseded
        failed_orm.updated_at = datetime.now(UTC)
        await self.db.flush()

        if self.audit:
            await self.audit.log_event(
                "plan.superseded",
                "plan",
                failed_plan_id,
                payload={"reason": failure_reason, "replan_count": replan_count},
            )

        new_context = {
            **context,
            "replan_of": failed_plan_id,
            "replan_count": replan_count + 1,
            "previous_failure": failure_reason,
        }
        new_plan = await self.build_plan(
            CreatePlanRequest(
                intent=failed_orm.intent,
                context=new_context,
                reuse_policy=ReusePolicy.force_new,
            )
        )
        await self.db.commit()
        return new_plan

    async def persist_artifacts(self, plan_id: str) -> Plan:
        plan_orm = await self._get_orm(plan_id)
        plan_orm.status = PlanStatus.persisted
        plan_orm.updated_at = datetime.now(UTC)
        await self.db.flush()
        await self.db.commit()
        return await self._orm_to_schema(plan_orm)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _get_orm(self, plan_id: str, for_update: bool = False) -> PlanORM:
        stmt = select(PlanORM).where(PlanORM.plan_id == plan_id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.db.execute(stmt)
        plan_orm = result.scalar_one_or_none()
        if not plan_orm:
            raise NotFoundError(f"Plan {plan_id} not found")
        return plan_orm

    def _assert_transition(self, plan_orm: PlanORM, target: PlanStatus) -> None:
        current = PlanStatus(plan_orm.status)
        allowed = _ALLOWED_TRANSITIONS.get(current, set())
        if target not in allowed:
            raise InvalidTransitionError(f"Cannot transition plan from '{current}' to '{target}'")

    async def _orm_to_schema(self, plan_orm: PlanORM) -> Plan:
        steps = [PlanStep(**s) for s in (plan_orm.steps or [])]

        # Load persisted artifacts — single batch query instead of N+1
        artifacts: list[Artifact] = []
        artifact_ids = plan_orm.artifact_ids or []
        if artifact_ids:
            stmt = (
                select(ArtifactORM, ArtifactVersionORM)
                .outerjoin(
                    ArtifactVersionORM,
                    (ArtifactVersionORM.artifact_id == ArtifactORM.artifact_id)
                    & (ArtifactVersionORM.version == ArtifactORM.current_version),
                )
                .where(ArtifactORM.artifact_id.in_(artifact_ids))
            )
            rows = await self.db.execute(stmt)
            artifacts = [_build_artifact(art, ver) for art, ver in rows if ver]

        policy = PolicyDecision(**plan_orm.policy_decision) if plan_orm.policy_decision else None

        return Plan(
            readback=plan_readback(artifacts, plan_orm.created_at, self.settings),
            plan_id=plan_orm.plan_id,
            status=PlanStatus(plan_orm.status),
            intent=plan_orm.intent,
            summary=plan_orm.summary,
            steps=steps,
            artifacts=artifacts,
            validations=[],
            policy_decision=policy,
            created_at=plan_orm.created_at,
            updated_at=plan_orm.updated_at,
            approved_at=plan_orm.approved_at,
            metadata=plan_orm.constraints,
            executions=await self._executions(plan_orm.plan_id),
        )
