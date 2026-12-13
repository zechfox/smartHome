"""Verified drafts become persistent, disabled automations until explicitly enabled."""

from copy import deepcopy
from unittest.mock import patch

import pytest
from conftest import make_app
from fastapi.testclient import TestClient

from app.config import ActionConfig, NumericCondition, RuleConfig, load_config


def verify(client, headers, *, conditions=None, actions=None, **simulation):
    draft = {
        "conditions": conditions or {"numeric": [{"entity": "sensor.warning", "above": 25}]},
        "actions": actions or [{"entity": "switch.lock", "state": "on"}],
    }
    response = client.post(
        "/api/playground/evaluate", json={**draft, **simulation}, headers=headers
    )
    assert response.status_code == 200, response.text
    return {
        **draft, "name": "Saved rule", "verification_token": response.json()["verification_token"]
    }


@pytest.mark.parametrize("has_existing", [False, True])
def test_save_persists_disabled_without_restarting_rules(
    config, devices, auth_headers, has_existing
):
    if has_existing:
        config.rules = [RuleConfig(
            id="existing",
            numeric=[NumericCondition(entity="sensor.warning", below=1)],
            actions=[ActionConfig(entity="switch.fan", state="on")],
        )]
    with TestClient(make_app(config, devices)) as client:
        system = client.app.state.system
        before = system.list_rules()
        writes = [list(device.writes) for device in devices]
        engine = system.rules.engines[0] if has_existing else None
        body = verify(
            client, auth_headers,
            conditions={
                "match": "any", "time": {"at": "08:00", "days": [0]},
                "numeric": [{"entity": "sensor.warning", "equals": 0}],
                "switch": [{"entity": "switch.lock", "state": "off"}],
            },
            actions=[{"entity": "switch.lock", "state": "on", "duration": 2}],
            overrides={"sensor.warning": 30}, now="2030-01-01T08:00",
        )
        body["name"] = "  Morning automation  "
        response = client.post("/api/rules", json=body, headers=auth_headers)
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["name"] == "Morning automation"
        assert saved["enabled"] is False
        assert saved["time"]["days"] == [0]
        assert saved["numeric"][0]["equals"] == 0
        assert saved["match"] == "any"
        assert saved["actions"][0]["duration"] == 2
        assert system.list_rules()[:-1] == before
        if has_existing:
            assert system.rules.engines[0] is engine
        assert [device.writes for device in devices] == writes
        assert system.rules.engines[-1]._timer_task is not None
        assert system.store.subscriber_count == 1
        assert system.switches["switch.lock"]._off_task is None
        persisted = load_config(config._source_path)
        rule = persisted.rules[-1]
        assert rule.enabled is False
        assert rule.id == saved["id"]
        assert rule.numeric[0].equals == 0
        text = config._source_path.read_text()
        assert "overrides" not in text and "2030-01-01" not in text
        assert "verification_token" not in text

        # A repeated request returns the same saved automation, never a duplicate.
        again = client.post("/api/rules", json=body, headers=auth_headers)
        assert again.status_code == 200
        assert again.json()["id"] == saved["id"]
        assert len(system.config.rules) == len(before) + 1
        body["name"] = "Another name"
        assert client.post("/api/rules", json=body, headers=auth_headers).status_code == 409

    with TestClient(make_app(persisted, [])) as restarted:
        rules = restarted.get("/api/rules", headers=auth_headers).json()
        assert rules[-1]["id"] == saved["id"]
        assert rules[-1]["enabled"] is False


def test_saved_automation_uses_live_state_only_after_enable(client, config, devices, auth_headers):
    body = verify(client, auth_headers, overrides={"sensor.warning": 30})
    saved = client.post("/api/rules", json=body, headers=auth_headers).json()
    assert devices[0].writes == []
    assert client.app.state.system.store.get("sensor.warning").state == 0
    # Enabling evaluates the actual reading (0), not the simulated 30.
    response = client.patch(
        f'/api/rules/{saved["id"]}', json={"enabled": True}, headers=auth_headers
    )
    assert response.status_code == 200
    system = client.app.state.system
    assert devices[0].writes == []
    # A live reading change fires the newly registered automation without a restart.
    async def change_sensor():
        import asyncio

        await system.store.set_state("sensor.warning", 30, available=True)
        async def wait_for_switch():
            while system.store.get("switch.lock").state != "on":
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait_for_switch(), timeout=2)

    client.portal.call(change_sensor)
    assert devices[0].writes == [("coil", 2, 1)]
    assert load_config(config._source_path).rules[-1].enabled is True
    # Retrying the original save cannot disable an already enabled automation.
    retry = client.post("/api/rules", json=body, headers=auth_headers)
    assert retry.status_code == 200
    assert retry.json()["enabled"] is True


@pytest.mark.parametrize("change", [
    "conditions", "actions", "token", "unicode", "missing", "enabled", "now", "overrides", "name",
])
def test_save_requires_verified_draft(client, config, devices, auth_headers, change):
    body = verify(client, auth_headers)
    before = config._source_path.read_bytes()
    if change == "conditions":
        body["conditions"]["numeric"][0]["above"] = 10
    elif change == "actions":
        body["actions"][0]["state"] = "off"
    elif change == "token":
        body["verification_token"] = "unverified"
    elif change == "unicode":
        body["verification_token"] = "a" * 32 + "." + "é" * 64
    elif change == "missing":
        del body["verification_token"]
    elif change == "name":
        body["name"] = "  "
    else:
        body[change] = {"enabled": True, "now": "08:00", "overrides": {}}[change]
    assert client.post("/api/rules", json=body, headers=auth_headers).status_code == 422
    assert config._source_path.read_bytes() == before
    assert config.rules == []
    assert devices[0].writes == []


def test_save_requires_actions_and_auth(client, auth_headers):
    body = verify(client, auth_headers)
    assert client.post("/api/rules", json=body).status_code == 401
    body["actions"] = []
    assert client.post("/api/rules", json=body, headers=auth_headers).status_code == 422
    response = client.post("/api/playground/evaluate", headers=auth_headers, json={
        "conditions": body["conditions"],
    })
    assert response.status_code == 200
    assert response.json()["verification_token"] is None


def test_save_revalidates_entity_references(client, config, auth_headers):
    body = verify(client, auth_headers, conditions={
        "numeric": [{"entity": "sensor.missing", "above": 1}],
    }, overrides={"sensor.missing": 5})
    response = client.post("/api/rules", json=body, headers=auth_headers)
    assert response.status_code == 422
    assert "configured sensor" in response.json()["detail"]
    assert config.rules == []


def test_save_failure_keeps_disk_and_runtime_unchanged(client, config, auth_headers):
    body = verify(client, auth_headers)
    before = config._source_path.read_bytes()
    with patch("app.system.save_config", side_effect=OSError("disk full")):
        response = client.post("/api/rules", json=body, headers=auth_headers)
    assert response.status_code == 500
    assert "try again" in response.json()["detail"]
    assert config.rules == []
    assert client.app.state.system.rules is None
    assert config._source_path.read_bytes() == before
    assert client.post("/api/rules", json=body, headers=auth_headers).status_code == 200


def test_verification_expires_after_restart(config, devices, auth_headers):
    with TestClient(make_app(config, devices)) as client:
        body = verify(client, auth_headers)
    with TestClient(make_app(config, devices)) as client:
        response = client.post("/api/rules", json=body, headers=auth_headers)
        assert response.status_code == 422
        assert "Evaluate" in response.json()["detail"]
        assert config.rules == []


def test_interval_rule_registers_running_timer(client, auth_headers):
    body = verify(client, auth_headers, conditions={"time": {"every": "1h"}})
    saved = client.post("/api/rules", json=body, headers=auth_headers)
    assert saved.status_code == 200
    engine = client.app.state.system.rules.engines[-1]
    assert 0 < engine._seconds_until_next_time() <= 3600
    assert not engine._timer_task.done()


def test_failed_enable_does_not_change_runtime(client, config, auth_headers):
    body = verify(client, auth_headers)
    saved = client.post("/api/rules", json=body, headers=auth_headers).json()
    before = deepcopy(config.model_dump())
    with patch("app.system.save_config", side_effect=OSError("disk full")), pytest.raises(OSError):
        client.patch(f'/api/rules/{saved["id"]}', json={"enabled": True}, headers=auth_headers)
    assert config.model_dump() == before
    assert client.app.state.system.rules.engines[-1].enabled is False
