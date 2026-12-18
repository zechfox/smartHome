"""qc-meteo (晴川观象) client: fetch current conditions and today's forecast.

API docs: https://meteo.weishenai.cn/#api-docs

Readings are published as ``sensor.weather_*`` entities so they appear in the
dashboard and can be used in automation conditions.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from app.config import WeatherConfig
from app.state import StateStore

logger = logging.getLogger(__name__)

METEO_WEATHER_PATH = "/api/v1/meteo/weather"
METEO_FORECAST_PATH = "/api/v1/meteo/forecast"
METEO_DEFAULT_HOST = "https://meteo.weishenai.cn"
DEFAULT_TIMEOUT = 15.0

#: qc-meteo entity IDs published into the state store. Each is one reading.
WEATHER_ENTITY_IDS = (
    "sensor.weather_temperature",
    "sensor.weather_feels_like",
    "sensor.weather_humidity",
    "sensor.weather_wind_speed",
    "sensor.weather_condition",
    "sensor.weather_today_high",
    "sensor.weather_today_low",
    "sensor.weather_today_condition",
)

#: Display units for numeric weather entities.
WEATHER_UNITS = {
    "sensor.weather_temperature": "°C",
    "sensor.weather_feels_like": "°C",
    "sensor.weather_humidity": "%",
    "sensor.weather_wind_speed": "km/h",
    "sensor.weather_today_high": "°C",
    "sensor.weather_today_low": "°C",
}

#: WMO weather codes returned by the forecast endpoint, mapped to the short
#: english labels used by weather rule conditions.
_WMO_CONDITION_LABELS = {
    0: "sunny",
    1: "partly-cloudy",
    2: "cloudy",
    3: "overcast",
    45: "fog",
    48: "fog",
    51: "drizzle",
    53: "drizzle",
    55: "drizzle",
    56: "freezing-drizzle",
    57: "freezing-drizzle",
    61: "light-rain",
    63: "moderate-rain",
    65: "heavy-rain",
    66: "freezing-rain",
    67: "freezing-rain",
    71: "light-snow",
    73: "moderate-snow",
    75: "heavy-snow",
    77: "snow",
    80: "light-shower-rain",
    81: "moderate-shower-rain",
    82: "heavy-shower-rain",
    85: "light-snow",
    86: "heavy-snow",
    95: "thunderstorm",
    96: "heavy-thunderstorm",
    99: "heavy-thunderstorm",
}


class WeatherError(Exception):
    """Raised when a weather fetch fails."""


def condition_label(value: object) -> str:
    """Normalize a qc-meteo icon name or WMO code to a condition label."""
    if value is None or value == "":
        return "unknown"
    if isinstance(value, bool):
        return "unknown"
    if isinstance(value, (int, float)):
        number = float(value)
        if not number.is_integer():
            return "unknown"
        return _WMO_CONDITION_LABELS.get(int(number), "unknown")
    text = str(value).strip().lower()
    if not text:
        return "unknown"
    if text.isdigit():
        return _WMO_CONDITION_LABELS.get(int(text), "unknown")
    return text.replace("_", "-").replace(" ", "-")


def _parse_number(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _ms_to_kmh(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(value * 3.6, 1)


def _location_params(location: str) -> dict[str, str]:
    """Build qc-meteo location query params.

    ``location`` may be a city name, a 6/9-digit location code, or a
    ``"latitude,longitude"`` pair.
    """
    text = location.strip()
    parts = [part.strip() for part in text.split(",")]
    if len(parts) == 2:
        try:
            latitude, longitude = float(parts[0]), float(parts[1])
        except ValueError:
            pass
        else:
            if -90 <= latitude <= 90 and -180 <= longitude <= 180:
                return {"latitude": parts[0], "longitude": parts[1]}
    return {"city": text}


class WeatherPoller:
    """Periodically fetches qc-meteo and publishes readings as sensor entities."""

    def __init__(self, config: WeatherConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self._wake = asyncio.Event()
        self._headers = {"Authorization": f"Bearer {config.api_key}"}
        self._transport: Optional[httpx.AsyncBaseTransport] = None
        self._last_snapshot: dict[str, object] = {}

    def notify_change(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.config.scan_interval)
            except asyncio.TimeoutError:
                pass
            finally:
                self._wake.clear()
            await self.poll_once()

    async def poll_once(self) -> None:
        try:
            snapshot = await self._fetch()
        except (WeatherError, httpx.HTTPError, ValueError) as exc:
            logger.warning("weather fetch failed: %s", exc)
            await self._publish_available(False)
            return
        self._last_snapshot = snapshot
        await self._publish_snapshot()

    async def _fetch(self) -> dict[str, object]:
        host = (self.config.host or METEO_DEFAULT_HOST).rstrip("/")
        location = _location_params(self.config.location)
        async with httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT, transport=self._transport
        ) as client:
            try:
                weather = await self._get(
                    client,
                    host + METEO_WEATHER_PATH,
                    {**location, "days": "3", "hours": "1"},
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    raise
                logger.warning(
                    "qc-meteo weather endpoint returned %s; falling back to forecast",
                    exc.response.status_code,
                )
                weather = None
            except WeatherError as exc:
                logger.warning(
                    "qc-meteo weather endpoint failed (%s); falling back to forecast", exc
                )
                weather = None
            if weather is not None:
                return _parse_weather(weather)
            forecast = await self._get(
                client,
                host + METEO_FORECAST_PATH,
                {
                    **location,
                    "models": "ecmwf_ifs025",
                    "hourly": (
                        "temperature_2m,apparent_temperature,relative_humidity_2m,"
                        "wind_speed_10m,weather_code"
                    ),
                    "daily": "temperature_2m_max,temperature_2m_min,weather_code",
                    "forecast_days": "2",
                    "timezone": "Asia/Shanghai",
                },
            )
        return _parse_forecast(forecast)

    async def _get(
        self, client: httpx.AsyncClient, url: str, params: dict[str, str]
    ) -> dict:
        response = await client.get(url, params=params, headers=self._headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise WeatherError("qc-meteo returned a non-object response")
        if data.get("error") is True:
            reason = data.get("reason") or data.get("detail") or data.get("message")
            raise WeatherError(f"qc-meteo error: {reason}")
        return data

    async def _publish_snapshot(self) -> None:
        updated = datetime.now(timezone.utc).isoformat()
        await asyncio.gather(
            *(
                self._set(entity_id, value, updated)
                for entity_id, value in self._snapshot_values(updated)
            )
        )

    def _snapshot_values(self, updated: str) -> list[tuple[str, object]]:
        snap = self._last_snapshot
        return [
            ("sensor.weather_temperature", snap.get("temperature")),
            ("sensor.weather_feels_like", snap.get("feels_like")),
            ("sensor.weather_humidity", snap.get("humidity")),
            ("sensor.weather_wind_speed", snap.get("wind_speed")),
            ("sensor.weather_condition", snap.get("condition")),
            ("sensor.weather_today_high", snap.get("today_high")),
            ("sensor.weather_today_low", snap.get("today_low")),
            ("sensor.weather_today_condition", snap.get("today_condition")),
        ]

    async def _set(self, entity_id: str, value: object, updated: str) -> None:
        if self.store.get(entity_id) is None:
            return
        attributes = {"device": "weather", "updated_at": updated}
        unit = WEATHER_UNITS.get(entity_id)
        if unit:
            attributes["unit_of_measurement"] = unit
        await self.store.set_state(
            entity_id,
            value,
            attributes=attributes,
            available=True,
        )

    async def _publish_available(self, available: bool) -> None:
        for entity_id in WEATHER_ENTITY_IDS:
            if self.store.get(entity_id) is not None:
                await self.store.set_availability(entity_id, False)


def _condition_from(data: dict) -> str:
    icon = data.get("icon")
    if icon:
        return condition_label(icon)
    return condition_label(data.get("weather_code"))


def _parse_weather(data: dict) -> dict[str, object]:
    now = data.get("now") or {}
    daily = data.get("daily") or []
    today = daily[0] if daily and isinstance(daily[0], dict) else {}
    if not now and not today:
        raise WeatherError("qc-meteo weather response is missing now/daily data")

    return {
        "temperature": _parse_number(now.get("temp")),
        "feels_like": _parse_number(now.get("feels_like")),
        "humidity": _parse_number(now.get("humidity")),
        "wind_speed": _ms_to_kmh(_parse_number(now.get("wind_speed"))),
        "wind_dir": now.get("wind_dir"),
        "condition": _condition_from(now),
        "condition_code": now.get("weather_code", now.get("icon")),
        "today_high": _parse_number(today.get("temp_max")),
        "today_low": _parse_number(today.get("temp_min")),
        "today_condition": _condition_from(today),
        "today_condition_code": today.get("weather_code", today.get("icon")),
    }


def _current_hour_index(data: dict) -> int:
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        return 0
    offset = data.get("utc_offset_seconds") or 0
    try:
        offset_seconds = int(offset)
    except (TypeError, ValueError):
        offset_seconds = 0
    now_local = (
        datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    ).replace(tzinfo=None)
    index = 0
    for position, value in enumerate(times):
        try:
            timestamp = datetime.fromisoformat(str(value))
        except ValueError:
            continue
        if timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        if timestamp <= now_local:
            index = position
    return index


def _values_at(container: dict, key: str, index: int):
    values = container.get(key)
    if isinstance(values, list) and values:
        if index < len(values):
            return values[index]
        return values[-1]
    return None


def _daily_first(container: dict, key: str):
    values = container.get(key)
    if isinstance(values, list) and values:
        return values[0]
    return None


def _parse_forecast(data: dict) -> dict[str, object]:
    hourly = data.get("hourly") or {}
    daily = data.get("daily") or {}
    index = _current_hour_index(data)
    condition_code = _values_at(hourly, "weather_code", index)
    today_condition_code = _daily_first(daily, "weather_code")

    return {
        "temperature": _parse_number(_values_at(hourly, "temperature_2m", index)),
        "feels_like": _parse_number(_values_at(hourly, "apparent_temperature", index)),
        "humidity": _parse_number(_values_at(hourly, "relative_humidity_2m", index)),
        "wind_speed": _ms_to_kmh(
            _parse_number(_values_at(hourly, "wind_speed_10m", index))
        ),
        "wind_dir": None,
        "condition": condition_label(condition_code),
        "condition_code": condition_code,
        "today_high": _parse_number(_daily_first(daily, "temperature_2m_max")),
        "today_low": _parse_number(_daily_first(daily, "temperature_2m_min")),
        "today_condition": condition_label(today_condition_code),
        "today_condition_code": today_condition_code,
    }


def weather_entities() -> list[tuple[str, str]]:
    """Return ``(entity_id, display_name)`` pairs for the weather sensors."""
    return [
        ("sensor.weather_temperature", "Weather Temperature"),
        ("sensor.weather_feels_like", "Weather Feels Like"),
        ("sensor.weather_humidity", "Weather Humidity"),
        ("sensor.weather_wind_speed", "Weather Wind Speed"),
        ("sensor.weather_condition", "Weather Condition"),
        ("sensor.weather_today_high", "Weather Today High"),
        ("sensor.weather_today_low", "Weather Today Low"),
        ("sensor.weather_today_condition", "Weather Today Condition"),
    ]
