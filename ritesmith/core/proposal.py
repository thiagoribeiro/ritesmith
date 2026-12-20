"""Prepare one request-local recall and one initial proposal for automatic routing."""

import asyncio
import re

from ritesmith.core.exceptions import GenerationFailedError, LLMError
from ritesmith.core.pending_tests import finish_pending_tests
from ritesmith.core.repair import claim_recovery
from ritesmith.core.reuse import check_reuse
from ritesmith.observability.generation import stage
from ritesmith.registry.search import fts_search
from ritesmith.runtime.host_functions import get_available_provider_capabilities
from ritesmith.runtime.luau import effective_script_language


async def prepare_proposal(
    db,
    llm,
    settings,
    *,
    goal,
    constraints,
    context=None,
    input_schema=None,
    output_schema=None,
    profile="transform_only",
    audit=None,
    allow_dependencies=True,
    plan_id=None,
):
    if not settings.generation_unified_proposal or not llm.supports_proposal:
        return None, None, None
    with stage("recall", "mixed"):
        recall = await fts_search(
            db,
            goal,
            artifact_types=["luau_script", "lua_script", "trama_workflow"],
            limit=max(5, settings.reuse_recall_limit),
        )
    reusable = await check_reuse(
        db,
        goal,
        ["luau_script", "lua_script", "trama_workflow"],
        constraints.get("reuse_policy", "prefer_reuse"),
        audit,
        input_schema=input_schema,
        output_schema=output_schema,
        runtime_profile=profile,
        llm=llm,
        settings=settings,
        results=recall,
    )
    if reusable is not None:
        return None, recall, reusable
    from ritesmith.core.workflow_generation import WorkflowGenerationService

    db_caps = await WorkflowGenerationService(db, llm, settings)._get_capabilities()
    kwargs = {
        "goal": goal,
        "constraints": constraints,
        "context": context,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "language": effective_script_language(settings),
        "profile": profile,
        "allow_dependencies": allow_dependencies,
        "available_capabilities": get_available_provider_capabilities() + db_caps,
        "similar_artifacts": [
            {
                "name": r.artifact.name,
                "content": r.version.content if r.version else "",
                "kind": "script"
                if r.artifact.artifact_type in ("lua_script", "luau_script")
                else "workflow",
            }
            for r in recall[:2]
        ],
    }
    if settings.generation_mode == "agent" and getattr(llm, "supports_agent", False):
        return await _agent_proposal(db, llm, settings, kwargs, audit, recall, plan_id)
    tests_task = None
    if (
        settings.generation_parallel_tests
        and settings.require_tests_min_risk not in ("", "off")
        and not (context or {}).get("test_cases")
        and not (
            settings.generation_avoid_speculative_workflow_tests
            and not (input_schema or output_schema)
            and not re.search(
                r"\b(luau|lua|script|function|função|funcao|código|codigo)\b", goal, re.IGNORECASE
            )
            and re.search(
                r"\b(workflow|trama|monitor|watch|every|reminder|minutes?|hours?|days?)\b"
                r"|lembre|monitore|a cada|in parallel|em paralelo|independently",
                goal,
                re.IGNORECASE,
            )
        )
    ):
        tests_task = asyncio.create_task(
            llm.generate_validation_tests(
                goal,
                input_schema,
                output_schema,
                profile=profile,
                fixtures=(context or {}).get("test_fixtures", []),
            )
        )
    try:
        try:
            with stage("proposal", "mixed"):
                proposal, stats = await llm.propose(**kwargs)
        except LLMError as exc:
            if audit:
                await audit.log_event(
                    "generation.candidate_rejected",
                    "proposal",
                    payload={"candidate": exc.details.get("candidate"), "diagnostic": str(exc)},
                )
            if exc.details.get("retryable") is False:
                raise
            candidate = exc.details.get("candidate")
            fallback = llm if candidate is not None else llm.fallback()
            if candidate is not None:
                kwargs["context"] = {
                    **(context or {}),
                    "generation_repair": {
                        "candidate": candidate,
                        "diagnostic": str(exc),
                        "location": exc.details.get("location"),
                    },
                }
            if (fallback is llm and candidate is None) or not claim_recovery(
                "proposal", settings.generation_recovery_attempts
            ):
                raise
            with stage("proposal_fallback", "mixed"):
                proposal, stats = await fallback.propose(**kwargs)
                stats.api_attempts += exc.details.get("api_attempts", 1)
        if tests_task is not None and proposal.script is not None:
            try:
                proposal._test_cases, _ = await tests_task
                proposal._tests_attempted = True
            except NotImplementedError:
                proposal._tests_attempted = True
    except LLMError as exc:
        if audit:
            await audit.log_event("generation.failed", "proposal", payload={"diagnostic": str(exc)})
            await db.commit()
        raise GenerationFailedError(
            "No acceptable generation proposal",
            details={
                "category": exc.details.get("category", "response"),
                "diagnostics": [str(exc)],
                "location": exc.details.get("location"),
            },
        ) from exc
    finally:
        await finish_pending_tests(tests_task)
    return (proposal, stats), recall, None


async def _agent_proposal(
    db, llm, settings, kwargs, audit, recall, plan_id=None, *, script_only=False
):
    """Tool-using generation; tests come from the model's own check_script runs."""
    from ritesmith.llm.agent_loop import AgentGeneration

    agent = AgentGeneration(
        llm,
        capabilities=kwargs["available_capabilities"],
        profile=kwargs["profile"],
        language=kwargs["language"],
        script_only=script_only,
    )
    try:
        with stage("proposal", "luau_script" if script_only else "mixed"):
            proposal, stats = await agent.run(
                goal=kwargs["goal"],
                constraints=kwargs["constraints"],
                context=kwargs["context"],
                input_schema=kwargs["input_schema"],
                output_schema=kwargs["output_schema"],
            )
    except LLMError as exc:
        if audit:
            await audit.log_event(
                "generation.agent_transcript",
                "plan",
                plan_id,
                payload={"ok": False, "diagnostic": str(exc), "transcript": agent.transcript},
            )
            await audit.log_event("generation.failed", "proposal", payload={"diagnostic": str(exc)})
            # The request fails with 422 and the session rolls back: keep the evidence.
            await db.commit()
        details = {
            "category": exc.details.get("category", "agent"),
            "diagnostics": [str(exc)],
            "location": None,
        }
        if plan_id:
            details["plan_id"] = plan_id  # GET /plans/{plan_id}/transcript
        raise GenerationFailedError("No acceptable generation proposal", details=details) from exc
    if audit:
        await audit.log_event(
            "generation.agent_transcript",
            "plan",
            plan_id,
            payload={"ok": True, "turns": stats.api_attempts, "transcript": agent.transcript},
        )
    return (proposal, stats), recall, None
