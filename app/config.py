"""Configuration models and YAML loader."""

from __future__ import annotations

import math
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional, Union

import yaml
from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

DEFAULT_CONFIG_PATH = Path("config.yaml")
ENV_CONFIG_PATH = "SMART_HOME_CONFIG"
ENV_TOKEN = "SMART_HOME_TOKEN"


class ConfigError(Exception):
    """Raised when the configuration file is missing or invalid."""


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    api_token: str = ""
    shutdown_timeout: int = Field(default=10, ge=0)
    action_log_path: str = Field(default="data/actions.jsonl", min_length=1)
    action_log_max_entries: int = Field(default=1000, ge=1, le=100000)


class SwitchConfig(BaseModel):
    id: str
    name: Optional[str] = None
    type: Literal["coil", "holding"] = "coil"
    address: int = Field(ge=0)
    command_on: int = 1
    command_off: int = 0
    verify_delay: float = Field(default=0.0, ge=0)
    scan_interval: Optional[float] = Field(default=None, gt=0)
    pulse_duration: Optional[float] = Field(default=None, gt=0)

    @property
    def display_name(self) -> str:
        return self.name or self.id.replace("_", " ").title()


class SensorConfig(BaseModel):
    id: str
    name: Optional[str] = None
    address: int = Field(ge=0)
    data_type: Literal["int16", "uint16", "int32", "uint32", "float32", "custom"] = "int16"
    count: Optional[int] = Field(default=None, ge=1)
    struct_format: Optional[str] = Field(default=None, alias="struct")
    unit: Optional[str] = None
    scan_interval: float = Field(default=10.0, gt=0)
    scale: float = 1.0
    precision: Optional[int] = Field(default=None, ge=0)

    model_config = {"populate_by_name": True}

    @property
    def display_name(self) -> str:
        return self.name or self.id.replace("_", " ").title()

    @property
    def register_count(self) -> int:
        if self.data_type == "custom":
            return self.count if self.count else 1
        return 2 if self.data_type in ("int32", "uint32", "float32") else 1

    @model_validator(mode="after")
    def _validate_custom(self) -> SensorConfig:
        if self.data_type == "custom":
            if not self.count:
                raise ValueError("data_type 'custom' requires 'count'")
            if not self.struct_format:
                raise ValueError("data_type 'custom' requires 'struct'")
        return self


class ModbusDeviceConfig(BaseModel):
    name: str
    host: str
    port: int = Field(default=502, ge=1, le=65535)
    slave: int = Field(default=1, ge=0, le=247)
    timeout: float = Field(default=5.0, gt=0)
    reconnect_interval: float = Field(default=5.0, gt=0)
    switches: list[SwitchConfig] = Field(default_factory=list)
    sensors: list[SensorConfig] = Field(default_factory=list)


def parse_duration(value: str) -> float:
    """Parse a compact duration like ``30m``, ``2h``, ``90s`` into seconds."""
    text = value.strip().lower()
    for suffix, multiplier in (("h", 3600), ("m", 60), ("s", 1)):
        if text.endswith(suffix) and text[:-1].strip().lstrip("-").isdigit():
            return float(text[:-1]) * multiplier
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"invalid duration: {value!r}") from exc


class TimeCondition(BaseModel):
    """Time-of-day trigger: either a fixed daily time or an interval."""

    #: HH:MM in the server's local time, fired once per day.
    at: Optional[str] = None
    #: ISO-8601 duration, e.g. "2h" or "30m", repeated while the rule runs.
    every: Optional[str] = None
    #: Optional days-of-week filter (0=Monday .. 6=Sunday) for ``at`` rules.
    days: list[int] = Field(default_factory=list, max_length=7)

    @model_validator(mode="after")
    def _validate(self) -> TimeCondition:
        if (self.at is None) == (self.every is None):
            raise ValueError("a time condition needs exactly one of 'at' or 'every'")
        if self.at is not None:
            try:
                datetime.strptime(self.at, "%H:%M")
            except ValueError as exc:
                raise ValueError(f"invalid time 'at': {self.at!r} (expected HH:MM)") from exc
        if self.every is not None:
            seconds = parse_duration(self.every)
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("a time interval must be a positive, finite duration")
        if self.days and self.at is None:
            raise ValueError("days is only valid with a fixed 'at' time")
        if any(day < 0 or day > 6 for day in self.days):
            raise ValueError("days must be in 0..6 (Monday=0 .. Sunday=6)")
        return self


class NumericCondition(BaseModel):
    """Comparison of a sensor value against a threshold."""

    entity: str
    above: Optional[float] = None
    below: Optional[float] = None

    @model_validator(mode="after")
    def _validate(self) -> NumericCondition:
        if self.above is None and self.below is None:
            raise ValueError("a numeric condition needs at least one of 'above' or 'below'")
        return self


def _coerce_on_off(value: Any) -> str:
    """YAML parses ``on``/``off`` as booleans; coerce them back to strings."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    return value


class SwitchStateCondition(BaseModel):
    """A switch's current state: 'on' or 'off'."""

    entity: str
    state: Literal["on", "off"]

    _coerce = field_validator("state", mode="before")(_coerce_on_off)


class WeatherCondition(BaseModel):
    """Equality/range check against a weather entity (e.g. condition text)."""

    entity: str
    equals: Optional[str] = None
    above: Optional[float] = None
    below: Optional[float] = None

    @model_validator(mode="after")
    def _validate(self) -> WeatherCondition:
        ops = [self.above, self.below, self.equals]
        if sum(op is not None for op in ops) != 1:
            raise ValueError("a weather condition needs exactly one of 'above'/'below'/'equals'")
        return self


class ActionConfig(BaseModel):
    """Action to run when a rule fires."""

    entity: str
    state: Literal["on", "off"]
    duration: Optional[float] = Field(default=None, gt=0)

    _coerce = field_validator("state", mode="before")(_coerce_on_off)


class RuleConfig(BaseModel):
    """One automation rule: when the conditions hold, run the actions."""

    id: str = Field(min_length=1)
    name: Optional[str] = None
    enabled: bool = True
    #: "all" = every condition must hold; "any" = at least one.
    match: Literal["all", "any"] = "all"
    time: Optional[TimeCondition] = None
    numeric: list[NumericCondition] = Field(default_factory=list)
    switch: list[SwitchStateCondition] = Field(default_factory=list)
    weather: list[WeatherCondition] = Field(default_factory=list)
    actions: list[ActionConfig] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.name or self.id.replace("_", " ").title()

    @model_validator(mode="after")
    def _validate(self) -> RuleConfig:
        if not self.time and not self.numeric and not self.switch and not self.weather:
            raise ValueError(f"rule '{self.id}' needs at least one condition")
        if not self.actions:
            raise ValueError(f"rule '{self.id}' needs at least one action")
        return self


class WeatherConfig(BaseModel):
    """qc-meteo (晴川观象) provider settings (https://meteo.weishenai.cn)."""

    api_key: str  # qc-meteo personal token (qc_live_...)
    #: City name, adcode/location id, or "latitude,longitude" coordinates.
    location: str
    host: str = "https://meteo.weishenai.cn"  # qc-meteo API host
    scan_interval: float = Field(default=900.0, gt=0)


#: Weather entity IDs published by the weather poller, valid as condition/action references.
WEATHER_ENTITY_IDS = frozenset(
    {
        "sensor.weather_temperature",
        "sensor.weather_feels_like",
        "sensor.weather_humidity",
        "sensor.weather_wind_speed",
        "sensor.weather_condition",
        "sensor.weather_today_high",
        "sensor.weather_today_low",
        "sensor.weather_today_condition",
    }
)


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    modbus: list[ModbusDeviceConfig] = Field(default_factory=list)
    rules: list[RuleConfig] = Field(default_factory=list)
    weather: Optional[WeatherConfig] = None

    _source_path: Optional[Path] = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_unique_ids(self) -> AppConfig:
        device_names = [device.name for device in self.modbus]
        if len(device_names) != len(set(device_names)):
            raise ValueError("modbus device names must be unique")

        for domain, attribute in (("switch", "switches"), ("sensor", "sensors")):
            entity_ids = [
                entity.id for device in self.modbus for entity in getattr(device, attribute)
            ]
            if len(entity_ids) != len(set(entity_ids)):
                raise ValueError(f"{domain} entity ids must be unique")

        rule_ids = [rule.id for rule in self.rules]
        if len(rule_ids) != len(set(rule_ids)):
            raise ValueError("rule ids must be unique")

        known_entities = {
            *{f"switch.{sw.id}" for dev in self.modbus for sw in dev.switches},
            *{f"sensor.{sensor.id}" for dev in self.modbus for sensor in dev.sensors},
        }
        for rule in self.rules:
            for cond in [*rule.numeric, *rule.switch, *rule.weather]:
                if cond.entity not in known_entities and cond.entity not in WEATHER_ENTITY_IDS:
                    raise ValueError(f"rule '{rule.id}' references unknown entity '{cond.entity}'")
            for action in rule.actions:
                if (
                    action.entity not in known_entities
                    and action.entity not in WEATHER_ENTITY_IDS
                ):
                    raise ValueError(
                        f"rule '{rule.id}' references unknown entity '{action.entity}'"
                    )
                if not action.entity.startswith("switch."):
                    raise ValueError(f"rule '{rule.id}' action must target a switch")
        return self


def load_config(path: Optional[Union[str, Path]] = None) -> AppConfig:
    """Load and validate the YAML configuration.

    Path resolution order: explicit ``path`` argument, ``SMART_HOME_CONFIG``
    environment variable, then ``./config.yaml``. The API token may be
    overridden with the ``SMART_HOME_TOKEN`` environment variable.
    """
    env_path = os.environ.get(ENV_CONFIG_PATH)
    resolved = Path(path or env_path or DEFAULT_CONFIG_PATH)
    if not resolved.is_file():
        raise ConfigError(f"configuration file not found: {resolved}")

    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {resolved}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"configuration root must be a mapping in {resolved}")

    try:
        config = AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {resolved}:\n{exc}") from exc

    token = os.environ.get(ENV_TOKEN) or config.server.api_token
    if not token:
        raise ConfigError(
            "server.api_token must not be empty (or set the SMART_HOME_TOKEN environment variable)"
        )
    config.server.api_token = token
    config._source_path = resolved
    return config


def validated_update(
    model: BaseModel, updates: dict[str, Any], *, allowed: set[str]
) -> None:
    """Validate an update against ``model`` and apply it in place.

    Mutates the same object (rather than replacing it) so any shared references
    held by pollers/devices remain valid. Unknown keys raise ``ValueError``.
    """
    unknown = set(updates) - allowed
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")

    merged = model.model_dump() | updates
    validated = type(model).model_validate(merged)
    for key in updates:
        setattr(model, key, getattr(validated, key))


def save_config(config: AppConfig) -> None:
    """Persist the ``modbus``/``rules``/``weather`` sections back to source YAML.

    Everything above the top-level ``modbus:`` line (header comments and the
    ``server`` section) is preserved byte-for-byte; only the ``modbus``,
    ``rules`` and ``weather`` sections are re-serialized. The write is atomic
    (temp file + ``os.replace``).
    """
    path = config._source_path
    if path is None:
        raise RuntimeError("config source path is not set")

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith("modbus:"):
            break
    else:
        raise RuntimeError("modbus: section not found in config file")
    prefix = "\n".join(lines[:idx]) + "\n"

    out: list[str] = []

    def add_section(key: str, data: Any) -> None:
        out.append(f"{key}:")
        body = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
        out.extend(
            ("  " + line) if line.strip() else "" for line in body.splitlines()
        )

    add_section(
        "modbus",
        [
            device.model_dump(mode="json", exclude_none=True, by_alias=True)
            for device in config.modbus
        ],
    )
    if config.rules:
        add_section(
            "rules",
            [
                rule.model_dump(mode="json", exclude_none=True, by_alias=True)
                for rule in config.rules
            ],
        )
    if config.weather is not None:
        add_section(
            "weather",
            config.weather.model_dump(mode="json", exclude_none=True, by_alias=True),
        )

    new_text = prefix + "\n".join(out) + "\n"

    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(new_text, encoding="utf-8")
    os.replace(tmp_path, path)
