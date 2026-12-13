"""Isolated browser-test server: temporary configuration and fake devices only."""

import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from conftest import make_app  # noqa: E402

from app.config import (  # noqa: E402
    ActionConfig,
    AppConfig,
    ModbusDeviceConfig,
    NumericCondition,
    RuleConfig,
    SensorConfig,
    ServerConfig,
    SwitchConfig,
    TimeCondition,
    WeatherCondition,
    load_config,
)
from app.state import Entity  # noqa: E402
from app.weather import weather_attributes  # noqa: E402

config = AppConfig(
    server=ServerConfig(api_token="browser-test"),
    modbus=[
        ModbusDeviceConfig(
            name="fake",
            host="127.0.0.1",
            sensors=[
                SensorConfig(id="temperature", address=1, scan_interval=3600),
                SensorConfig(
                    id="mode", name="Ventilation mode", address=4, scan_interval=3600,
                    options={0: "Standby", 3: "Boost"},
                ),
            ],
            switches=[
                SwitchConfig(id="fan", address=2),
                SwitchConfig(id="lock", address=3, pulse_duration=5),
            ],
        )
    ],
    rules=[
        RuleConfig(
            id="fan",
            name="Fan rule",
            numeric=[NumericCondition(entity="sensor.temperature", above=25)],
            actions=[ActionConfig(entity="switch.fan", state="on")],
        ),
        RuleConfig(
            id="morning",
            name="Morning rule",
            enabled=False,
            time=TimeCondition(at="08:00", days=[0]),
            weather=[WeatherCondition(entity="sensor.weather_condition", equals="rain")],
            actions=[ActionConfig(entity="switch.fan", state="on")],
        ),
    ],
)
test_directory = TemporaryDirectory(prefix="playground-browser-", dir="/tmp/opencode")
config._source_path = Path(test_directory.name) / "config.yaml"
config._source_path.write_text(
    yaml.safe_dump(config.model_dump(mode="json", by_alias=True), sort_keys=False), encoding="utf-8"
)
devices = []
app = make_app(config, devices)
app.state.system.store.add(Entity(
    entity_id="sensor.weather_condition", name="Weather condition", domain="sensor",
    state="sunny", attributes=weather_attributes("sensor.weather_condition"),
))
original = config.model_dump()


@app.get("/test/isolation")
def isolation():
    return {
        "writes": sum(len(device.writes) for device in devices),
        "config_unchanged": config.model_dump() == original,
        "rules_fired": [engine.state["fired"] for engine in app.state.system.rules.engines],
        "pending_actions": any(
            switch._off_task is not None for switch in app.state.system.switches.values()
        ),
    }


@app.get("/test/saved-rules")
def saved_rules():
    return [rule.model_dump() for rule in load_config(config._source_path).rules]


if __name__ == "__main__":
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        print(f"http://127.0.0.1:{listener.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, log_level="info")).run(sockets=[listener])
