"""Generated tests that give a read tool no fixture are test defects: read-only
profiles fall back to one live run; profiles with effects still fail."""

import pytest

from ritesmith.config import Settings
from ritesmith.core.diagnostics import validation_diagnostics
from ritesmith.core.validation import ValidationPipeline
from ritesmith.runtime.base import RuntimeResult
from ritesmith.runtime.luau import luau_available
from ritesmith.runtime.providers.base import HostFunctionDef

pytestmark = pytest.mark.skipif(not luau_available(), reason="lunardyson not installed")

OUTPUT = {
    "type": "object",
    "required": ["max"],
    "properties": {"max": {"type": "number"}},
}
SCRIPT = """function run(input: Input, context: Context): Output
local rows = tools.metrics.query({expr = "max_over_time(t[24h])"})
return {max = tonumber(rows[1].value) or 0}
end"""


def metric_tools(profile):
    def never_live(**kwargs):
        raise AssertionError("validation must not call live tools")

    return {
        "metrics.query": HostFunctionDef(
            "metrics.query",
            profile,
            never_live,
            input_schema={
                "type": "object",
                "required": ["expr"],
                "properties": {"expr": {"type": "string"}},
            },
            output_schema={
                "type": "array",
                "items": {"type": "object", "properties": {"value": {"type": "string"}}},
            },
        )
    }


def no_fixture_case():
    # what gpt-4.1-mini returns today: made-up expectation, no tool data
    return {"input": {}, "expected_output": {"max": 29.8}, "source": "intent"}


@pytest.fixture
def tools(monkeypatch):
    def install(profile):
        for target in (
            "ritesmith.runtime.validation_session.luau_tools_for_profile",
            "ritesmith.runtime.luau.luau_tools_for_profile",
        ):
            monkeypatch.setattr(target, lambda _: metric_tools(profile))

    return install


@pytest.fixture
def live(monkeypatch):
    calls = []

    def install(result):
        async def execute(self, content, input_data, context, **kwargs):
            calls.append(kwargs.get("profile"))
            return result

        monkeypatch.setattr("ritesmith.runtime.luau.LuauScriptRuntime.execute", execute)
        return calls

    return install


async def validate(profile):
    return await ValidationPipeline(Settings()).run(
        SCRIPT,
        "luau_script",
        profile=profile,
        output_schema=OUTPUT,
        test_cases=[no_fixture_case(), no_fixture_case()],
    )


@pytest.mark.asyncio
async def test_readonly_without_fixtures_is_certified_by_one_live_run(tools, live):
    tools("readonly_network")
    calls = live(RuntimeResult(output={"max": 31.2}))
    result = await validate("readonly_network")
    assert result.valid, result.errors
    assert calls == ["readonly_network"]
    names = {c.name: c.status for c in result.checks}
    assert names["test_defect_0"] == "warning" and names["smoke_run"] == "passed"


@pytest.mark.asyncio
async def test_failing_live_run_is_a_repairable_failure(tools, live):
    tools("readonly_network")
    live(RuntimeResult(output={}, error="attempt to index nil"))
    result = await validate("readonly_network")
    assert not result.valid
    smoke = [d for d in validation_diagnostics(result) if d.location == "smoke_run"]
    assert smoke and smoke[0].repairable


@pytest.mark.asyncio
async def test_profile_with_effects_never_runs_live(tools, live):
    tools("notification")
    calls = live(RuntimeResult(output={"max": 1}))
    result = await validate("notification")
    assert not result.valid
    assert calls == []
    assert any("Missing fixture" in e for e in result.errors)


@pytest.mark.asyncio
async def test_fixture_with_other_arguments_is_still_the_scripts_fault(tools, live):
    tools("readonly_network")
    calls = live(RuntimeResult(output={"max": 1}))
    case = {
        **no_fixture_case(),
        "tool_fixtures": [
            {"tool": "metrics.query", "args": {"expr": "other"}, "output": [{"value": "1"}]}
        ],
    }
    result = await ValidationPipeline(Settings()).run(
        SCRIPT, "luau_script", profile="readonly_network", output_schema=OUTPUT, test_cases=[case]
    )
    assert not result.valid and calls == []
