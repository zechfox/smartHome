"""Tests for the automation rules engine."""

from __future__ import annotations

import pytest

from app.config import (
    ActionConfig,
    AppConfig,
    NumericCondition,
    RuleConfig,
    SwitchStateCondition,
    TimeCondition,
    WeatherCondition,
)
from app.rules import RuleEngine, parse_duration
from app.state import Entity, StateStore


def test_parse_duration():
    assert parse_duration("30m") == 1800
    assert parse_duration("2h") == 7200
    assert parse_duration("90s") == 90
    assert parse_duration("5") == 5
    with pytest.raises(ValueError):
        parse_duration("bogus")


def test_parse_now():
    from app.rules import parse_now

    assert parse_now("22:00").hour == 22
    assert parse_now("22:30:15").minute == 30
    assert parse_now("2026-12-12T22:00:00+00:00").hour == 22
    with pytest.raises(ValueError):
        parse_now("bogus")
    with pytest.raises(ValueError):
        parse_now("")
    with pytest.raises(ValueError):
        parse_now("25:00")


def test_evaluate_conditions_time_override():
    from app.rules import evaluate_conditions, parse_now

    store = StateStore()
    rule = RuleConfig(
        id="r",
        time=TimeCondition(at="08:00"),
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    now = parse_now("08:00")
    results, holds = evaluate_conditions(rule, store, now=now, now_overridden=True)
    assert holds is True
    assert results[0].type == "time"
    assert results[0].passed is True
    assert results[0].overridden is True
    assert results[0].detail.startswith("simulated")

    results, holds = evaluate_conditions(rule, store, now=parse_now("09:00"))
    assert holds is False
    assert results[0].passed is False


def test_rule_config_validates():
    with pytest.raises(ValueError, match="at least one condition"):
        RuleConfig(id="x", actions=[ActionConfig(entity="switch.a", state="on")])
    with pytest.raises(ValueError, match="at least one action"):
        RuleConfig(id="x", numeric=[NumericCondition(entity="sensor.t", above=20)])
    with pytest.raises(ValueError, match="exactly one"):
        TimeCondition(every="1h", at="08:00")
    with pytest.raises(ValueError, match="invalid time"):
        TimeCondition(at="25:99")


def test_on_off_coerced_from_yaml_bools():
    # YAML parses `on`/`off` as booleans; ensure they become strings.
    assert ActionConfig(entity="switch.a", state=True).state == "on"
    assert ActionConfig(entity="switch.a", state=False).state == "off"
    assert ActionConfig(entity="switch.a", state="on").state == "on"
    assert SwitchStateCondition(entity="switch.a", state=False).state == "off"


async def test_fire_on_change_semantics():
    store = StateStore()
    store.add(Entity(entity_id="sensor.t", name="T", domain="sensor", state=10))
    store.add(Entity(entity_id="switch.a", name="A", domain="switch", state="off"))
    actions = []

    async def execute(action, rule, reason):
        actions.append(action.model_dump())

    rule = RuleConfig(
        id="r1",
        numeric=[NumericCondition(entity="sensor.t", above=20)],
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    engine = RuleEngine(rule, store, execute_action=execute)

    await engine.evaluate()
    assert actions == []  # 10 not > 20

    await store.set_state("sensor.t", 25)
    await engine.evaluate()
    assert actions == [{"entity": "switch.a", "state": "on", "duration": None}]

    # Stays above -> no re-fire
    await store.set_state("sensor.t", 30)
    await engine.evaluate()
    assert len(actions) == 1

    # Drops below then above again -> fires once more
    await store.set_state("sensor.t", 10)
    await engine.evaluate()
    await store.set_state("sensor.t", 25)
    await engine.evaluate()
    assert len(actions) == 2


async def test_switch_condition():
    store = StateStore()
    store.add(Entity(entity_id="switch.lock", name="Lock", domain="switch", state="off"))
    actions = []

    async def execute(action, rule, reason):
        actions.append(action.entity)

    rule = RuleConfig(
        id="r2",
        switch=[SwitchStateCondition(entity="switch.lock", state="on")],
        actions=[ActionConfig(entity="switch.lock", state="off")],
    )
    engine = RuleEngine(rule, store, execute_action=execute)
    await engine.evaluate()
    assert actions == []

    await store.set_state("switch.lock", "on")
    await engine.evaluate()
    assert actions == ["switch.lock"]


async def test_weather_condition():
    store = StateStore()
    store.add(
        Entity(
            entity_id="sensor.weather_condition",
            name="Weather",
            domain="sensor",
            state="rain",
            available=True,
        )
    )
    actions = []

    async def execute(action, rule, reason):
        actions.append(action)

    rule = RuleConfig(
        id="r3",
        weather=[WeatherCondition(entity="sensor.weather_condition", equals="rain")],
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    engine = RuleEngine(rule, store, execute_action=execute)
    await engine.evaluate()
    assert len(actions) == 1


def test_time_condition_daily_at():
    from datetime import datetime, timezone

    from app.rules import _check_time_at

    t = TimeCondition(at="08:00")
    # 08:00 local matches
    match = (
        datetime.now(timezone.utc).astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    )
    assert _check_time_at(t, match) is True
    # different minute does not
    other = match.replace(minute=1)
    assert _check_time_at(t, other) is False


def test_time_condition_every():
    from app.rules import _check_time_every

    t = TimeCondition(every="1h")
    import time as _time
    # A timestamp exactly on an hour boundary matches
    boundary = int(_time.time() // 3600) * 3600
    assert _check_time_every(t, boundary) is True
    # Mid-hour does not
    mid = boundary + 1800
    assert _check_time_every(t, mid) is False


def test_interval_timer_returns_seconds_until_next_boundary(monkeypatch):
    from datetime import datetime, timezone

    import app.rules as rules_mod

    now = datetime(2026, 12, 14, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(rules_mod, "_utcnow", lambda: now)
    rule = RuleConfig(
        id="interval",
        time=TimeCondition(every="1h"),
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    engine = RuleEngine(rule, StateStore(), execute_action=lambda action, rule, reason: None)
    assert engine._seconds_until_next_time() == 1800


async def test_pure_interval_rule_fires_at_each_boundary(monkeypatch):
    from datetime import datetime, timezone

    import app.rules as rules_mod

    store = StateStore()
    store.add(Entity(entity_id="switch.a", name="A", domain="switch", state="off"))
    fires = []

    async def execute(action, rule, reason):
        fires.append(action)

    rule = RuleConfig(
        id="tick",
        time=TimeCondition(every="1h"),
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    engine = RuleEngine(rule, store, execute_action=execute)

    # Make _utcnow() return an exact hour boundary so the time condition holds.
    boundary = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    monkeypatch.setattr(rules_mod, "_utcnow", lambda: boundary)

    # Two consecutive boundary evaluations: a pure interval rule fires each time.
    await engine.evaluate(reason="time")
    assert len(fires) == 1

    engine._fired = False  # what _run does after a pure-interval boundary
    await engine.evaluate(reason="time")
    assert len(fires) == 2


async def test_pure_daily_at_rule_refires_each_day(monkeypatch):
    from datetime import datetime, timedelta, timezone

    import app.rules as rules_mod

    store = StateStore()
    store.add(Entity(entity_id="switch.a", name="A", domain="switch", state="off"))
    fires = []

    async def execute(action, rule, reason):
        fires.append(action)

    rule = RuleConfig(
        id="daily",
        time=TimeCondition(at="17:00"),
        actions=[ActionConfig(entity="switch.a", state="off")],
    )
    engine = RuleEngine(rule, store, execute_action=execute)

    # Day 1: 17:00 local -> fires, and _run re-arms the latch.
    day1 = datetime.now(timezone.utc).astimezone().replace(
        hour=17, minute=0, second=0, microsecond=0
    )
    monkeypatch.setattr(rules_mod, "_utcnow", lambda: day1)
    await engine.evaluate(reason="time")
    assert len(fires) == 1
    engine._rearm_after_time_fire("time")
    assert engine._fired is False

    # Day 2: 17:00 local again -> fires a second time.
    day2 = (day1 + timedelta(days=1)).replace(second=0, microsecond=0)
    monkeypatch.setattr(rules_mod, "_utcnow", lambda: day2)
    await engine.evaluate(reason="time")
    assert len(fires) == 2

    # A rule combining time with an entity condition keeps fire-on-change
    # semantics and must NOT be re-armed.
    store.add(Entity(entity_id="sensor.t", name="T", domain="sensor", state=25))
    combined = RuleEngine(
        RuleConfig(
            id="combined",
            time=TimeCondition(at="17:00"),
            numeric=[NumericCondition(entity="sensor.t", above=20)],
            actions=[ActionConfig(entity="switch.a", state="off")],
        ),
        store,
        execute_action=execute,
    )
    await combined.evaluate(reason="time")
    assert len(fires) == 3
    combined._rearm_after_time_fire("time")
    assert combined._fired is True  # latch kept: holds stays true all afternoon


def test_app_config_rejects_unknown_rule_entity():
    raw = {
        "server": {"api_token": "x"},
        "modbus": [
            {
                "name": "d",
                "host": "127.0.0.1",
                "switches": [{"id": "a", "address": 1}],
            }
        ],
        "rules": [
            {
                "id": "r",
                "numeric": [{"entity": "sensor.nope", "above": 10}],
                "actions": [{"entity": "switch.a", "state": "on"}],
            }
        ],
    }
    with pytest.raises(ValueError, match="unknown entity"):
        AppConfig.model_validate(raw)


def test_app_config_duplicate_rule_ids_rejected():
    raw = {
        "server": {"api_token": "x"},
        "modbus": [
            {
                "name": "d",
                "host": "127.0.0.1",
                "switches": [{"id": "a", "address": 1}],
            }
        ],
        "rules": [
            {
                "id": "dup",
                "numeric": [{"entity": "switch.a", "above": 1}],
                "actions": [{"entity": "switch.a", "state": "on"}],
            },
            {
                "id": "dup",
                "numeric": [{"entity": "switch.a", "below": 5}],
                "actions": [{"entity": "switch.a", "state": "off"}],
            },
        ],
    }
    with pytest.raises(ValueError, match="rule ids must be unique"):
        AppConfig.model_validate(raw)


async def test_evaluate_conditions_with_overrides():
    from app.rules import evaluate_conditions

    store = StateStore()
    store.add(Entity(entity_id="sensor.t", name="T", domain="sensor", state=10))
    store.add(Entity(entity_id="switch.a", name="A", domain="switch", state="off"))

    rule = RuleConfig(
        id="r",
        match="all",
        numeric=[NumericCondition(entity="sensor.t", above=20)],
        switch=[SwitchStateCondition(entity="switch.a", state="on")],
        actions=[ActionConfig(entity="switch.a", state="on")],
    )

    # Live values: sensor 10, switch off -> both fail
    results, holds = evaluate_conditions(rule, store)
    assert holds is False
    assert [result.passed for result in results] == [False, False]

    # Override both -> hold
    results, holds = evaluate_conditions(
        rule, store, overrides={"sensor.t": 25, "switch.a": "on"}
    )
    assert holds is True
    assert [result.passed for result in results] == [True, True]
    assert results[0].overridden is True
    assert results[0].current == 10  # live value untouched

    # match=any: only one condition passing is enough
    rule_any = rule.model_copy(update={"match": "any"})
    results, holds = evaluate_conditions(rule_any, store, overrides={"sensor.t": 25})
    assert holds is True


async def test_evaluate_conditions_weather_and_time():
    from datetime import datetime, timezone

    from app.rules import evaluate_conditions

    store = StateStore()
    store.add(
        Entity(
            entity_id="sensor.weather_condition",
            name="W",
            domain="sensor",
            state="rain",
            available=True,
        )
    )

    rule = RuleConfig(
        id="r",
        time=TimeCondition(at="08:00"),
        weather=[WeatherCondition(entity="sensor.weather_condition", equals="rain")],
        actions=[ActionConfig(entity="switch.a", state="on")],
    )
    # At a non-matching time the rule holds only if the weather condition passes
    # with match=any.
    rule_any = rule.model_copy(update={"match": "any"})
    now = datetime.now(timezone.utc)
    results, holds = evaluate_conditions(rule_any, store, now=now)
    assert holds is True
    assert any(result.type == "weather" and result.passed for result in results)
    assert any(result.type == "time" for result in results)
