"""Draft editing and evaluation must never alter live automations or devices."""

from copy import deepcopy

import pytest
from conftest import make_app
from fastapi.testclient import TestClient

from app.config import ActionConfig, NumericCondition, RuleConfig


def test_edit_add_delete_and_change_relationship(config, devices, auth_headers):
    config.rules = [
        RuleConfig(
            id="fan",
            numeric=[NumericCondition(entity="sensor.warning", above=25)],
            actions=[ActionConfig(entity="switch.lock", state="on")],
        )
    ]
    app = make_app(config, devices)
    with TestClient(app) as client:
        original_rules = client.get("/api/rules", headers=auth_headers).json()
        original_config = config.model_dump()
        original_file = config._source_path.read_bytes()
        original_states = {
            entity.entity_id: deepcopy(entity.state) for entity in app.state.system.store.all()
        }
        draft = {
            key: deepcopy(original_rules[0][key])
            for key in ("match", "time", "numeric", "switch", "weather")
        }
        actions = deepcopy(original_rules[0]["actions"])

        def evaluate(overrides=None):
            response = client.post(
                "/api/playground/evaluate",
                json={"conditions": draft, "overrides": overrides or {}, "actions": actions},
                headers=auth_headers,
            )
            assert response.status_code == 200, response.text
            return response.json()

        result = evaluate()
        assert result["holds"] is False
        assert result["actions"][0]["would_run"] is False
        # Change the threshold so the existing live reading passes.
        draft["numeric"][0]["above"] = -1
        result = evaluate()
        assert result["holds"] is True
        assert result["actions"][0]["would_run"] is True
        # Edit, add, and delete actions as well as conditions.
        actions[0]["duration"] = 2.5
        actions.append({"entity": "switch.fan", "state": "off"})
        result = evaluate()
        assert result["actions"][0]["effective_duration"] == 2.5
        assert result["actions"][1]["state"] == "off"
        assert all(action["would_run"] for action in result["actions"])
        del actions[0]
        assert len(evaluate()["actions"]) == 1

        # Add another condition. AND fails; OR passes with the very same readings.
        draft["switch"].append({"entity": "switch.lock", "state": "on"})
        result = evaluate()
        assert result["holds"] is False
        assert [cond["passed"] for cond in result["conditions"]] == [True, False]
        assert result["actions"][0]["would_run"] is False
        draft["match"] = "any"
        assert evaluate()["holds"] is True

        # Delete the first condition, then simulate a passing switch state.
        draft["numeric"].clear()
        assert evaluate()["holds"] is False
        result = evaluate({"switch.lock": "on"})
        assert result["holds"] is True
        assert len(result["conditions"]) == 1
        assert result["conditions"][0]["current"] == "off"
        assert result["conditions"][0]["used"] == "on"
        assert "would_fire" not in result  # draft verdict is independent of live runtime state
        assert result["actions"][0]["entity"] == "switch.fan"
        assert result["actions"][0]["would_run"] is True

        assert client.get("/api/rules", headers=auth_headers).json() == original_rules
        assert config.model_dump() == original_config
        assert config._source_path.read_bytes() == original_file
        assert {
            entity.entity_id: entity.state for entity in app.state.system.store.all()
        } == original_states
        assert all(not device.writes for device in devices)


def test_draft_without_configured_rules(client, auth_headers, devices):
    assert client.get("/api/rules", headers=auth_headers).json() == []
    response = client.post(
        "/api/playground/evaluate",
        json={
            "conditions": {
                "numeric": [{"entity": "sensor.warning", "above": 10, "below": 30}],
                "weather": [{"entity": "sensor.weather_condition", "equals": "rain"}],
            },
            "overrides": {"sensor.warning": 20, "sensor.weather_condition": "rain"},
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    result = response.json()
    assert result["holds"] is True
    assert result["match"] == "all"
    assert [cond["overridden"] for cond in result["conditions"]] == [True, True]
    assert result["conditions"][1]["available"] is False
    assert result["actions"] == []
    assert all(not device.writes for device in devices)


@pytest.mark.parametrize("value", [None, "NaN", "inf", "-inf", "not a number"])
def test_invalid_simulated_readings_do_not_pass(client, auth_headers, value):
    response = client.post(
        "/api/playground/evaluate",
        json={
            "conditions": {
                "match": "any",
                "numeric": [{"entity": "sensor.warning", "above": -10}],
                "weather": [{"entity": "sensor.weather_condition", "equals": "None"}],
            },
            "overrides": {"sensor.warning": value},
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    result = response.json()
    assert result["holds"] is False
    assert all(not cond["passed"] for cond in result["conditions"])


@pytest.mark.parametrize(
    ("condition", "now", "holds"),
    [
        ({"at": "08:00", "days": [0]}, "2026-12-14T08:00:00", True),
        ({"at": "08:00", "days": [0]}, "2026-12-15T08:00:00", False),
        ({"at": "09:00"}, "08:00", False),
        ({"every": "90s"}, "2026-12-14T08:00:00Z", True),
        ({"every": "90s"}, "2026-12-14T08:00:01Z", False),
    ],
)
def test_draft_time(client, auth_headers, condition, now, holds):
    response = client.post(
        "/api/playground/evaluate",
        json={"conditions": {"time": condition}, "now": now},
        headers=auth_headers,
    )
    assert response.status_code == 200
    result = response.json()
    assert result["holds"] is holds
    assert result["now"] is not None
    assert result["conditions"][0]["overridden"] is True


@pytest.mark.parametrize(
    "conditions",
    [
        {},
        {"match": "xor", "switch": [{"entity": "switch.lock", "state": "off"}]},
        {"numeric": [{"entity": "sensor.warning"}]},
        {"numeric": [{"entity": "", "above": 1}]},
        {"numeric": [{"entity": "sensor.warning", "above": "NaN"}]},
        {"numeric": [{"entity": "sensor.warning", "equals": "NaN"}]},
        {"numeric": [{"entity": "sensor.warning", "equals": 0, "above": -1}]},
        {"numeric": [{"entity": "sensor.warning", "above": 20, "below": 10}]},
        {"switch": [{"entity": "switch.lock", "state": "invalid"}]},
        {"weather": [{"entity": "sensor.weather_condition", "equals": "rain", "above": 1}]},
        {"time": {"at": "25:00"}},
        {"time": {"at": "08:00", "days": [7]}},
        {"time": {"every": "0s"}},
        {"time": {"every": "-1h"}},
        {"time": {"every": "inf"}},
        {"time": {"every": "NaN"}},
        {"time": {"every": "bad"}},
        {"time": {"every": ""}},
        {"time": {"at": "08:00"}, "actions": [{"entity": "switch.lock", "state": "on"}]},
    ],
)
def test_invalid_draft_rejected(client, auth_headers, conditions, devices):
    response = client.post(
        "/api/playground/evaluate", json={"conditions": conditions}, headers=auth_headers
    )
    assert response.status_code == 422
    assert response.json()["detail"]
    assert all(not device.writes for device in devices)


def test_numeric_enum_metadata_and_equality(config, devices, auth_headers):
    config.modbus[0].sensors[0].options = {0: "Standby", 3: "Boost"}
    with TestClient(make_app(config, devices)) as client:
        entity = client.get("/api/entities/sensor.warning", headers=auth_headers).json()
        assert entity["attributes"]["options"] == [
            {"value": 0, "label": "Standby"}, {"value": 3, "label": "Boost"},
        ]
        assert entity["state"] == 0  # labels must not replace raw readings
        for target, value, holds in [(0, "0", True), (3, "0", False), (3, "3", True)]:
            response = client.post(
                "/api/playground/evaluate",
                json={
                    "conditions": {"numeric": [{"entity": "sensor.warning", "equals": target}]},
                    "overrides": {"sensor.warning": value},
                    "actions": [{"entity": "switch.lock", "state": "on"}],
                },
                headers=auth_headers,
            )
            assert response.status_code == 200
            result = response.json()
            assert result["holds"] is holds
            assert result["conditions"][0]["operator"] == f"= {target}"
            assert result["conditions"][0]["current"] == 0
            assert result["actions"][0]["would_run"] is holds
        assert all(not device.writes for device in devices)


def test_draft_request_validation_and_auth(client, auth_headers, devices):
    body = {"conditions": {"switch": [{"entity": "switch.lock", "state": "off"}]}}
    assert client.post("/api/playground/evaluate", json=body).status_code == 401
    for extra in ({"now": "invalid"}, {"execute": True}, {"enabled": True}):
        response = client.post(
            "/api/playground/evaluate", json={**body, **extra}, headers=auth_headers
        )
        assert response.status_code == 422
    assert all(not device.writes for device in devices)


@pytest.mark.parametrize("value", [5, 0])
def test_action_preview_uses_simulation_without_changing_target(
    client, auth_headers, devices, value
):
    response = client.post(
        "/api/playground/evaluate",
        json={
            "conditions": {"numeric": [{"entity": "sensor.warning", "above": 1}]},
            "overrides": {"sensor.warning": value},
            "actions": [{"entity": "switch.lock", "state": "on", "duration": 1.5}],
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    result = response.json()
    assert result["holds"] is (value > 1)
    assert result["actions"] == [{
        "entity": "switch.lock", "name": "Lock", "state": "on", "duration": 1.5,
        "effective_duration": 1.5, "current": "off", "available": True,
        "would_run": value > 1,
    }]
    assert client.app.state.system.store.get("switch.lock").state == "off"
    assert client.app.state.system.store.get("sensor.warning").state == 0
    assert client.app.state.system.switches["switch.lock"]._off_task is None
    assert all(not device.writes for device in devices)


def test_action_preview_default_pulse_and_off(config, devices, auth_headers):
    config.modbus[0].switches[0].pulse_duration = 10
    with TestClient(make_app(config, devices)) as client:
        response = client.post(
            "/api/playground/evaluate",
            json={
                "conditions": {"switch": [{"entity": "switch.lock", "state": "off"}]},
                "actions": [
                    {"entity": "switch.lock", "state": "on"},
                    {"entity": "switch.lock", "state": "on", "duration": 2},
                    {"entity": "switch.lock", "state": "off"},
                ],
            },
            headers=auth_headers,
        )
        assert response.status_code == 200
        actions = response.json()["actions"]
        assert [action["effective_duration"] for action in actions] == [10, 2, None]
        assert [action["duration"] for action in actions] == [None, 2, None]
        assert all(action["would_run"] for action in actions)
        assert all(not device.writes for device in devices)


def test_action_preview_reports_unavailable_target(client, auth_headers):
    # A disconnected switch is still a valid draft target; preview its availability.
    client.app.state.system.store.get("switch.lock").available = False
    response = client.post(
        "/api/playground/evaluate",
        json={
            "conditions": {"numeric": [{"entity": "sensor.warning", "below": 1}]},
            "actions": [{"entity": "switch.lock", "state": "on"}],
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    action = response.json()["actions"][0]
    assert action["available"] is False
    assert action["current"] is None
    assert action["would_run"] is True


@pytest.mark.parametrize("action", [
    {"entity": "", "state": "on"},
    {"entity": "switch.missing", "state": "on"},
    {"entity": "sensor.warning", "state": "on"},
    {"entity": "switch.lock", "state": "invalid"},
    {"entity": "switch.lock", "state": "off", "duration": 1},
    {"entity": "switch.lock", "state": "on", "duration": 0},
    {"entity": "switch.lock", "state": "on", "duration": -1},
    {"entity": "switch.lock", "state": "on", "duration": "inf"},
    {"entity": "switch.lock", "state": "on", "duration": "NaN"},
    {"entity": "switch.lock", "state": "on", "execute": True},
])
def test_invalid_action_rejected_even_when_conditions_fail(client, auth_headers, devices, action):
    response = client.post(
        "/api/playground/evaluate",
        json={
            "conditions": {"numeric": [{"entity": "sensor.warning", "above": 1}]},
            "actions": [action],
        },
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"]
    assert all(not device.writes for device in devices)
