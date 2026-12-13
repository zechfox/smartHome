"""Wires configuration, state store, Modbus entities, weather and rules together."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from app.config import (
    ActionConfig,
    AppConfig,
    ModbusDeviceConfig,
    RuleConfig,
    SensorConfig,
    SwitchConfig,
    save_config,
    validated_update,
)
from app.history import ActionHistory, ActionTrigger
from app.modbus.client import ModbusDevice
from app.modbus.sensor import SensorPoller
from app.modbus.switch import ModbusSwitch
from app.rules import RuleScheduler, evaluate_conditions, parse_now
from app.state import Entity, StateStore
from app.weather import WeatherPoller, weather_entities

logger = logging.getLogger(__name__)

DeviceFactory = Callable[[ModbusDeviceConfig], ModbusDevice]

SWITCH_FIELDS = frozenset(
    {
        "address",
        "command_on",
        "command_off",
        "verify_delay",
        "scan_interval",
        "pulse_duration",
        "name",
    }
)
SENSOR_FIELDS = frozenset({"address", "scan_interval", "scale", "precision", "unit", "name"})
DEVICE_FIELDS = frozenset({"host", "port", "slave", "timeout", "reconnect_interval"})
RULE_FIELDS = frozenset(
    {"enabled", "name", "match", "time", "numeric", "switch", "weather", "actions"}
)
WEATHER_FIELDS = frozenset({"api_key", "location", "host", "scan_interval"})


def _switch_attributes(device_name: str, cfg: SwitchConfig) -> dict[str, Any]:
    return {
        "device": device_name,
        "register_type": cfg.type,
        "address": cfg.address,
        "command_on": cfg.command_on,
        "command_off": cfg.command_off,
        "verify_delay": cfg.verify_delay,
        "scan_interval": cfg.scan_interval,
        "pulse_duration": cfg.pulse_duration,
    }


def _sensor_attributes(device_name: str, cfg: SensorConfig) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "device": device_name,
        "address": cfg.address,
        "data_type": cfg.data_type,
        "scan_interval": cfg.scan_interval,
        "scale": cfg.scale,
        "precision": cfg.precision,
    }
    if cfg.unit:
        attributes["unit_of_measurement"] = cfg.unit
    return attributes


class SmartHomeSystem:
    def __init__(
        self,
        config: AppConfig,
        device_factory: Optional[DeviceFactory] = None,
    ) -> None:
        self.config = config
        self.store = StateStore()
        config_directory = config._source_path.parent if config._source_path else Path.cwd()
        self.history = ActionHistory(
            config_directory / config.server.action_log_path,
            max_entries=config.server.action_log_max_entries,
            on_record=self.store.publish_event,
        )
        self.devices: dict[str, ModbusDevice] = {}
        self.switches: dict[str, ModbusSwitch] = {}
        self.sensors: dict[str, SensorPoller] = {}
        self.weather: Optional[WeatherPoller] = None
        self.rules: Optional[RuleScheduler] = None
        self._device_factory = device_factory or ModbusDevice
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown_event: Optional[asyncio.Event] = None
        self._rule_lock: Optional[asyncio.Lock] = None

    @property
    def rule_lock(self) -> asyncio.Lock:
        if self._rule_lock is None:
            self._rule_lock = asyncio.Lock()
        return self._rule_lock

    @property
    def shutdown_event(self) -> asyncio.Event:
        """Create the event lazily so it binds to the running loop (Python 3.9)."""
        if self._shutdown_event is None:
            self._shutdown_event = asyncio.Event()
        return self._shutdown_event

    async def start(self) -> None:
        self.history.load()
        self._build_entities()
        await self.refresh_switches()
        await self.poll_all_once()
        for switch in self.switches.values():
            if switch.config.scan_interval:
                self._tasks.append(
                    asyncio.create_task(switch.run(), name=f"poll:{switch.entity_id}")
                )
        for poller in self.sensors.values():
            self._tasks.append(
                asyncio.create_task(poller.run(), name=f"poll:{poller.entity_id}")
            )
        if self.weather is not None:
            await self.weather.poll_once()  # first fetch immediately, not after a full interval
            self._tasks.append(
                asyncio.create_task(self.weather.run(), name="poll:weather")
            )
        if self.rules is not None:
            await self.rules.start()

    async def stop(self) -> None:
        self.shutdown_event.set()
        if self.rules is not None:
            await self.rules.stop()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await asyncio.gather(
            *(switch.flush_pending_off() for switch in self.switches.values()),
            return_exceptions=True,
        )
        await asyncio.gather(
            *(device.close() for device in self.devices.values()),
            return_exceptions=True,
        )

    async def poll_all_once(self) -> None:
        await asyncio.gather(*(poller.poll_once() for poller in self.sensors.values()))

    async def refresh_switches(self) -> None:
        await asyncio.gather(*(switch.refresh() for switch in self.switches.values()))

    async def set_switch(
        self, entity_id: str, on: bool, duration: Optional[float] = None,
        *, trigger: Optional[ActionTrigger] = None,
    ) -> Entity:
        switch = self.switches[entity_id]
        if on:
            await switch.turn_on(duration, trigger=trigger)
        else:
            await switch.turn_off(trigger=trigger)
        entity = self.store.get(entity_id)
        assert entity is not None
        return entity

    async def _execute_action(self, action: ActionConfig, rule: RuleConfig, reason: str) -> None:
        """Run one rule action: set a switch (optionally with a pulse duration)."""
        await self.set_switch(
            action.entity, action.state == "on", action.duration,
            trigger=ActionTrigger(
                source="automation", rule_id=rule.id, rule_name=rule.display_name, reason=reason
            ),
        )

    def list_rules(self) -> list[dict[str, Any]]:
        """Return the configured rules with their runtime state."""
        if self.rules is None:
            return []
        return [
            {
                "id": engine.config.id,
                "name": engine.config.display_name,
                "enabled": engine.config.enabled,
                "match": engine.config.match,
                "time": engine.config.time.model_dump() if engine.config.time else None,
                "numeric": [cond.model_dump() for cond in engine.config.numeric],
                "switch": [cond.model_dump() for cond in engine.config.switch],
                "weather": [cond.model_dump() for cond in engine.config.weather],
                "actions": [action.model_dump() for action in engine.config.actions],
                "state": engine.state,
            }
            for engine in self.rules.engines
        ]

    def _save_rules(self, rules: list[RuleConfig]) -> None:
        candidate = self.config.model_copy(update={"rules": rules})
        # Validate references and unique IDs before writing or changing live rules.
        AppConfig.model_validate(candidate.model_dump())
        save_config(candidate)
        self.config.rules = rules

    async def create_rule(self, values: dict[str, Any]) -> dict[str, Any]:
        async with self.rule_lock:
            unknown = set(values) - (RULE_FIELDS | {"id"})
            if unknown:
                raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")
            rule = RuleConfig.model_validate(values)
            self._save_rules([*self.config.rules, rule])
            if self.rules is None:
                self.rules = RuleScheduler([], self.store, execute_action=self._execute_action)
                await self.rules.start()
            await self.rules.set_rule(rule)
            return next(entry for entry in self.list_rules() if entry["id"] == rule.id)

    async def update_rule(self, rule_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Persist edits and reload only the affected rule when its behavior changes."""
        async with self.rule_lock:
            existing = next((rule for rule in self.config.rules if rule.id == rule_id), None)
            if existing is None or self.rules is None:
                raise KeyError(rule_id)
            rule = existing.model_copy(deep=True)
            validated_update(rule, updates, allowed=RULE_FIELDS)
            self._save_rules([
                rule if entry.id == rule_id else entry for entry in self.config.rules
            ])
            changed = {
                key for key in RULE_FIELDS if getattr(rule, key) != getattr(existing, key)
            }
            if changed - {"name"}:
                await self.rules.set_rule(rule)
            else:
                engine = next(
                    engine for engine in self.rules.engines if engine.config.id == rule_id
                )
                engine.config = rule
            return next(entry for entry in self.list_rules() if entry["id"] == rule_id)

    async def delete_rule(self, rule_id: str) -> None:
        async with self.rule_lock:
            remaining = [rule for rule in self.config.rules if rule.id != rule_id]
            if len(remaining) == len(self.config.rules) or self.rules is None:
                raise KeyError(rule_id)
            self._save_rules(remaining)
            await self.rules.remove_rule(rule_id)
            if not remaining:
                await self.rules.stop()
                self.rules = None

    def evaluate_rule_playground(
        self,
        rule_id: str,
        overrides: Optional[dict[str, Any]] = None,
        now: Optional[str] = None,
    ) -> dict[str, Any]:
        """Dry-run one rule's conditions (no actions executed).

        Returns a per-condition breakdown plus the overall all/any result.
        ``overrides`` maps entity ids to fake values used instead of the live
        state, and ``now`` simulates the clock (``HH:MM`` or ISO 8601), for
        what-if testing.
        """
        if self.rules is None:
            raise KeyError(rule_id)
        engine = next(
            (engine for engine in self.rules.engines if engine.config.id == rule_id), None
        )
        if engine is None:
            raise KeyError(rule_id)
        simulated_now = parse_now(now) if now else None
        results, holds = evaluate_conditions(
            engine.config,
            self.store,
            overrides=overrides,
            now=simulated_now,
            now_overridden=simulated_now is not None,
        )
        return {
            "rule_id": rule_id,
            "name": engine.config.display_name,
            "match": engine.config.match,
            "enabled": engine.config.enabled,
            "holds": holds,
            "would_fire": holds and engine.config.enabled and not engine.state["fired"],
            "now": simulated_now.isoformat() if simulated_now else None,
            "conditions": [result.to_dict() for result in results],
            "actions": [action.model_dump() for action in engine.config.actions],
        }

    def list_weather(self) -> Optional[dict[str, Any]]:
        if self.weather is None:
            return None
        return {
            "api_key": self.weather.config.api_key,
            "location": self.weather.config.location,
            "host": self.weather.config.host,
            "scan_interval": self.weather.config.scan_interval,
        }

    async def update_weather(self, updates: dict[str, Any]) -> dict[str, Any]:
        if self.weather is None:
            raise KeyError("weather")
        validated_update(self.weather.config, updates, allowed=WEATHER_FIELDS)
        save_config(self.config)
        self.weather.notify_change()
        return self.list_weather()

    def device_status(self) -> list[dict[str, Any]]:
        return [
            {
                "name": device.name,
                "host": device.config.host,
                "port": device.config.port,
                "connected": device.connected,
            }
            for device in self.devices.values()
        ]

    def list_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "name": device.name,
                "host": device.config.host,
                "port": device.config.port,
                "slave": device.config.slave,
                "timeout": device.config.timeout,
                "reconnect_interval": device.config.reconnect_interval,
                "connected": device.connected,
            }
            for device in self.devices.values()
        ]

    async def update_entity(self, entity_id: str, updates: dict[str, Any]) -> Entity:
        if entity_id.startswith("switch."):
            switch = self.switches[entity_id]
            if "scan_interval" in updates and updates["scan_interval"] is None:
                raise ValueError("scan_interval cannot be null for a switch")
            validated_update(switch.config, updates, allowed=SWITCH_FIELDS)
            attributes = _switch_attributes(switch.device.name, switch.config)
            await self.store.update_entity_meta(
                entity_id, name=switch.config.display_name, attributes=attributes
            )
            switch.notify_change()
        else:
            poller = self.sensors[entity_id]
            validated_update(poller.sensor, updates, allowed=SENSOR_FIELDS)
            attributes = _sensor_attributes(poller.device.name, poller.sensor)
            await self.store.update_entity_meta(
                entity_id, name=poller.sensor.display_name, attributes=attributes
            )
            poller.notify_change()

        save_config(self.config)
        entity = self.store.get(entity_id)
        assert entity is not None
        return entity

    async def update_device(self, device_name: str, updates: dict[str, Any]) -> dict[str, Any]:
        device = self.devices[device_name]
        validated_update(device.config, updates, allowed=DEVICE_FIELDS)
        rebuild = bool({"host", "port", "timeout"} & updates.keys())
        await device.reconfigure(rebuild)
        save_config(self.config)
        return {
            "name": device.name,
            "host": device.config.host,
            "port": device.config.port,
            "slave": device.config.slave,
            "timeout": device.config.timeout,
            "reconnect_interval": device.config.reconnect_interval,
            "connected": device.connected,
        }

    def _build_entities(self) -> None:
        for device_config in self.config.modbus:
            device = self._device_factory(device_config)
            self.devices[device_config.name] = device

            for switch_config in device_config.switches:
                entity_id = f"switch.{switch_config.id}"
                self.store.add(
                    Entity(
                        entity_id=entity_id,
                        name=switch_config.display_name,
                        domain="switch",
                        attributes=_switch_attributes(device_config.name, switch_config),
                    )
                )
                self.switches[entity_id] = ModbusSwitch(
                    device, switch_config, self.store, self.history
                )

            for sensor_config in device_config.sensors:
                entity_id = f"sensor.{sensor_config.id}"
                self.store.add(
                    Entity(
                        entity_id=entity_id,
                        name=sensor_config.display_name,
                        domain="sensor",
                        attributes=_sensor_attributes(device_config.name, sensor_config),
                    )
                )
                self.sensors[entity_id] = SensorPoller(device, sensor_config, self.store)

        if self.config.weather is not None:
            self.weather = WeatherPoller(self.config.weather, self.store)
            for entity_id, display_name in weather_entities():
                self.store.add(
                    Entity(
                        entity_id=entity_id,
                        name=display_name,
                        domain="sensor",
                        attributes={"device": "weather"},
                    )
                )

        if self.config.rules:
            self.rules = RuleScheduler(
                self.config.rules,
                self.store,
                execute_action=self._execute_action,
            )
