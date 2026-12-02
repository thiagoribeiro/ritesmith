"""Optional push of LLM token usage to an external collector, as daily sums.

Off unless ``RITESMITH_USAGE_SINK_URL`` is set. When on, every LLM response's usage is
added to an in-memory sum keyed by (local day, method, model, token type). The sums are
POSTed every ``RITESMITH_USAGE_SINK_INTERVAL`` seconds (default 60) as::

    {"source": <RITESMITH_USAGE_SINK_SOURCE>, "mode": "add",
     "rows": [{"day", "app": "ritesmith", "feature": <method>, "model", "token_type", "tokens", "requests"}]}

Optional auth: ``Authorization: Bearer <RITESMITH_USAGE_SINK_TOKEN>``.

Token types are disjoint (input = prompt − cached; output already includes reasoning), so
the collector can price and sum them without double counting. The push never blocks or
fails a generation. If a push fails, the sums are kept and retried on the next tick.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import defaultdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

_SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_MAX_KEYS = 2000
_acc: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
_task: asyncio.Task | None = None


def _url() -> str:
    return os.getenv("RITESMITH_USAGE_SINK_URL", "")


def _day() -> str:
    try:
        tz = ZoneInfo(os.getenv("RITESMITH_LOCAL_TIMEZONE", "UTC"))
    except Exception:
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date().isoformat()


def buckets(usage: Any) -> dict[str, int]:
    def n(obj: Any, key: str) -> int:
        try:
            return max(0, int(getattr(obj, key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    prompt = n(usage, "prompt_tokens")
    cached = min(prompt, n(getattr(usage, "prompt_tokens_details", None), "cached_tokens"))
    out = {
        "input": prompt - cached,
        "cached_input": cached,
        "output": n(usage, "completion_tokens"),
    }
    return {k: v for k, v in out.items() if v or k == "input"}


def record(method: str, model: str | None, usage: Any) -> None:
    """Called right after each LLM response. Cheap and never raises."""
    if not _url():
        return
    try:
        model = _SNAPSHOT.sub("", (model or "unknown").lower()) or "unknown"
        day = _day()
        for tt, tokens in buckets(usage).items():
            key = (day, method or "unknown", model, tt)
            if key not in _acc and len(_acc) >= _MAX_KEYS:
                continue
            slot = _acc[key]
            slot[0] += tokens
            slot[1] += 1 if tt == "input" else 0
        _ensure_task()
    except Exception:
        logger.debug("usage_sink record failed", exc_info=True)


def _ensure_task() -> None:
    global _task
    if _task is None or _task.done():
        try:
            _task = asyncio.get_running_loop().create_task(_loop())
        except RuntimeError:  # no running loop (sync caller): the next async record starts it
            pass


def _drain() -> list[dict]:
    rows = [
        {
            "day": k[0],
            "app": "ritesmith",
            "feature": k[1],
            "model": k[2],
            "token_type": k[3],
            "tokens": v[0],
            "requests": v[1],
        }
        for k, v in _acc.items()
        if v[0] or v[1]
    ]
    _acc.clear()
    return rows


def _restore(rows: list[dict]) -> None:
    for r in rows:
        slot = _acc[(r["day"], r["feature"], r["model"], r["token_type"])]
        slot[0] += r["tokens"]
        slot[1] += r["requests"]


async def flush(client: httpx.AsyncClient | None = None) -> int:
    rows = _drain()
    if not rows:
        return 0
    headers = {}
    if token := os.getenv("RITESMITH_USAGE_SINK_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    body = {
        "source": os.getenv("RITESMITH_USAGE_SINK_SOURCE", "ritesmith"),
        "mode": "add",
        "rows": rows,
    }
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=10) as c:
                resp = await c.post(_url(), json=body, headers=headers)
        else:
            resp = await client.post(_url(), json=body, headers=headers)
        resp.raise_for_status()
        return len(rows)
    except Exception as exc:
        logger.warning(
            "usage_sink push failed (%s); keeping %d rows", type(exc).__name__, len(rows)
        )
        _restore(rows)
        return 0


async def _loop() -> None:
    interval = float(os.getenv("RITESMITH_USAGE_SINK_INTERVAL", "60"))
    while True:
        await asyncio.sleep(interval)
        await flush()
