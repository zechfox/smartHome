"""Rule creation and editing from an initially empty dashboard configuration."""

from __future__ import annotations

import pytest
from conftest import make_app
from fastapi.testclient import TestClient
from test_api import wait_for_state

from app.config import load_config


def rule_payload(**updates):
    return {
        "id": "first",
        "name": "First automation",
        "enabled": False,
        "numeric": [{"entity": "sensor.warning", "above": 25}],
        "actions": [{"entity": "switch.lock", "state": "on"}],
        **updates,
    }


def test_create_first_rule_evaluate_delete_and_recreate(client, config, devices, auth_headers):
    assert client.get("/api/rules", headers=auth_headers).json() == []
    system = client.app.state.system
    response = client.post("/api/rules", json=rule_payload(), headers=auth_headers)
    assert response.status_code == 201
    assert response.json()["id"] == "first"
    assert response.json()["enabled"] is False
    assert system.store.subscriber_count == 1
    assert load_config(config._source_path).rules[0].id == "first"

    dry_run = client.post(
        "/api/playground/rules/first",
        json={"overrides": {"sensor.warning": 30}},
        headers=auth_headers,
    ).json()
    assert dry_run["holds"] is True
    assert dry_run["would_fire"] is False  # saved disabled for testing
    assert dry_run["conditions"][0]["current"] == 0
    assert devices[0].writes == []

    response = client.delete("/api/rules/first", headers=auth_headers)
    assert response.status_code == 204
    assert response.content == b""
    assert client.get("/api/rules", headers=auth_headers).json() == []
    assert load_config(config._source_path).rules == []
    assert system.store.subscriber_count == 0
    assert client.delete("/api/rules/first", headers=auth_headers).status_code == 404
    assert client.patch(
        "/api/rules/first", json={"enabled": True}, headers=auth_headers
    ).status_code == 404
    assert client.post("/api/rules", json=rule_payload(), headers=auth_headers).status_code == 201


def test_edit_conditions_and_actions_then_enable_without_restart(
    client, config, devices, auth_headers
):
    client.post("/api/rules", json=rule_payload(), headers=auth_headers)
    response = client.patch(
        "/api/rules/first",
        json={
            "name": "Fan follows lock",
            "numeric": [],
            "switch": [{"entity": "switch.lock", "state": "on"}],
            "actions": [{"entity": "switch.fan", "state": "on"}],
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["numeric"] == []
    assert load_config(config._source_path).rules[0].switch[0].entity == "switch.lock"
    client.patch("/api/rules/first", json={"enabled": True}, headers=auth_headers)
    client.post("/api/entities/switch.lock/set", json={"state": "on"}, headers=auth_headers)
    wait_for_state(client, auth_headers, "switch.fan", "on")
    assert devices[0].registers[1] == 1
    assert client.get("/api/rules", headers=auth_headers).json()[0]["state"]["fired"] is True

    # Deleting the rule stops later state changes from controlling the fan.
    client.delete("/api/rules/first", headers=auth_headers)
    client.post("/api/entities/switch.fan/set", json={"state": "off"}, headers=auth_headers)
    client.post("/api/entities/switch.lock/set", json={"state": "off"}, headers=auth_headers)
    client.post("/api/entities/switch.lock/set", json={"state": "on"}, headers=auth_headers)
    assert devices[0].registers[1] == 0


def test_edit_all_condition_types_and_persist_for_restart(config, devices, auth_headers):
    app = make_app(config, devices)
    with TestClient(app) as client:
        client.post("/api/rules", json=rule_payload(), headers=auth_headers)
        changes = {
            "match": "any",
            "time": {"at": "08:00", "days": [0, 1, 2, 3, 4]},
            "numeric": [{"entity": "sensor.warning", "below": 10}],
            "switch": [{"entity": "switch.fan", "state": "off"}],
            "weather": [{"entity": "sensor.weather_condition", "equals": "rain"}],
            "actions": [{"entity": "switch.lock", "state": "on", "duration": 5}],
        }
        response = client.patch("/api/rules/first", json=changes, headers=auth_headers)
        assert response.status_code == 200
        result = client.post(
            "/api/playground/rules/first",
            json={"now": "2026-12-14T08:00", "overrides": {"sensor.weather_condition": "rain"}},
            headers=auth_headers,
        ).json()
        assert result["holds"] is True
        assert [condition["type"] for condition in result["conditions"]] == [
            "time", "numeric", "switch", "weather"
        ]
    reloaded = load_config(config._source_path)
    with TestClient(make_app(reloaded, [])) as client:
        saved = client.get("/api/rules", headers=auth_headers).json()[0]
        assert saved["time"] == changes["time"] | {"every": None}
        assert saved["actions"][0]["duration"] == 5
        assert saved["match"] == "any"


def test_edit_does_not_refire_unrelated_or_renamed_rule(client, devices, auth_headers):
    payload = rule_payload(enabled=True, numeric=[{"entity": "sensor.warning", "above": -1}])
    assert client.post("/api/rules", json=payload, headers=auth_headers).status_code == 201
    assert devices[0].writes == [("coil", 2, 1)]
    client.post("/api/rules", json=rule_payload(id="other"), headers=auth_headers)
    client.patch("/api/rules/other", json={"time": {"every": "1h"}}, headers=auth_headers)
    renamed = client.patch("/api/rules/first", json={"name": "Renamed"}, headers=auth_headers)
    assert renamed.json()["state"]["fired"] is True
    assert devices[0].writes == [("coil", 2, 1)]


@pytest.mark.parametrize("changes", [
    {"id": ""},
    {"numeric": []},
    {"actions": []},
    {"numeric": [{"entity": "sensor.nope", "above": 1}]},
    {"actions": [{"entity": "switch.nope", "state": "on"}]},
    {"actions": [{"entity": "sensor.warning", "state": "on"}]},
    {"time": {"every": "garbage"}},
    {"time": {"every": "0s"}},
    {"time": {"every": "-1h"}},
    {"time": {"every": "inf"}},
    {"time": {"every": "nan"}},
    {"bogus": True},
])
def test_invalid_create_leaves_config_and_runtime_untouched(client, config, auth_headers, changes):
    before = config._source_path.read_text()
    response = client.post("/api/rules", json=rule_payload(**changes), headers=auth_headers)
    assert response.status_code == 422
    assert client.get("/api/rules", headers=auth_headers).json() == []
    assert config._source_path.read_text() == before
    assert client.app.state.system.store.subscriber_count == 0


def test_duplicate_and_invalid_edits_leave_saved_rule_untouched(client, config, auth_headers):
    created = client.post("/api/rules", json=rule_payload(), headers=auth_headers).json()
    before = config._source_path.read_text()
    assert client.post("/api/rules", json=rule_payload(), headers=auth_headers).status_code == 422
    for changes in [
        {}, {"numeric": []}, {"id": "new-id"},
        {"numeric": [{"entity": "sensor.nope", "above": 1}]},
        {"actions": [{"entity": "sensor.warning", "state": "on"}]},
    ]:
        response = client.patch("/api/rules/first", json=changes, headers=auth_headers)
        assert response.status_code == 422
    assert client.get("/api/rules", headers=auth_headers).json() == [created]
    assert config._source_path.read_text() == before


def test_rule_management_requires_authentication(client):
    assert client.post("/api/rules", json=rule_payload()).status_code == 401
    assert client.patch("/api/rules/first", json={"enabled": True}).status_code == 401
    assert client.delete("/api/rules/first").status_code == 401


def test_failed_save_does_not_change_rules(client, config, auth_headers, monkeypatch):
    created = client.post("/api/rules", json=rule_payload(), headers=auth_headers).json()

    def fail_save(_config):
        raise OSError("disk full")

    monkeypatch.setattr("app.system.save_config", fail_save)
    with pytest.raises(OSError, match="disk full"):
        client.patch("/api/rules/first", json={"enabled": True}, headers=auth_headers)
    with pytest.raises(OSError, match="disk full"):
        client.delete("/api/rules/first", headers=auth_headers)
    with pytest.raises(OSError, match="disk full"):
        client.post("/api/rules", json=rule_payload(id="other"), headers=auth_headers)
    assert client.get("/api/rules", headers=auth_headers).json() == [created]
    assert [rule.id for rule in config.rules] == ["first"]
