"""Automation rules engine: watch conditions and run actions.

A rule fires when its conditions hold. Fire-on-change semantics: the rule only
fires when the conditions transition from false to true. While the conditions
stay true nothing re-fires, so an automation never spams Modbus writes while a
sensor stays above a threshold.

The condition checks are also exposed as a pure evaluator (no actions) so the
dashboard/API playground can dry-run a rule — including what-if value overrides.

Triggers:

* entity changes — the scheduler subscribes to the state store and re-evaluates
  the affected rules;
* time — each rule engine waits until its next time boundary (top-of-hour for
  ``every`` rules, the fixed clock time for daily ``at`` rules) and evaluates
  again at that moment.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from app.config import (
    ActionConfig,
    NumericCondition,
    RuleConditions,
    RuleConfig,
    SwitchStateCondition,
    TimeCondition,
    WeatherCondition,
)
from app.state import StateStore

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(value: Any) -> str:
    """Format a number compactly (whole numbers without decimals)."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:g}"


def _range_operator(above: Optional[float], below: Optional[float]) -> str:
    parts = []
    if above is not None:
        parts.append(f"> {_fmt(above)}")
    if below is not None:
        parts.append(f"< {_fmt(below)}")
    return " and ".join(parts)


def _is_match(value: Any, above: Optional[float], below: Optional[float]) -> bool:
    """Numeric range check: ``above < value < below`` (strict)."""
    if value is None:
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(number):
        return False
    if above is not None and number <= above:
        return False
    if below is not None and number >= below:
        return False
    return True


@dataclass
class ConditionResult:
    """One condition's evaluation, for display in the playground."""

    type: str  # "time" | "numeric" | "switch" | "weather"
    passed: bool
    operator: str = ""
    detail: str = ""
    entity: Optional[str] = None
    current: Any = None  # the live value
    used: Any = None  # value actually evaluated (override if any)
    overridden: bool = False
    available: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "entity": self.entity,
            "passed": self.passed,
            "operator": self.operator,
            "detail": self.detail,
            "current": self.current,
            "used": self.used,
            "overridden": self.overridden,
            "available": self.available,
        }


def parse_duration(value: str) -> float:
    """Parse a compact duration like ``30m``, ``2h``, ``90s`` into seconds."""
    text = value.strip().lower()
    if text.endswith("h") and text[:-1].strip().lstrip("-").isdigit():
        return float(text[:-1]) * 3600
    if text.endswith("m") and text[:-1].strip().lstrip("-").isdigit():
        return float(text[:-1]) * 60
    if text.endswith("s") and text[:-1].strip().lstrip("-").isdigit():
        return float(text[:-1])
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"invalid duration: {value!r}") from exc


_TIME_ONLY = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def parse_now(value: str) -> datetime:
    """Parse a playground time override.

    Accepts ``HH:MM``/``HH:MM:SS`` (today at that local time) or an ISO 8601
    datetime (``2026-12-12T22:00``, optionally with a timezone). Naive values
    are interpreted in the server's local timezone, like rule schedules are.
    """
    text = value.strip()
    if not text:
        raise ValueError("invalid time: empty")
    match = _TIME_ONLY.match(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        second = int(match.group(3) or 0)
        local_now = datetime.now().astimezone()
        try:
            return local_now.replace(
                hour=hour, minute=minute, second=second, microsecond=0
            )
        except ValueError as exc:
            raise ValueError(f"invalid time: {value!r}") from exc
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid time: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _next_boundary(now: datetime, every_seconds: float) -> datetime:
    """Next evaluation time for an interval rule, aligned to whole multiples."""
    epoch = now.timestamp()
    period = max(every_seconds, 1.0)
    next_epoch = (int(epoch // period) + 1) * period
    return datetime.fromtimestamp(next_epoch, tz=timezone.utc)


def _seconds_until_local_time(
    now: datetime, hour: int, minute: int, days: list[int]
) -> float:
    """Seconds from ``now`` until the next HH:MM local time (with day filter)."""
    local_now = now.astimezone()
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for _ in range(8):  # at most a week of days
        if candidate > local_now and (not days or candidate.weekday() in days):
            return max((candidate - local_now).total_seconds(), 0.0)
        candidate += timedelta(days=1)
    return 86400.0


def _check_time_at(t: TimeCondition, now: datetime) -> bool:
    """True when ``now`` is inside the minute of the rule's fixed ``at`` time."""
    local_now = now.astimezone()
    hour, minute = (int(part) for part in t.at.split(":"))
    if (local_now.hour, local_now.minute) != (hour, minute):
        return False
    if t.days and local_now.weekday() not in t.days:
        return False
    return True


def _check_time_every(t: TimeCondition, epoch: float) -> bool:
    """True when the epoch is inside the first second of a whole-multiple boundary."""
    period = parse_duration(t.every)
    return (epoch % period) < 1.0


def _eval_time(
    t: TimeCondition, now: datetime, overridden: bool = False
) -> ConditionResult:
    if t.every:
        operator = f"every {t.every}"
        passed = _check_time_every(t, now.timestamp())
        current = now.strftime("%H:%M:%S")
    else:
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        days = f" on {','.join(day_names[d] for d in t.days)}" if t.days else ""
        operator = f"at {t.at}{days}"
        passed = _check_time_at(t, now)
        current = now.astimezone().strftime("%H:%M %a")
    prefix = "simulated" if overridden else "now"
    detail = f"{prefix} {current} → {'in window' if passed else 'outside window'}"
    return ConditionResult(
        type="time",
        passed=passed,
        operator=operator,
        current=current,
        used=current,
        overridden=overridden,
        detail=detail,
    )


def _eval_numeric(
    cond: NumericCondition, store: StateStore, overrides: dict[str, Any]
) -> ConditionResult:
    entity = store.get(cond.entity)
    live = entity.state if (entity is not None and entity.available) else None
    used = overrides.get(cond.entity, live)
    if cond.equals is not None:
        operator = f"= {_fmt(cond.equals)}"
        try:
            number = float(used)
            passed = math.isfinite(number) and number == cond.equals
        except (TypeError, ValueError):
            passed = False
    else:
        operator = _range_operator(cond.above, cond.below)
        passed = _is_match(used, cond.above, cond.below)
    if used is None:
        detail = "no value (entity unavailable or not polled yet)"
    else:
        detail = f"{_fmt(used)} {operator} → {'pass' if passed else 'fail'}"
    return ConditionResult(
        type="numeric",
        entity=cond.entity,
        passed=passed,
        operator=operator,
        current=live,
        used=used,
        overridden=cond.entity in overrides,
        available=entity is not None and entity.available,
        detail=detail,
    )


def _eval_switch(
    cond: SwitchStateCondition, store: StateStore, overrides: dict[str, Any]
) -> ConditionResult:
    entity = store.get(cond.entity)
    live = entity.state if (entity is not None and entity.available) else None
    used = overrides.get(cond.entity, live)
    operator = f"is {cond.state}"
    passed = str(used).strip().lower() == cond.state.lower()
    if used is None:
        detail = "no value (entity unavailable or not polled yet)"
    else:
        detail = f"state {used} {operator} → {'pass' if passed else 'fail'}"
    return ConditionResult(
        type="switch",
        entity=cond.entity,
        passed=passed,
        operator=operator,
        current=live,
        used=used,
        overridden=cond.entity in overrides,
        available=entity is not None and entity.available,
        detail=detail,
    )


def _eval_weather(
    cond: WeatherCondition, store: StateStore, overrides: dict[str, Any]
) -> ConditionResult:
    entity = store.get(cond.entity)
    live = entity.state if (entity is not None and entity.available) else None
    used = overrides.get(cond.entity, live)
    if cond.equals is not None:
        operator = f"= {cond.equals}"
        passed = used is not None and str(used).strip().lower() == cond.equals.lower()
    else:
        operator = _range_operator(cond.above, cond.below)
        passed = _is_match(used, cond.above, cond.below)
    if used is None:
        detail = "no value (entity unavailable or not polled yet)"
    else:
        detail = f"{_fmt(used)} {operator} → {'pass' if passed else 'fail'}"
    return ConditionResult(
        type="weather",
        entity=cond.entity,
        passed=passed,
        operator=operator,
        current=live,
        used=used,
        overridden=cond.entity in overrides,
        available=entity is not None and entity.available,
        detail=detail,
    )


def evaluate_conditions(
    rule: RuleConditions,
    store: StateStore,
    overrides: Optional[dict[str, Any]] = None,
    now: Optional[datetime] = None,
    now_overridden: bool = False,
) -> tuple[list[ConditionResult], bool]:
    """Evaluate a rule's conditions without running its actions.

    Returns ``(results, holds)`` where ``results`` is one :class:`ConditionResult`
    per condition (in rule order) and ``holds`` is the overall all/any outcome.
    ``overrides`` maps entity ids to fake values used instead of the live state;
    ``now`` simulates the clock (used for time conditions).
    """
    overrides = overrides or {}
    now = now or _utcnow()
    results: list[ConditionResult] = []

    if rule.time is not None:
        results.append(_eval_time(rule.time, now, overridden=now_overridden))
    for cond in rule.numeric:
        results.append(_eval_numeric(cond, store, overrides))
    for cond in rule.switch:
        results.append(_eval_switch(cond, store, overrides))
    for cond in rule.weather:
        results.append(_eval_weather(cond, store, overrides))

    if not results:
        return results, False
    if rule.match == "all":
        return results, all(result.passed for result in results)
    return results, any(result.passed for result in results)


class RuleEngine:
    """Evaluates one rule and fires its actions on a false→true transition."""

    def __init__(
        self,
        config: RuleConfig,
        store: StateStore,
        *,
        execute_action: Callable[[ActionConfig], Any],
    ) -> None:
        self.config = config
        self.store = store
        self._execute_action = execute_action
        self._wake = asyncio.Event()
        self._timer_task: Optional[asyncio.Task[None]] = None
        self._fired = False
        self._last_state: Optional[bool] = None
        self._last_eval_reason = ""

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    @property
    def state(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "fired": self._fired,
            "last_state": self._last_state,
            "last_eval_reason": self._last_eval_reason,
        }

    def notify_change(self) -> None:
        self._wake.set()

    def depends_on(self, entity_id: str) -> bool:
        return any(
            cond.entity == entity_id
            for cond in [*self.config.numeric, *self.config.switch, *self.config.weather]
        )

    def _seconds_until_next_time(self) -> float:
        """Delay until the next time evaluation, or infinity for pure-change rules."""
        t = self.config.time
        if t is None:
            return float("inf")
        now = _utcnow()
        if t.every:
            return max((_next_boundary(now, parse_duration(t.every)) - now).total_seconds(), 0.0)
        hour, minute = (int(part) for part in t.at.split(":"))
        return _seconds_until_local_time(now, hour, minute, t.days)

    async def start(self) -> None:
        self._timer_task = asyncio.create_task(self._run(), name=f"rule:{self.config.id}")
        await self.evaluate(reason="startup")

    async def stop(self) -> None:
        if self._timer_task is not None:
            self._timer_task.cancel()
            await asyncio.gather(self._timer_task, return_exceptions=True)
            self._timer_task = None

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._seconds_until_next_time())
            except asyncio.TimeoutError:
                reason = "time"
            else:
                reason = "change"
            finally:
                self._wake.clear()
            await self.evaluate(reason=reason)
            # A pure interval rule ("every" and nothing else) fires at each
            # boundary: re-arm so the next boundary fires again. Rules that
            # combine "every" with other conditions keep fire-on-change semantics.
            if (
                reason == "time"
                and self.config.time is not None
                and self.config.time.every
                and not self.config.numeric
                and not self.config.switch
                and not self.config.weather
            ):
                self._fired = False

    async def evaluate(self, reason: str = "") -> None:
        if not self.config.enabled:
            self._last_eval_reason = reason or "evaluate"
            return
        holds = await self._check_conditions()
        self._last_state = holds
        self._last_eval_reason = reason or "evaluate"

        if holds and not self._fired:
            self._fired = True
            logger.info(
                "rule '%s' fired (%s): %s",
                self.config.id,
                reason,
                ", ".join(action.entity for action in self.config.actions),
            )
            await self._run_actions()
        elif not holds:
            self._fired = False

    async def _check_conditions(self) -> bool:
        _, holds = evaluate_conditions(self.config, self.store)
        return holds

    async def _run_actions(self) -> None:
        for action in self.config.actions:
            try:
                await self._execute_action(action)
            except Exception:  # noqa: BLE001 - a failing action must not kill the rule loop
                logger.exception("rule '%s' action %s failed", self.config.id, action.entity)


class RuleScheduler:
    """Owns every rule engine and fans state changes into the affected rules."""

    def __init__(
        self,
        rules: list[RuleConfig],
        store: StateStore,
        *,
        execute_action: Callable[[ActionConfig], Any],
    ) -> None:
        self.store = store
        self._execute_action = execute_action
        self.engines: list[RuleEngine] = [
            RuleEngine(rule, store, execute_action=execute_action) for rule in rules
        ]
        self._queue: Optional[asyncio.Queue[dict[str, Any]]] = None
        self._queue_task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        self._queue = self.store.subscribe()
        self._queue_task = asyncio.create_task(self._drain(), name="rules:drain")
        for engine in self.engines:
            await engine.start()

    async def add_rule(self, rule: RuleConfig) -> None:
        if any(engine.config.id == rule.id for engine in self.engines):
            raise ValueError(f"rule already registered: {rule.id}")
        engine = RuleEngine(rule, self.store, execute_action=self._execute_action)
        self.engines.append(engine)
        if self._queue is not None:
            await engine.start()

    async def stop(self) -> None:
        for engine in self.engines:
            await engine.stop()
        if self._queue_task is not None:
            self._queue_task.cancel()
            await asyncio.gather(self._queue_task, return_exceptions=True)
            self._queue_task = None
        if self._queue is not None:
            self.store.unsubscribe(self._queue)
            self._queue = None

    async def _drain(self) -> None:
        assert self._queue is not None
        while True:
            payload = await self._queue.get()
            if payload.get("type") != "state_changed":
                continue
            entity_id = payload.get("entity", {}).get("entity_id", "")
            for engine in self.engines:
                if engine.enabled and engine.depends_on(entity_id):
                    await engine.evaluate(reason=f"change:{entity_id}")
