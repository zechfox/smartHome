"""Device action history through the API, automation engine and pulse timers."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

import pytest
from conftest import TOKEN, FakeModbusDevice, make_app
from fastapi.testclient import TestClient

from app.config import ActionConfig, NumericCondition, RuleConfig
from app.history import ActionTrigger
from app.main import create_app


def history(client, headers, **filters):
    response = client.get("/api/actions", params=filters, headers=headers)
    assert response.status_code == 200
    return response.json()


def wait_for_actions(client, headers, count, **filters):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        entries = history(client, headers, **filters)
        if len(entries) >= count:
            return entries
        time.sleep(0.01)
    raise AssertionError(f"expected {count} actions, got {entries}")


def test_action_history_requires_authentication(client):
    assert client.get("/api/actions").status_code == 401
    assert client.get("/api/actions", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_records_repeated_commands_and_verified_results(client, auth_headers):
    assert history(client, auth_headers) == []  # startup reads are not actions
    for entity_id in ("switch.lock", "switch.lock", "switch.fan"):
        assert client.post(
            f"/api/entities/{entity_id}/set", json={"state": "on"}, headers=auth_headers
        ).status_code == 200

    fan, repeated, first = history(client, auth_headers)
    assert [fan["id"], repeated["id"], first["id"]] == [3, 2, 1]
    assert first["name"] == "Lock"
    assert first["device"] == "test_device"
    assert first["entity_id"] == "switch.lock"
    assert first["previous_state"] == "off"
    assert first["state"] == first["requested_state"] == "on"
    assert first["result"] == "success"
    assert first["error"] is None
    assert first["verified"] is False
    assert first["trigger"] == {"source": "api"}
    assert repeated["previous_state"] == repeated["state"] == "on"
    assert fan["verified"] is True
    for entry in (fan, repeated, first):
        started = datetime.fromisoformat(entry["timestamp"])
        completed = datetime.fromisoformat(entry["completed_at"])
        assert started.utcoffset().total_seconds() == 0
        assert completed >= started
        assert entry["elapsed_ms"] >= 0


def test_webpage_and_custom_api_sources(client, auth_headers):
    for source in ("webpage", "ios_shortcut"):
        response = client.post(
            "/api/entities/switch.lock/set",
            json={"state": "on", "source": source}, headers=auth_headers,
        )
        assert response.status_code == 200
        assert history(client, auth_headers)[0]["trigger"] == {"source": source}


@pytest.mark.parametrize("source", ["", "has spaces", "<script>", "a" * 65])
def test_invalid_source_does_not_execute_action(client, auth_headers, devices, source):
    assert client.post(
        "/api/entities/switch.lock/set",
        json={"state": "on", "source": source}, headers=auth_headers,
    ).status_code == 422
    assert devices[0].writes == []
    assert history(client, auth_headers) == []


def test_modbus_failure_records_error_and_device_state(client, auth_headers, devices):
    devices[0].fail = True
    assert client.post(
        "/api/entities/switch.lock/set", json={"state": "on"}, headers=auth_headers
    ).status_code == 502
    entry = history(client, auth_headers, result="error")[0]
    assert entry["requested_state"] == "on"
    assert entry["state"] == "off"
    assert entry["available"] is False
    assert entry["verified"] is False
    assert entry["error"] == "simulated failure"


def test_verification_mismatch_is_not_logged_as_success(config, auth_headers):
    class IgnoredWrites(FakeModbusDevice):
        async def write_register(self, address, value):
            pass

    with TestClient(create_app(config, device_factory=IgnoredWrites)) as client:
        response = client.post(
            "/api/entities/switch.fan/set", json={"state": "on"}, headers=auth_headers
        )
        assert response.status_code == 200
        assert response.json()["state"] == "off"
        entry = history(client, auth_headers)[0]
        assert entry["result"] == "error"
        assert entry["verified"] is True
        assert entry["state"] == "off"
        assert "requested on, read off" in entry["error"]


@pytest.mark.parametrize("configured", [False, True])
def test_pulse_auto_off_links_to_original_action(config, devices, auth_headers, configured):
    if configured:
        config.modbus[0].switches[0].pulse_duration = 0.03
    body = {"state": "on", "source": "webpage"}
    if not configured:
        body["duration"] = 0.03
    with TestClient(make_app(config, devices)) as client:
        assert client.post(
            "/api/entities/switch.lock/set", json=body, headers=auth_headers
        ).status_code == 200
        off, on = wait_for_actions(client, auth_headers, 2)
        assert on["duration"] == 0.03
        assert on["trigger"] == {"source": "webpage"}
        assert off["trigger"] == {
            "source": "auto_off", "parent_id": on["id"], "origin": "webpage",
        }
        assert off["requested_state"] == off["state"] == "off"
        assert off["result"] == "success"


def test_pulse_auto_off_failure_is_recorded(client, auth_headers, devices):
    client.post(
        "/api/entities/switch.lock/set",
        json={"state": "on", "duration": 0.05}, headers=auth_headers,
    )
    devices[0].fail = True
    off, on = wait_for_actions(client, auth_headers, 2)
    assert on["result"] == "success"
    assert off["result"] == "error"
    assert off["trigger"]["source"] == "auto_off"
    assert off["trigger"]["parent_id"] == on["id"]
    assert off["error"] == "simulated failure"


def test_shutdown_flush_is_persisted_with_original_trigger(config, devices, auth_headers):
    app = make_app(config, devices)
    with TestClient(app) as client:
        client.post(
            "/api/entities/switch.lock/set",
            json={"state": "on", "duration": 60, "source": "webpage"}, headers=auth_headers,
        )
    off, on = app.state.system.history.list()
    assert devices[0].coils[2] is False
    assert off["requested_state"] == "off"
    assert off["trigger"] == {
        "source": "shutdown", "parent_id": on["id"], "origin": "webpage",
    }
    with TestClient(make_app(config, devices)) as client:
        assert history(client, auth_headers) == [off, on]


def test_automation_records_rule_and_change_reason(config, devices, auth_headers):
    config.rules = [RuleConfig(
        id="auto_lock", name="Hot room",
        numeric=[NumericCondition(entity="sensor.warning", above=25)],
        actions=[ActionConfig(entity="switch.lock", state="on", duration=0.05)],
    )]
    app = make_app(config, devices)
    with TestClient(app) as client:
        # Playground evaluation must not execute or record commands.
        client.post(
            "/api/playground/rules/auto_lock",
            json={"overrides": {"sensor.warning": 30}}, headers=auth_headers,
        )
        assert history(client, auth_headers) == []
        devices[0].registers[15] = 30
        app.state.system.sensors["sensor.warning"].notify_change()
        off, on = wait_for_actions(client, auth_headers, 2)
        assert on["trigger"] == {
            "source": "automation", "rule_id": "auto_lock", "rule_name": "Hot room",
            "reason": "change:sensor.warning",
        }
        assert off["trigger"]["source"] == "auto_off"
        assert off["trigger"]["rule_id"] == "auto_lock"
        assert off["trigger"]["origin"] == "automation"
        assert off["trigger"]["parent_id"] == on["id"]


def test_automation_failure_does_not_hide_later_actions(config, devices, auth_headers):
    class FailingCoil(FakeModbusDevice):
        async def write_coil(self, address, value):
            from app.modbus.client import ModbusError

            raise ModbusError("coil rejected")

    config.rules = [RuleConfig(
        id="startup", numeric=[NumericCondition(entity="sensor.warning", below=25)],
        actions=[ActionConfig(entity="switch.lock", state="on"),
                 ActionConfig(entity="switch.fan", state="on")],
    )]
    with TestClient(create_app(config, device_factory=FailingCoil)) as client:
        fan, lock = history(client, auth_headers)
        assert lock["result"] == "error"
        assert lock["error"] == "coil rejected"
        assert fan["result"] == "success"
        assert lock["trigger"]["reason"] == fan["trigger"]["reason"] == "startup"
        assert fan["trigger"]["rule_id"] == "startup"


def test_history_filters_and_cursor_pagination(client, auth_headers):
    for entity_id, source in [
        ("switch.lock", "webpage"), ("switch.fan", "api"), ("switch.lock", "api"),
    ]:
        client.post(
            f"/api/entities/{entity_id}/set",
            json={"state": "on", "source": source}, headers=auth_headers,
        )
    newest = history(client, auth_headers, limit=1)[0]
    older = history(client, auth_headers, limit=1, before=newest["id"])[0]
    assert newest["id"] > older["id"]
    assert older["entity_id"] == "switch.fan"
    assert len(history(client, auth_headers, entity_id="switch.lock")) == 2
    assert len(history(client, auth_headers, device="test_device")) == 3
    assert len(history(client, auth_headers, result="success", source="api")) == 2
    assert len(history(client, auth_headers, source="webpage")) == 1
    assert history(client, auth_headers, device="unknown") == []
    assert history(client, auth_headers, result="error") == []


@pytest.mark.parametrize("query", [{"limit": 0}, {"limit": 501}, {"before": 0}, {"result": "no"}])
def test_history_rejects_invalid_query(client, auth_headers, query):
    assert client.get("/api/actions", params=query, headers=auth_headers).status_code == 422


def test_persistence_retention_and_truncated_line_recovery(config, devices, auth_headers):
    config.server.action_log_max_entries = 2
    config.server.action_log_path = "audit/actions.jsonl"
    app = make_app(config, devices)
    with TestClient(app) as client:
        for _ in range(7):
            client.post(
                "/api/entities/switch.lock/set", json={"state": "on"}, headers=auth_headers
            )
        retained = history(client, auth_headers)
        assert [entry["id"] for entry in retained] == [7, 6]
    path = config._source_path.parent / "audit/actions.jsonl"
    assert len(path.read_text().splitlines()) <= 4  # compact before unbounded growth
    with path.open("a") as stream:
        stream.write('{"id": 999, "timestamp": "interrupted')
    with TestClient(make_app(config, devices)) as client:
        assert history(client, auth_headers) == retained
        client.post(
            "/api/entities/switch.lock/set", json={"state": "off"}, headers=auth_headers
        )
        assert [entry["id"] for entry in history(client, auth_headers)] == [8, 7]
    assert all(json.loads(line) for line in path.read_text().splitlines())


def test_storage_failure_preserves_device_result(config, devices, auth_headers, caplog):
    config.server.action_log_path = "unwritable/actions.jsonl"
    (config._source_path.parent / "unwritable").write_text("not a directory")
    with TestClient(make_app(config, devices)) as client:
        response = client.post(
            "/api/entities/switch.lock/set", json={"state": "on"}, headers=auth_headers
        )
        assert response.status_code == 200
        assert response.json()["state"] == "on"
        assert history(client, auth_headers)[0]["result"] == "success"
        devices[0].fail = True
        assert client.post(
            "/api/entities/switch.lock/set", json={"state": "off"}, headers=auth_headers
        ).status_code == 502
        assert history(client, auth_headers)[0]["result"] == "error"
    assert "could not persist action" in caplog.text


def test_websocket_publishes_action_after_state_change(client, auth_headers):
    with client.websocket_connect("/ws") as websocket:
        websocket.send_json({"token": TOKEN})
        assert websocket.receive_json()["type"] == "snapshot"
        client.post(
            "/api/entities/switch.lock/set",
            json={"state": "on", "source": "webpage"}, headers=auth_headers,
        )
        assert websocket.receive_json()["type"] == "state_changed"
        event = websocket.receive_json()
        assert event["type"] == "action_logged"
        assert event["action"] == history(client, auth_headers)[0]
        assert event["action"]["trigger"]["source"] == "webpage"


async def test_cancelled_command_records_uncertain_result(config, devices):
    app = make_app(config, devices)
    system = app.state.system
    await system.start()
    try:
        switch = system.switches["switch.fan"]
        switch.config.verify_delay = 60
        command = asyncio.create_task(system.set_switch("switch.fan", True))
        while not devices[0].writes:
            await asyncio.sleep(0)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        entry = system.history.list()[0]
        assert entry["result"] == "cancelled"
        assert entry["verified"] is False
        assert entry["requested_state"] == "on"
    finally:
        await system.stop()


async def test_restarted_pulse_keeps_new_timer_and_parent(config, devices):
    app = make_app(config, devices)
    system = app.state.system
    await system.start()
    try:
        await system.set_switch("switch.lock", True, 0.01, trigger=ActionTrigger(source="api"))
        await asyncio.sleep(0)  # start the first timer before cancelling it
        await system.set_switch("switch.lock", True, 60, trigger=ActionTrigger(source="webpage"))
        # Let the cancelled timer finish; it must not clear the replacement timer.
        await asyncio.sleep(0)
        await system.switches["switch.lock"].flush_pending_off()
        off, second, first = system.history.list()
        assert first["trigger"]["source"] == "api"
        assert off["trigger"]["source"] == "shutdown"
        assert off["trigger"]["origin"] == "webpage"
        assert off["trigger"]["parent_id"] == second["id"]
        assert devices[0].coils[2] is False
    finally:
        await system.stop()
