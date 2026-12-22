"""Verified workflow recipes selected by the caller, built without a model call.

A caller that already knows the shape of the request (a threshold watch, a price swing)
sends ``context.template = {"name": ..., "params": {...}}``. The params are validated
against a closed model and the recipe is emitted as final Trama nodes, so generation is
deterministic, sub-second and free. Anything that does not fit a recipe still goes to
the model.

Every polling recipe stops on its own: either after its one action, or at a wall-clock
deadline computed when the plan is built (``runtime.timestamp`` is read each pass).
"""

from __future__ import annotations

import calendar
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ritesmith.core.presence_workflow import PresenceReminder, presence_arrival_workflow

_OPS = {"<": "<", "<=": "<=", ">": ">", ">=": ">=", "==": "===", "!=": "!=="}
_MAX_WINDOW = 14 * 86400
_MAX_OCCURRENCES = 60
_MAX_HORIZON_YEARS = 10
_DEFAULT_SERIES_YEARS = 10


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class HomeCall(_Closed):
    """One ``home.execute`` call: a device capability on a target (see docs/home-capability-contract.md)."""

    capability: str = Field(min_length=3, max_length=80, pattern=r"^[a-z_]+\.[A-Za-z_]+$")
    target: str = Field(min_length=1, max_length=200)
    input: dict = Field(default_factory=dict)


class ThresholdAction(_Closed):
    """Poll a device reading; when it crosses ``value``, act once, notify once, stop."""

    read: HomeCall
    # Path under the home.execute ``result`` object, e.g. "state.current_temperature".
    metric_path: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.]+$")
    op: Literal["<", "<=", ">", ">=", "==", "!="]
    # Numbers for thresholds; a bool/str for state matches (motion detected, door open).
    value: float | bool | str
    action: HomeCall | None = None  # one action (kept for existing callers)
    # Several actions, in order ("desliga o ar e liga o ventilador"). Never drop one to fit.
    actions: list[HomeCall] = Field(default_factory=list, max_length=6)
    notify: str | None = Field(default=None, min_length=1, max_length=1000)
    timeout_notify: str | None = Field(default=None, min_length=1, max_length=1000)
    interval_seconds: int = Field(default=300, ge=30, le=86400)
    window_seconds: int = Field(default=12 * 3600, ge=60, le=_MAX_WINDOW)
    # Wait before the first read ("between midnight and 6am" starting now at 21:00).
    start_delay_seconds: int = Field(default=0, ge=0, le=86400)

    @model_validator(mode="after")
    def does_something(self):
        if self.action is not None and self.actions:
            raise ValueError("give action or actions, not both")
        if self.action is None and not self.actions and self.notify is None:
            raise ValueError("threshold_action needs actions, a notify text, or both")
        if self.op in ("<", "<=", ">", ">=") and isinstance(self.value, (bool, str)):
            raise ValueError(f"op {self.op} needs a numeric value")
        return self


class PriceVariation(_Closed):
    """Capture a base price now; notify once when it moves more than ``percent``."""

    kind: Literal["crypto", "fiat"]
    symbol: str = Field(min_length=2, max_length=20, pattern=r"^[A-Za-z0-9-]+$")
    currency: str = Field(default="BRL", min_length=3, max_length=10, pattern=r"^[A-Za-z]+$")
    percent: float = Field(gt=0, le=100)
    direction: Literal["up", "down", "both"] = "both"
    interval_seconds: int = Field(default=3600, ge=60, le=86400)
    window_seconds: int = Field(default=86400, ge=60, le=_MAX_WINDOW)
    label: str | None = Field(default=None, max_length=80)


class PresenceChange(_Closed):
    """Act once when the household's presence changes: someone arrives, everyone leaves."""

    people: list[str] = Field(min_length=1, max_length=4)
    # all_away: every listed person absent; any_home: at least one present.
    event: Literal["all_away", "any_home"]
    # Wait to observe the opposite state first, so a condition already true when the
    # automation starts does not fire immediately (arrival means a real transition).
    require_transition: bool = True
    delay_seconds: int = Field(default=0, ge=0, le=6 * 3600)
    actions: list[HomeCall] = Field(default_factory=list, max_length=6)
    notify: str | None = Field(default=None, min_length=1, max_length=1000)
    interval_seconds: int = Field(default=60, ge=30, le=3600)
    window_seconds: int = Field(default=24 * 3600, ge=300, le=_MAX_WINDOW)

    @model_validator(mode="after")
    def does_something(self):
        if not self.actions and self.notify is None:
            raise ValueError("presence_change needs actions, a notify text, or both")
        if len({p.strip().lower() for p in self.people}) != len(self.people):
            raise ValueError("people must be distinct")
        return self


class DelayedAction(_Closed):
    """Wait a short, exact time, then run the given device calls once ("apaga a luz em 10 s").

    The caller already resolved every target and chose every capability, so nothing is
    left to interpret: the recipe is not sent to intent verification.
    """

    delay_seconds: int = Field(ge=1, le=6 * 3600)
    actions: list[HomeCall] = Field(min_length=1, max_length=12)
    # Sent when any call does not report success; a delayed action has nobody watching.
    failure_notify: str | None = Field(default=None, min_length=1, max_length=1000)


class DirectCall(_Closed):
    """Run one capability call now, as a plan ("cria esse evento"). The caller fixed the
    capability and its input, so nothing is left to interpret. A privileged capability
    makes the plan need approval: it runs behind the approval gate."""

    capability: str = Field(
        min_length=3, max_length=120, pattern=r"^[A-Za-z0-9_]+\.[A-Za-z_][A-Za-z0-9_]*$"
    )
    input: dict = Field(default_factory=dict)


class Repeat(_Closed):
    every: int = Field(ge=1, le=120)
    unit: Literal["days", "weeks", "months", "years"]


class ScheduledReminder(_Closed):
    """Send a text at a wall-clock date and time, optionally repeating on the calendar.

    Every occurrence is computed when the plan is built (months and years are calendar
    steps anchored on ``first_at``: the 31st falls back to the month's last day and
    returns to the 31st when it can), and each gap becomes one durable Trama sleep.
    """

    message: str = Field(min_length=1, max_length=2000)
    # Local wall-clock time, e.g. "2027-05-15T08:00"; an explicit offset is honoured.
    first_at: datetime
    timezone: str = Field(default="America/Sao_Paulo", max_length=64)
    repeat: Repeat | None = None
    # Total reminders including the first. Without count/until a repeating series stops
    # after _DEFAULT_SERIES_YEARS and says so in its last message.
    count: int | None = Field(default=None, ge=1, le=_MAX_OCCURRENCES)
    until: date | None = None

    @model_validator(mode="after")
    def coherent(self):
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {self.timezone!r}") from exc
        if self.repeat is None and ((self.count or 1) > 1 or self.until is not None):
            raise ValueError("count > 1 or until needs repeat={every, unit}")
        if self.count is not None and self.until is not None:
            raise ValueError("give count or until, not both")
        return self

    def occurrences(self, now: datetime) -> tuple[list[datetime], bool]:
        """Aware datetimes of every reminder, and whether the default cap cut the series."""
        tz = ZoneInfo(self.timezone)
        first = self.first_at if self.first_at.tzinfo else self.first_at.replace(tzinfo=tz)
        if first <= now + timedelta(seconds=60):
            raise ValueError(
                f"first_at {first.isoformat()} is not in the future "
                f"(now {now.astimezone(tz).isoformat(timespec='minutes')})"
            )
        if first > now + timedelta(days=366 * _MAX_HORIZON_YEARS):
            raise ValueError(f"first_at more than {_MAX_HORIZON_YEARS} years away")
        if self.repeat is None:
            return [first], False
        limit = self.count or _MAX_OCCURRENCES
        horizon = (
            datetime.combine(self.until, time_of_day.max, tzinfo=first.tzinfo)
            if self.until is not None
            else _add(first, years=_DEFAULT_SERIES_YEARS)
            if self.count is None
            else None
        )
        out = []
        for k in range(limit):
            at = _step(first, self.repeat, k)
            if horizon is not None and at > horizon:
                break
            out.append(at)
        if self.until is not None and not out:
            raise ValueError("until is before first_at")
        capped = self.count is None and self.until is None
        return out, capped


def _add(at: datetime, *, months: int = 0, years: int = 0) -> datetime:
    total = at.month - 1 + months + 12 * years
    year, month = at.year + total // 12, total % 12 + 1
    day = min(at.day, calendar.monthrange(year, month)[1])
    return at.replace(year=year, month=month, day=day)


def _step(first: datetime, repeat: Repeat, k: int) -> datetime:
    n = repeat.every * k
    if repeat.unit == "days":
        return first + timedelta(days=n)
    if repeat.unit == "weeks":
        return first + timedelta(weeks=n)
    if repeat.unit == "months":
        return _add(first, months=n)
    return _add(first, years=n)


@dataclass(frozen=True)
class Template:
    spec: type[BaseModel]
    build: Callable[[BaseModel, str], dict]
    capabilities: tuple[str, ...]
    # False when the caller fixed every parameter (targets, capabilities, times) itself:
    # there is no interpretation left for the intent verifier to check, and its model
    # call would only delay a short timer.
    verify: bool = True


def _task(base_url: str, node_id: str, capability: str, input_: dict, next_: str) -> dict:
    return {
        "id": node_id,
        "kind": "task",
        "next": next_,
        "action": {
            "mode": "sync",
            "request": {
                "url": base_url.rstrip("/") + "/trama/execute",
                "verb": "POST",
                "headers": {
                    "Authorization": "Bearer __TRAMA_TOKEN__",
                    "Content-Type": "application/json",
                },
                "body": {"capability_name": capability, "input": input_},
            },
            "successStatusCodes": [200],
        },
    }


def _out(node_id: str, path: str = "") -> str:
    root = f"nodes.{node_id}.response.body.output"
    return f"{root}.{path}" if path else root


def _home(base_url, node_id, call: HomeCall, next_):
    body = {"capability": call.capability, "target": call.target, "input": call.input}
    return _task(base_url, node_id, "home.execute", body, next_)


def _deadline_nodes(base_url, deadline: float, on_timeout: str, loop: str) -> list[dict]:
    """clock → past deadline? → on_timeout, else sleep handled by caller via ``loop``."""
    return [
        _task(base_url, "clock", "runtime.timestamp", {}, "check_deadline"),
        {
            "id": "check_deadline",
            "kind": "switch",
            "cases": [
                {
                    "name": "expired",
                    "when": {">": [{"var": _out("clock", "result")}, deadline]},
                    "target": on_timeout,
                }
            ],
            "default": loop,
        },
    ]


def threshold_action_workflow(spec: ThresholdAction, base_url: str) -> dict:
    deadline = round(time.time() + spec.start_delay_seconds + spec.window_seconds)
    metric = {"var": _out("read", "result." + spec.metric_path)}
    crossed = {
        "and": [
            {"===": [{"var": _out("read", "success")}, True]},
            {"!=": [metric, None]},
            {_OPS[spec.op]: [metric, spec.value]},
        ]
    }
    nodes = [
        _home(base_url, "read", spec.read, "check"),
        {
            "id": "check",
            "kind": "switch",
            "cases": [{"name": "crossed", "when": crossed, "target": "act_entry"}],
            "default": "clock",
        },
        *_deadline_nodes(base_url, deadline, "timeout_entry", "wait"),
        {"id": "wait", "kind": "sleep", "durationSeconds": spec.interval_seconds, "next": "read"},
    ]
    actions = spec.actions or ([spec.action] if spec.action else [])
    steps = [f"act_{i}" for i in range(len(actions))] + (["notify"] if spec.notify else [])
    steps[0] = "act_entry"  # the crossing case targets act_entry
    for i, call in enumerate(actions):
        nodes.append(_home(base_url, steps[i], call, steps[i + 1] if i + 1 < len(steps) else "end"))
    if spec.notify:
        text = spec.notify.replace(
            "{value}", "{{ " + _out("read", "result." + spec.metric_path) + " }}"
        )
        nodes.append(_task(base_url, steps[-1], "telegram.send", {"text": text}, "end"))
    if spec.timeout_notify:
        nodes.append(
            _task(base_url, "timeout_entry", "telegram.send", {"text": spec.timeout_notify}, "end")
        )
    else:
        # Nothing to say on timeout: a zero-cost terminal step keeps the graph explicit.
        nodes.append(_task(base_url, "timeout_entry", "runtime.timestamp", {}, "end"))
    entry = "read"
    if spec.start_delay_seconds:
        nodes.insert(
            0,
            {
                "id": "start_wait",
                "kind": "sleep",
                "durationSeconds": spec.start_delay_seconds,
                "next": "read",
            },
        )
        entry = "start_wait"
    return {
        "name": "threshold_action",
        "version": "1.0.0",
        # Validator metadata for the polling back-edge; the deadline is what stops it.
        "max_iterations": 20,
        "entrypoint": entry,
        "nodes": nodes,
    }


def price_variation_workflow(spec: PriceVariation, base_url: str) -> dict:
    deadline = round(time.time() + spec.window_seconds)
    if spec.kind == "crypto":
        capability = "market.coin_price"
        args = {"symbol": spec.symbol.lower(), "currency": spec.currency.lower()}
        field = "price"
    else:
        capability = "market.exchange_rate"
        args = {"from_currency": spec.symbol.lower(), "to_currency": spec.currency.lower()}
        field = "rate"
    base = {"var": _out("base", field)}
    now = {"var": _out("fetch", field)}
    factor = spec.percent / 100
    up = {">": [now, {"*": [base, 1 + factor]}]}
    down = {"<": [now, {"*": [base, 1 - factor]}]}
    moved = {"up": up, "down": down, "both": {"or": [up, down]}}[spec.direction]
    label = spec.label or spec.symbol.upper()
    text = (
        f"{label}: variou mais de {spec.percent:g}% — agora {{{{ {_out('fetch', field)} }}}} "
        f"{spec.currency.upper()} (base {{{{ {_out('base', field)} }}}})."
    )
    nodes = [
        _task(base_url, "base", capability, args, "wait"),
        {"id": "wait", "kind": "sleep", "durationSeconds": spec.interval_seconds, "next": "fetch"},
        _task(base_url, "fetch", capability, args, "check"),
        {
            "id": "check",
            "kind": "switch",
            "cases": [{"name": "moved", "when": moved, "target": "notify"}],
            "default": "clock",
        },
        *_deadline_nodes(base_url, deadline, "end", "wait"),
        _task(base_url, "notify", "telegram.send", {"text": text}, "end"),
    ]
    return {
        "name": "price_variation",
        "version": "1.0.0",
        "max_iterations": 20,
        "entrypoint": "base",
        "nodes": nodes,
    }


def presence_change_workflow(spec: PresenceChange, base_url: str) -> dict:
    deadline = round(time.time() + spec.window_seconds)

    def present(node_id: str, value: bool) -> dict:
        root = _out(node_id)
        return {
            "and": [
                {"===": [{"var": root + ".success"}, True]},
                {"===": [{"var": root + ".result.present"}, value]},
            ]
        }

    def condition(prefix: str, event: str) -> dict:
        ids = [f"{prefix}_{i}" for i in range(len(spec.people))]
        if event == "all_away":
            return {"and": [present(i, False) for i in ids]}
        return {"or": [present(i, True) for i in ids]}

    def phase(prefix: str, event: str, on_match: str) -> list[dict]:
        nodes = []
        for i, person in enumerate(spec.people):
            following = f"{prefix}_{i + 1}" if i + 1 < len(spec.people) else f"{prefix}_check"
            call = HomeCall(capability="presence.read", target=person)
            nodes.append(_home(base_url, f"{prefix}_{i}", call, following))
        nodes += [
            {
                "id": f"{prefix}_check",
                "kind": "switch",
                "cases": [{"name": event, "when": condition(prefix, event), "target": on_match}],
                "default": f"{prefix}_clock",
            },
            _task(base_url, f"{prefix}_clock", "runtime.timestamp", {}, f"{prefix}_deadline"),
            {
                "id": f"{prefix}_deadline",
                "kind": "switch",
                "cases": [
                    {
                        "name": "expired",
                        "when": {">": [{"var": _out(f"{prefix}_clock", "result")}, deadline]},
                        "target": "end",
                    }
                ],
                "default": f"{prefix}_wait",
            },
            {
                "id": f"{prefix}_wait",
                "kind": "sleep",
                "durationSeconds": spec.interval_seconds,
                "next": f"{prefix}_0",
            },
        ]
        return nodes

    opposite = "any_home" if spec.event == "all_away" else "all_away"
    effects: list[dict] = []
    steps = [f"act_{i}" for i in range(len(spec.actions))] + (["notify"] if spec.notify else [])
    first_effect = steps[0]
    if spec.delay_seconds:
        effects.append(
            {
                "id": "delay",
                "kind": "sleep",
                "durationSeconds": spec.delay_seconds,
                "next": steps[0],
            }
        )
        first_effect = "delay"
    for i, action in enumerate(spec.actions):
        effects.append(
            _home(base_url, f"act_{i}", action, steps[i + 1] if i + 1 < len(steps) else "end")
        )
    if spec.notify:
        effects.append(_task(base_url, "notify", "telegram.send", {"text": spec.notify}, "end"))

    nodes = []
    if spec.require_transition:
        nodes += phase("before", opposite, "after_0")
    nodes += phase("after", spec.event, first_effect)
    nodes += effects
    return {
        "name": "presence_change",
        "version": "1.0.0",
        # Validator metadata for the polling back-edges; the deadline is what stops it.
        "max_iterations": 20,
        "entrypoint": "before_0" if spec.require_transition else "after_0",
        "nodes": nodes,
    }


def delayed_action_workflow(spec: DelayedAction, base_url: str) -> dict:
    steps = [f"act_{i}" for i in range(len(spec.actions))]
    last = "check" if spec.failure_notify else "end"
    nodes: list[dict] = [
        # A durable Trama sleep: a restart during the wait does not lose or repeat it.
        {"id": "wait", "kind": "sleep", "durationSeconds": spec.delay_seconds, "next": steps[0]}
    ]
    for i, call in enumerate(spec.actions):
        nodes.append(_home(base_url, steps[i], call, steps[i + 1] if i + 1 < len(steps) else last))
    if spec.failure_notify:
        # Every call runs; one message afterwards if any of them did not succeed.
        all_ok = {"and": [{"===": [{"var": _out(step, "success")}, True]} for step in steps]}
        nodes += [
            {
                "id": "check",
                "kind": "switch",
                "cases": [{"name": "all_ok", "when": all_ok, "target": "end"}],
                "default": "notify_failure",
            },
            _task(
                base_url, "notify_failure", "telegram.send", {"text": spec.failure_notify}, "end"
            ),
        ]
    return {"name": "delayed_action", "version": "1.0.0", "entrypoint": "wait", "nodes": nodes}


def direct_call_workflow(spec: DirectCall, base_url: str) -> dict:
    return {
        "name": "direct_call",
        "version": "1.0.0",
        "entrypoint": "call",
        "nodes": [_task(base_url, "call", spec.capability, spec.input, "end")],
    }


def scheduled_reminder_workflow(
    spec: ScheduledReminder, base_url: str, now: datetime | None = None
) -> dict:
    now = now or datetime.now(UTC)
    occurrences, capped = spec.occurrences(now)
    nodes: list[dict] = []
    previous = now
    for i, at in enumerate(occurrences):
        last = i + 1 == len(occurrences)
        text = spec.message
        if last and capped:
            text += (
                f"\n\n(Último lembrete desta série de {_DEFAULT_SERIES_YEARS} anos — "
                "peça de novo se quiser continuar.)"
            )
        nodes.append(
            {
                "id": f"wait_{i}",
                "kind": "sleep",
                # Gaps between wall-clock targets; Trama persists wakeAt, so a restart
                # does not lose or shift the schedule.
                "durationSeconds": max(1, round((at - previous).total_seconds())),
                "next": f"remind_{i}",
            }
        )
        nodes.append(
            _task(
                base_url,
                f"remind_{i}",
                "telegram.send",
                {"text": text},
                "end" if last else f"wait_{i + 1}",
            )
        )
        previous = at
    return {
        "name": "scheduled_reminder",
        "version": "1.0.0",
        "entrypoint": "wait_0",
        "nodes": nodes,
    }


TEMPLATES: dict[str, Template] = {
    "presence_reminder": Template(
        PresenceReminder, presence_arrival_workflow, ("home.execute", "telegram.send")
    ),
    "threshold_action": Template(
        ThresholdAction,
        threshold_action_workflow,
        ("home.execute", "telegram.send", "runtime.timestamp"),
    ),
    "presence_change": Template(
        PresenceChange,
        presence_change_workflow,
        ("home.execute", "runtime.timestamp"),
    ),
    "price_variation": Template(
        PriceVariation,
        price_variation_workflow,
        ("telegram.send", "runtime.timestamp"),  # + the market capability for its kind
    ),
    "scheduled_reminder": Template(
        ScheduledReminder, scheduled_reminder_workflow, ("telegram.send",)
    ),
    "delayed_action": Template(
        DelayedAction, delayed_action_workflow, ("home.execute", "telegram.send"), verify=False
    ),
    # The capability is the caller's; workflow validation checks that it exists.
    "direct_call": Template(DirectCall, direct_call_workflow, (), verify=False),
}

# Fields that only make sense for a time-based request. presence_reminder ignores them,
# so a request carrying both was misrouted (a dated reminder became an arrival one).
_SCHEDULE_HINTS = ("schedule_hours", "duration_days", "runs_per_day", "first_at", "repeat")


def requested_template(context: dict | None) -> tuple[str, BaseModel] | None:
    """The validated recipe a request asks for, or None. Invalid params raise."""
    context = context or {}
    if "presence_reminder" in context:  # original contract, kept for existing callers
        mixed = [k for k in (*_SCHEDULE_HINTS, "template") if k in context]
        if mixed:
            raise ValueError(
                "presence_reminder fires once on the next arrival and ignores "
                f"{', '.join(mixed)}; for a reminder at a date/time (optionally repeating) "
                "use template scheduled_reminder instead"
            )
        return "presence_reminder", PresenceReminder.model_validate(context["presence_reminder"])
    choice = context.get("template")
    if choice is None:
        return None
    if not isinstance(choice, dict) or set(choice) - {"name", "params"}:
        raise ValueError("context.template must be {name, params}")
    name = choice.get("name")
    if name not in TEMPLATES:
        raise ValueError(f"Unknown template {name!r}; available: {sorted(TEMPLATES)}")
    return name, TEMPLATES[name].spec.model_validate(choice.get("params") or {})


def build_template(name: str, spec: BaseModel, base_url: str) -> dict:
    return TEMPLATES[name].build(spec, base_url)
