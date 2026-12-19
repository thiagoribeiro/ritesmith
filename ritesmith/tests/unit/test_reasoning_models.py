"""Chat Completions parameters follow the model family: reasoning models get
`max_completion_tokens` (+ effort) and never `temperature`/`max_tokens`."""

from types import SimpleNamespace

import pytest

from ritesmith.config import Settings
from ritesmith.llm.openai_provider import OpenAIProvider, is_reasoning_model


@pytest.mark.parametrize(
    "model,expected",
    [
        ("gpt-6.1-terra", True),
        ("gpt-6", True),
        ("gpt-5-mini", True),
        ("gpt-5.4-mini", True),
        ("gpt-10-preview", True),
        ("o3", True),
        ("o4-mini", True),
        ("gpt-4.1-mini", False),
        ("gpt-4o", False),
        ("gpt-3.5-turbo", False),
        ("omni-moderation-latest", False),
    ],
)
def test_is_reasoning_model(model, expected):
    assert is_reasoning_model(model) is expected


class FakeCompletions:
    def __init__(self):
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)
        msg = SimpleNamespace(content='{"ok": true}')
        return SimpleNamespace(
            model=kwargs["model"],
            usage=usage,
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        )


def provider(**settings):
    completions = FakeCompletions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return OpenAIProvider(Settings(**settings), client=client), completions


@pytest.mark.asyncio
async def test_gpt6_script_generation_sends_reasoning_params():
    prov, completions = provider(llm_script_model="gpt-6.1-terra", llm_script_effort="medium")
    await prov._chat(
        "gpt-6.1-terra", "sys", "user", max_tokens=6000, temperature=0.2, method="luau_gen"
    )
    kw = completions.kwargs
    assert kw["max_completion_tokens"] == 6000
    assert "max_tokens" not in kw and "temperature" not in kw
    assert kw["reasoning_effort"] == "medium"


@pytest.mark.asyncio
async def test_gpt41_keeps_temperature_and_max_tokens():
    prov, completions = provider()
    await prov._chat(
        "gpt-4.1-mini", "sys", "user", max_tokens=500, temperature=0.2, method="test_gen"
    )
    kw = completions.kwargs
    assert kw["max_tokens"] == 500 and kw["temperature"] == 0.2
    assert "max_completion_tokens" not in kw and "reasoning_effort" not in kw
