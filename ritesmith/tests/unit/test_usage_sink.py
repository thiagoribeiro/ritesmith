"""usage_sink: off by default, disjoint buckets, daily sums, retry on failure."""

from types import SimpleNamespace as NS

import httpx
import pytest

from ritesmith.observability import usage_sink


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    usage_sink._acc.clear()
    monkeypatch.setattr(usage_sink, "_ensure_task", lambda: None)
    yield
    usage_sink._acc.clear()


def _usage(prompt=1000, cached=600, completion=50):
    return NS(
        prompt_tokens=prompt,
        completion_tokens=completion,
        prompt_tokens_details=NS(cached_tokens=cached),
        completion_tokens_details=NS(reasoning_tokens=30),
    )


def test_off_without_url(monkeypatch):
    monkeypatch.delenv("RITESMITH_USAGE_SINK_URL", raising=False)
    usage_sink.record("plan", "gpt-5-mini", _usage())
    assert not usage_sink._acc


def test_buckets_are_disjoint_and_reasoning_not_added():
    b = usage_sink.buckets(_usage())
    assert b == {"input": 400, "cached_input": 600, "output": 50}
    assert usage_sink.buckets(None) == {"input": 0}


async def test_sums_per_day_method_model_and_push(monkeypatch, httpx_mock):
    monkeypatch.setenv("RITESMITH_USAGE_SINK_URL", "http://collector/usage")
    monkeypatch.setenv("RITESMITH_USAGE_SINK_TOKEN", "t0k")
    usage_sink.record("plan", "gpt-5-mini-2025-08-07", _usage())
    usage_sink.record("plan", "gpt-5-mini", _usage())
    usage_sink.record("script_gen", "gpt-5-mini", _usage(prompt=10, cached=0, completion=5))

    httpx_mock.add_response(url="http://collector/usage", method="POST", json={"ok": True})
    async with httpx.AsyncClient() as c:
        assert await usage_sink.flush(c) == 5
    req = httpx_mock.get_request()
    assert req.headers["Authorization"] == "Bearer t0k"
    body = __import__("json").loads(req.content)
    assert body["mode"] == "add" and body["source"] == "ritesmith"
    plan_in = next(r for r in body["rows"] if r["feature"] == "plan" and r["token_type"] == "input")
    assert plan_in == {
        **plan_in,
        "app": "ritesmith",
        "model": "gpt-5-mini",
        "tokens": 800,
        "requests": 2,
    }
    assert not usage_sink._acc


async def test_failed_push_keeps_sums(monkeypatch, httpx_mock):
    monkeypatch.setenv("RITESMITH_USAGE_SINK_URL", "http://collector/usage")
    usage_sink.record("plan", "gpt-5-mini", _usage())
    httpx_mock.add_response(url="http://collector/usage", method="POST", status_code=503)
    async with httpx.AsyncClient() as c:
        assert await usage_sink.flush(c) == 0
    assert sum(v[0] for v in usage_sink._acc.values()) == 1050
