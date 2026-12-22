"""ExecutionService — routes artifact execution to the correct runtime or delegate.

Fluxo:
1. Idempotency check — se já existe uma execução com essa key, retorna ela
2. Cria Execution record com status=queued
3. Avalia política com PolicyEngine
   - deny → status=rejected, para aqui
   - require_approval sem approval_token válido (emitido pelo servidor para
     este artifact_id:version, ver core/approval.py) → status=waiting, para aqui
4. Roteia por artifact_type:
   - luau_script → LuauScriptRuntime.execute() (LunarDyson)
   - trama_workflow → DelegationService.delegate()
   Um crash de contrato deprecia o script e o regenera a partir do objetivo
   original. Artefatos legados lua_script (runtime removido) seguem o mesmo
   caminho: falham, são depreciados e regenerados em Luau.
5. Atualiza Execution com resultado e audit log
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ritesmith.config import Settings
from ritesmith.core.approval import verify_approval_token
from ritesmith.core.audit import AuditLogger
from ritesmith.core.exceptions import ConflictError, NotFoundError
from ritesmith.core.idempotency import IdempotencyService
from ritesmith.core.ids import generate_id
from ritesmith.core.policy import PolicyEngine
from ritesmith.observability.metrics import (
    contract_repairs_total,
    contract_violations_total,
    execution_duration,
    execution_status_total,
)
from ritesmith.registry.models import Execution as ExecutionORM
from ritesmith.registry.models import GenerationJob
from ritesmith.registry.models import Plan as PlanORM
from ritesmith.registry.service import RegistryService
from ritesmith.runtime.luau import (
    LuauScriptRuntime,
    describe_tools_for_prompt,
    script_type_declarations,
)
from ritesmith.schemas.artifact import ArtifactType
from ritesmith.schemas.execution import CreateExecutionRequest, Execution, ExecutionStatus
from ritesmith.schemas.generation import GenerateScriptRequest, ScriptConstraints
from ritesmith.schemas.policy import PolicyDecisionValue, PolicyEvaluationRequest

log = logging.getLogger(__name__)

_CRASH_PREFIXES = ("Runtime error:", "Syntax/load error:")
_CONTRACT_VIOLATION_PREFIX = "Output schema validation failed:"

# Artifact IDs with a contract-repair background task currently running.
# Prevents a hot artifact from spawning one LLM repair loop per execution
# while a fix is already in flight. Process-local, same premise as the
# Luau executor in runtime/luau.py and the CASP discovery cache.
_repair_in_flight: set[str] = set()


def _is_contract_crash(error_json: dict | None) -> bool:
    if not error_json:
        return False
    msg = error_json.get("message", "")
    return any(msg.startswith(p) for p in _CRASH_PREFIXES)


def _is_contract_violation(error_json: dict | None) -> bool:
    if not error_json:
        return False
    return error_json.get("message", "").startswith(_CONTRACT_VIOLATION_PREFIX)


class ExecutionService:
    def __init__(
        self,
        db: AsyncSession,
        settings: Settings,
        audit: AuditLogger | None = None,
    ):
        self.db = db
        self.settings = settings
        self.audit = audit
        self.policy = PolicyEngine(settings)
        self.registry = RegistryService(db)
        self.luau_runtime = LuauScriptRuntime(settings)
        # Set by PlanBuilder.submit: the approval card's text, and whether the plan
        # asked for a human decision regardless of policy.
        self.approval_title: str | None = None
        self.force_approval = False

    async def create_execution(self, req: CreateExecutionRequest) -> Execution:
        # Existing executions predate the reservation table. Check them first.
        key = req.idempotency_key
        if key:
            existing = await self._find_by_idempotency_key(key)
            if existing:
                return self._replay(existing, req)

        # 2. Verify artifact exists
        pair = await self.registry.get_artifact_with_version(req.artifact_id, req.version)
        if not pair:
            raise NotFoundError(f"Artifact '{req.artifact_id}' not found")
        artifact_orm, version_orm = pair
        if artifact_orm.artifact_type == ArtifactType.lua_script:
            # A ported legacy script runs as its Luau replacement, so workflows and
            # clients that still hold the old id keep working.
            ported = (version_orm.metadata_ or {}).get("ported_to")
            if ported and (replacement := await self.registry.get_artifact_with_version(ported)):
                artifact_orm, version_orm = replacement
                req = req.model_copy(update={"artifact_id": ported, "version": None})

        # 3. Create execution record
        now = datetime.now(UTC)
        execution_id = generate_id("exec")
        exec_orm = ExecutionORM(
            execution_id=execution_id,
            artifact_id=req.artifact_id,
            artifact_version=version_orm.version,
            plan_id=req.plan_id,
            status=ExecutionStatus.queued,
            runtime=req.runtime or artifact_orm.artifact_type,
            input_json=req.input,
            dry_run=req.dry_run,
            idempotency_key=req.idempotency_key,
            approval_token=req.approval_token,
            created_at=now,
        )
        if key:
            reservations = IdempotencyService(self.db)
            duplicate, previous_id = await reservations.check_or_create(key, "executions")
            if duplicate:
                existing = await self._find_by_idempotency_key(key)
                if not existing or existing.execution_id != previous_id:
                    raise ConflictError("Inconsistent execution reservation")
                return self._replay(existing, req)
        self.db.add(exec_orm)
        await self.db.flush()
        if key:
            # Complete the key → execution mapping in the same transaction.
            await reservations.mark_complete(key, "executions", execution_id)

        # 4. Policy evaluation
        _exec_start = time.perf_counter()
        _runtime = "trama" if artifact_orm.artifact_type == "trama_workflow" else "luau"
        version_meta = version_orm.metadata_ if isinstance(version_orm.metadata_, dict) else {}
        from ritesmith.runtime.external_mcp_policy import artifact_grants, risk_floor

        grants = artifact_grants(
            artifact_orm.artifact_type,
            version_orm.content,
            version_meta.get("runtime_profile", "transform_only"),
        )
        policy_req = PolicyEvaluationRequest(
            operation="execute",
            artifact_type=artifact_orm.artifact_type,
            risk_level=risk_floor(grants, version_orm.risk_level or "low"),
            runtime_profile=version_meta.get("runtime_profile"),
            manual=version_meta.get("source") == "manual",
            certification=version_meta.get("certification"),
        )
        decision = self.policy.evaluate(policy_req)

        if decision.decision == PolicyDecisionValue.deny:
            exec_orm.status = ExecutionStatus.rejected
            exec_orm.error_json = {"reason": decision.reason}
            exec_orm.finished_at = datetime.now(UTC)
            await self.db.flush()
            log.warning(
                "execution rejected by policy",
                extra={
                    "execution_id": execution_id,
                    "artifact_id": req.artifact_id,
                    "reason": decision.reason,
                },
            )
            if self.audit:
                await self.audit.log_event(
                    "execution.rejected",
                    "execution",
                    execution_id,
                    payload={"reason": decision.reason},
                )
            execution_status_total.labels(status=exec_orm.status).inc()
            execution_duration.labels(runtime=_runtime).observe(time.perf_counter() - _exec_start)
            await self.db.commit()
            return self._orm_to_schema(exec_orm)

        approved = verify_approval_token(
            self.settings, req.artifact_id, version_orm.version, req.approval_token
        )
        needs_human = (
            decision.decision == PolicyDecisionValue.require_approval and not approved
        ) or (self.force_approval and not approved)
        # Inside a plan, approval is the standard gate in front of the workflow.
        gate = needs_human and bool(req.plan_id) and bool(self.settings.approval_url)
        if needs_human and not gate:
            exec_orm.status = ExecutionStatus.waiting
            exec_orm.error_json = {"reason": decision.reason, "requires_approval": True}
            await self.db.flush()
            execution_status_total.labels(status=exec_orm.status).inc()
            execution_duration.labels(runtime=_runtime).observe(time.perf_counter() - _exec_start)
            await self.db.commit()
            return self._orm_to_schema(exec_orm)

        # 5. Route and execute
        exec_orm.status = ExecutionStatus.running
        exec_orm.started_at = datetime.now(UTC)
        await self.db.flush()
        log.info(
            "execution started runtime=%s dry_run=%s",
            _runtime,
            req.dry_run,
            extra={
                "execution_id": execution_id,
                "artifact_id": req.artifact_id,
                "runtime": _runtime,
            },
        )

        if self.audit:
            await self.audit.log_event(
                "execution.started",
                "execution",
                execution_id,
                payload={"artifact_id": req.artifact_id, "dry_run": req.dry_run},
            )

        # Publish the reservation before any external effect. If the worker dies,
        # a replay returns the same in-flight record instead of running it again.
        if key:
            await self.db.commit()

        try:
            if gate and not exec_orm.dry_run:
                await self._run_gated(exec_orm, artifact_orm, version_orm, req.input, grants)
            elif artifact_orm.artifact_type == "trama_workflow":
                if exec_orm.dry_run:
                    exec_orm.status = ExecutionStatus.succeeded
                    exec_orm.output_json = {
                        "dry_run": True,
                        "message": "Dry run — workflow not delegated",
                    }
                    exec_orm.finished_at = datetime.now(UTC)
                else:
                    await self._run_workflow(exec_orm, version_orm.content, req.input)
            elif artifact_orm.artifact_type == ArtifactType.lua_script:
                # The Lua runtime was removed. The crash path deprecates the legacy
                # artifact and regenerates it in Luau from its original goal.
                exec_orm.status = ExecutionStatus.failed
                exec_orm.error_json = {
                    "message": "Runtime error: lua_script is no longer supported; "
                    "the artifact is being regenerated as luau_script"
                }
                exec_orm.finished_at = datetime.now(UTC)
                if not exec_orm.dry_run:
                    await self._deprecate_and_regen(exec_orm.artifact_id, version_orm)
            else:
                profile = (version_orm.metadata_ or {}).get("runtime_profile", "transform_only")
                # Scripts never receive privileged external grants (see external_mcp_policy).
                await self._run_script(
                    exec_orm,
                    version_orm,
                    req.input,
                    profile=profile,
                    artifact_type=artifact_orm.artifact_type,
                )
        except Exception as e:
            exec_orm.status = ExecutionStatus.failed
            exec_orm.error_json = {"message": str(e)}
            exec_orm.finished_at = datetime.now(UTC)
            log.error(
                "execution failed with exception",
                extra={"execution_id": execution_id, "artifact_id": req.artifact_id},
                exc_info=True,
            )
            if self.audit:
                await self.audit.log_event(
                    "execution.failed", "execution", execution_id, payload={"error": str(e)}
                )

        execution_status_total.labels(status=exec_orm.status).inc()
        elapsed = time.perf_counter() - _exec_start
        execution_duration.labels(runtime=_runtime).observe(elapsed)
        log.info(
            "execution finished status=%s duration=%.3fs",
            exec_orm.status,
            elapsed,
            extra={
                "execution_id": execution_id,
                "status": exec_orm.status,
                "duration_s": round(elapsed, 3),
            },
        )
        await self.db.flush()
        await self.db.commit()
        return self._orm_to_schema(exec_orm)

    async def get_execution(self, execution_id: str) -> Execution:
        result = await self.db.execute(
            select(ExecutionORM).where(ExecutionORM.execution_id == execution_id)
        )
        orm = result.scalar_one_or_none()
        if not orm:
            raise NotFoundError(f"Execution '{execution_id}' not found")
        return self._orm_to_schema(orm)

    # ------------------------------------------------------------------
    # Private
    # ------------------------------------------------------------------

    async def _run_script(
        self,
        exec_orm: ExecutionORM,
        version_orm,
        input_data: dict | None,
        profile: str = "transform_only",
        artifact_type: str = "luau_script",
    ) -> None:
        if exec_orm.dry_run:
            exec_orm.status = ExecutionStatus.succeeded
            exec_orm.output_json = {"dry_run": True, "message": "Dry run — script not executed"}
            exec_orm.finished_at = datetime.now(UTC)
            return

        from ritesmith.runtime.external_mcp_policy import grant_execution

        # Scripts run with no external grants, even inside a granted caller's context.
        with grant_execution(set()):
            result = await self.luau_runtime.execute(
                content=version_orm.content,
                input_data=input_data or {},
                context={},
                output_schema=version_orm.output_schema,
                profile=profile,
            )

        if result.timed_out:
            exec_orm.status = ExecutionStatus.failed
            exec_orm.error_json = {"message": "Script execution timed out"}
        elif result.error:
            exec_orm.status = ExecutionStatus.failed
            exec_orm.error_json = {"message": result.error}
            if _is_contract_crash(exec_orm.error_json):
                await self._deprecate_and_regen(exec_orm.artifact_id, version_orm)
            elif _is_contract_violation(exec_orm.error_json):
                contract_violations_total.inc()
                if self.audit:
                    await self.audit.log_event(
                        "execution.contract_violation",
                        "execution",
                        exec_orm.execution_id,
                        payload={"artifact_id": exec_orm.artifact_id, "error": result.error},
                    )
                self._handle_contract_violation(
                    exec_orm.artifact_id,
                    version_orm,
                    input_data or {},
                    result.output,
                    result.error,
                    artifact_type=artifact_type,
                )
        else:
            exec_orm.status = ExecutionStatus.succeeded
            exec_orm.output_json = result.output

        exec_orm.finished_at = datetime.now(UTC)

        if self.audit:
            await self.audit.log_event(
                "execution.completed",
                "execution",
                exec_orm.execution_id,
                payload={"status": exec_orm.status, "duration_ms": result.duration_ms},
            )

    async def _deprecate_and_regen(self, artifact_id: str, version_orm) -> None:
        try:
            await self.registry.update_artifact_status(artifact_id, "deprecated")
            log.warning("artifact deprecated after runtime crash: %s", artifact_id)
        except Exception:
            log.warning("could not deprecate crashed artifact %s", artifact_id, exc_info=True)
        t = asyncio.create_task(self._background_regen(artifact_id, version_orm))
        t.add_done_callback(
            lambda task: (
                log.error(
                    "background_regen failed artifact=%s: %s",
                    artifact_id,
                    task.exception(),
                    exc_info=task.exception(),
                )
                if not task.cancelled() and task.exception()
                else None
            )
        )

    async def _background_regen(self, artifact_id: str, version_orm) -> None:
        from ritesmith.core.generation import GenerationService
        from ritesmith.llm.openai_provider import OpenAIProvider
        from ritesmith.storage.postgres import AsyncSessionLocal

        job_row = await self.db.execute(
            select(GenerationJob).where(GenerationJob.final_artifact_id == artifact_id)
        )
        job = job_row.scalar_one_or_none()
        if not job:
            log.warning(
                "no GenerationJob found for crashed artifact %s, skipping regen", artifact_id
            )
            return

        profile = (version_orm.metadata_ or {}).get("runtime_profile", "transform_only")
        req = GenerateScriptRequest(
            intent=job.goal,
            save=True,
            constraints=ScriptConstraints(
                runtime_profile=profile,
                reuse_policy="force_new",
            ),
        )

        try:
            async with AsyncSessionLocal() as fresh_db:
                llm = OpenAIProvider(self.settings)
                await GenerationService(fresh_db, llm, self.settings).generate_script(req)
            log.info("background regen succeeded for crashed artifact %s", artifact_id)
        except Exception:
            log.error("background regen failed for crashed artifact %s", artifact_id, exc_info=True)

    def _handle_contract_violation(
        self,
        artifact_id: str,
        version_orm,
        input_data: dict,
        bad_output: dict | None,
        schema_error: str,
        artifact_type: str = "luau_script",
    ) -> None:
        """Fire-and-forget trigger for the contract-repair background loop.

        Unlike _deprecate_and_regen, the artifact is NOT deprecated here — an
        output_schema violation doesn't crash the interpreter and doesn't block
        direct execution by artifact_id, so we keep serving the current version
        until (if) a validated fix lands.
        """
        if artifact_id in _repair_in_flight:
            log.debug("contract repair already in flight for artifact %s, skipping", artifact_id)
            return
        _repair_in_flight.add(artifact_id)
        t = asyncio.create_task(
            self._background_repair_version(
                artifact_id, version_orm, input_data, bad_output, schema_error, artifact_type
            )
        )

        def _on_done(task: asyncio.Task) -> None:
            _repair_in_flight.discard(artifact_id)
            if not task.cancelled() and task.exception():
                log.error(
                    "background_repair_version failed artifact=%s: %s",
                    artifact_id,
                    task.exception(),
                    exc_info=task.exception(),
                )

        t.add_done_callback(_on_done)

    async def _background_repair_version(
        self,
        artifact_id: str,
        version_orm,
        input_data: dict,
        bad_output: dict | None,
        schema_error: str,
        artifact_type: str = "luau_script",
    ) -> None:
        from ritesmith.core.repair import run_repair_loop
        from ritesmith.core.validation import ValidationPipeline
        from ritesmith.llm.openai_provider import OpenAIProvider
        from ritesmith.storage.postgres import AsyncSessionLocal

        job_row = await self.db.execute(
            select(GenerationJob).where(GenerationJob.final_artifact_id == artifact_id)
        )
        job = job_row.scalar_one_or_none()
        if not job:
            log.warning(
                "no GenerationJob found for artifact %s, skipping contract repair", artifact_id
            )
            return

        profile = (version_orm.metadata_ or {}).get("runtime_profile", "transform_only")
        validator = ValidationPipeline(self.settings)
        llm = OpenAIProvider(self.settings)
        violation_message = (
            f"For input {input_data}, run() returned {bad_output}, which violates the declared "
            f"output_schema: {schema_error}. Fix the script so it satisfies output_schema for "
            f"this and all other valid inputs."
        )

        last_content = version_orm.content
        fixed_content: str | None = None

        async def attempt_fn(attempt: int) -> bool:
            nonlocal last_content, fixed_content
            repair_resp, _stats = await llm.repair_luau(
                original_goal=job.goal,
                current_script=last_content,
                validation_errors=[violation_message],
                attempt_number=attempt,
                tool_descriptions=describe_tools_for_prompt(profile),
                type_declarations=script_type_declarations(
                    version_orm.input_schema, version_orm.output_schema
                ),
            )
            candidate = repair_resp.repaired_content
            last_content = candidate

            static_result = await validator.run(
                content=candidate,
                artifact_type=artifact_type,
                profile=profile,
                input_schema=version_orm.input_schema,
                output_schema=version_orm.output_schema,
                strict_types=attempt < self.settings.generation_max_attempts,
            )
            if not static_result.valid:
                return False

            # Regression check: the repaired script must satisfy output_schema for the
            # exact input that triggered this repair — ValidationPipeline never checks
            # output_schema conformance on its own (only exact-match test_cases do).
            regression = await self.luau_runtime.execute(
                content=candidate,
                input_data=input_data,
                context={},
                output_schema=version_orm.output_schema,
                profile=profile,
            )
            if regression.error:
                return False

            fixed_content = candidate
            return True

        await run_repair_loop(
            artifact_type=artifact_type,
            max_attempts=self.settings.generation_max_attempts,
            attempt_fn=attempt_fn,
        )

        try:
            async with AsyncSessionLocal() as fresh_db:
                fresh_audit = AuditLogger(fresh_db) if self.audit else None
                if fixed_content:
                    await RegistryService(fresh_db).create_new_version(
                        artifact_id,
                        fixed_content,
                        input_schema=version_orm.input_schema,
                        output_schema=version_orm.output_schema,
                        risk_level=version_orm.risk_level,
                        metadata=version_orm.metadata_,
                    )
                    contract_repairs_total.labels(outcome="success").inc()
                    log.info("contract repair succeeded for artifact %s", artifact_id)
                    if fresh_audit:
                        await fresh_audit.log_event(
                            "artifact.contract_repaired",
                            "artifact",
                            artifact_id,
                            payload={"schema_error": schema_error},
                        )
                else:
                    contract_repairs_total.labels(outcome="exhausted").inc()
                    log.warning("contract repair exhausted for artifact %s", artifact_id)
                    if fresh_audit:
                        await fresh_audit.log_event(
                            "artifact.contract_repair_exhausted",
                            "artifact",
                            artifact_id,
                            payload={"schema_error": schema_error},
                        )
                await fresh_db.commit()
        except Exception:
            log.error(
                "contract repair post-processing failed for artifact %s", artifact_id, exc_info=True
            )

    async def _run_gated(self, exec_orm, artifact_orm, version_orm, input_data, grants) -> None:
        """Delegate the plan's workflow (or a script as a one-step workflow) behind the
        approval gate. Nothing runs until RiteSmith confirms the human decision."""
        import json

        from ritesmith.core.approval_gate import script_workflow

        if artifact_orm.artifact_type == "trama_workflow":
            content = version_orm.content
        else:
            content = json.dumps(
                script_workflow(artifact_id=artifact_orm.artifact_id, input_data=input_data)
            )
            input_data = None
        plan = await self.db.get(PlanORM, exec_orm.plan_id)
        if plan is not None and (plan.policy_decision or {}).get("decision") != "require_approval":
            # Execution asked for a decision the build did not foresee: record it, so
            # privileged callbacks also wait for the gate's confirmation.
            plan.policy_decision = {"decision": "require_approval", "reason": "Execution policy"}
            await self.db.flush()
        gate = {
            "settings": self.settings,
            "plan_id": exec_orm.plan_id,
            "title": self.approval_title or (plan.intent if plan else artifact_orm.name),
            "capabilities": sorted(grants),
            "route": ((plan.context or {}).get("approval") if plan else None),
        }
        await self._run_workflow(exec_orm, content, input_data, gate=gate)

    async def _run_workflow(
        self,
        exec_orm: ExecutionORM,
        content: str,
        input_data: dict | None,
        gate: dict | None = None,
    ) -> None:
        import json

        if self.settings.trama_token:
            content = content.replace("__TRAMA_TOKEN__", self.settings.trama_token)
        content = content.replace(
            "__RS_BASE_URL__", self.settings.public_url or "http://ritesmith:8081"
        )
        content = content.replace("__RS_PLAN_ID__", exec_orm.plan_id or "")
        try:
            definition = json.loads(content)
        except Exception:
            definition = content
        if isinstance(definition, dict):
            if exec_orm.plan_id:
                definition = _bind_to_plan(
                    definition,
                    exec_orm.plan_id,
                    self.settings.public_url,
                    self.settings.trama_token,
                )
            from ritesmith.runtime.external_mcp_policy import bind_workflow_grants, workflow_grants

            if workflow_grants(definition):
                # The first Trama callback may arrive before delegate() returns.
                # Publish the policy-authorized running execution before issuing its grants.
                await self.db.commit()
            definition = bind_workflow_grants(
                definition, self.settings, exec_orm.execution_id, exec_orm.plan_id
            )
            if gate:
                from ritesmith.core.approval_gate import gated

                definition = gated(definition, **gate)

        if self.settings.workflow_delegation_enabled and self.settings.workflow_engine_url:
            from ritesmith.core.delegation import DelegationService, SubmissionUnknown
            from ritesmith.workflows.adapters.http_workflow_engine import HttpWorkflowEngineAdapter

            adapter = HttpWorkflowEngineAdapter(self.settings.workflow_engine_url)
            delegation = DelegationService(adapter)
            try:
                delegated_id = await delegation.delegate(definition, input_data)
            except SubmissionUnknown as exc:
                exec_orm.status = ExecutionStatus.waiting
                exec_orm.error_json = {"submission_unknown": True, "message": str(exc)}
                return
            exec_orm.delegated_execution_id = delegated_id
            exec_orm.status = ExecutionStatus.waiting
            exec_orm.finished_at = None
            if self.audit:
                await self.audit.log_event(
                    "execution.delegated",
                    "execution",
                    exec_orm.execution_id,
                    payload={
                        "delegated_id": delegated_id,
                        "engine": self.settings.workflow_engine_url,
                    },
                )
        elif self.settings.workflow_stub:
            # Development only: a synthetic local receipt. The trama_ prefix marks it
            # as never delegated, so clients must not report the workflow as active.
            delegated_id = generate_id("trama")
            exec_orm.delegated_execution_id = delegated_id
            exec_orm.status = ExecutionStatus.waiting
            exec_orm.finished_at = None
            log.warning("workflow stub used: execution=%s was not delegated", exec_orm.execution_id)
            if self.audit:
                await self.audit.log_event(
                    "execution.delegated",
                    "execution",
                    exec_orm.execution_id,
                    payload={"delegated_id": delegated_id, "stub": True},
                )
        else:
            raise RuntimeError(
                "Workflow delegation is disabled or missing an engine URL "
                "(set RITESMITH_WORKFLOW_STUB=true for a local stub)"
            )

    async def _find_by_idempotency_key(self, key: str) -> ExecutionORM | None:
        result = await self.db.execute(
            select(ExecutionORM).where(ExecutionORM.idempotency_key == key).limit(2)
        )
        rows = result.scalars().all()
        if len(rows) > 1:
            raise ConflictError("Ambiguous historical idempotency key")
        return rows[0] if rows else None

    def _replay(self, existing: ExecutionORM, req: CreateExecutionRequest) -> Execution:
        if (
            existing.artifact_id != req.artifact_id
            or (req.version is not None and existing.artifact_version != req.version)
            or (req.runtime is not None and existing.runtime != req.runtime)
            or existing.plan_id != req.plan_id
            or existing.dry_run != req.dry_run
            or existing.approval_token != req.approval_token
            or json.dumps(existing.input_json, sort_keys=True)
            != json.dumps(req.input, sort_keys=True)
        ):
            raise ConflictError("Idempotency key already used for another request")
        return self._orm_to_schema(existing)

    def _orm_to_schema(self, orm: ExecutionORM) -> Execution:
        return Execution(
            execution_id=orm.execution_id,
            artifact_id=orm.artifact_id,
            artifact_version=orm.artifact_version,
            plan_id=orm.plan_id,
            runtime=orm.runtime,
            status=ExecutionStatus(orm.status),
            input=orm.input_json,
            output=orm.output_json,
            error=orm.error_json,
            idempotency_key=orm.idempotency_key,
            delegated_execution_id=orm.delegated_execution_id,
            dry_run=orm.dry_run,
            started_at=orm.started_at,
            finished_at=orm.finished_at,
            created_at=orm.created_at,
        )


def _bind_to_plan(
    definition: dict,
    plan_id: str,
    public_url: str | None,
    trama_token: str | None = None,
) -> dict:
    """Tie a plan's workflow to its plan at run time (covers already-stored artifacts).

    - every /trama/execute call carries ``X-RS-Plan`` so a cancelled plan's
      workflow is refused on its next step;
    - ``onFailureCallback`` completes the plan as failed when Trama gives up —
      otherwise only the success path (rs_complete) ever reaches the plan;
    - completion callbacks carry the Trama token, because /plans requires the
      service credential when RITESMITH_API_TOKEN is set.
    """
    completion = f"/plans/{plan_id}/complete"

    def authorize(request: dict) -> None:
        if trama_token and completion in str(request.get("url", "")):
            request.setdefault("headers", {})["Authorization"] = f"Bearer {trama_token}"

    for node in definition.get("nodes") or []:
        request = ((node.get("action") or {}).get("request")) if isinstance(node, dict) else None
        if not isinstance(request, dict):
            continue
        if "/trama/execute" in str(request.get("url", "")):
            request.setdefault("headers", {})["X-RS-Plan"] = plan_id
        authorize(request)
    if public_url and "onFailureCallback" not in definition and definition.get("nodes"):
        definition["onFailureCallback"] = {
            "url": f"{public_url}/plans/{plan_id}/complete",
            "verb": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": {"status": "failed", "summary": "Workflow falhou no Trama ({{sagaId}})"},
        }
    if isinstance(definition.get("onFailureCallback"), dict):
        authorize(definition["onFailureCallback"])
    return definition
