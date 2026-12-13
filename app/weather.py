"""QWeather client: fetch current conditions and today's daily forecast.

API docs: https://dev.qweather.com/en/docs/api/weather/weather-now and
https://dev.qweather.com/en/docs/api/weather/weather-daily-forecast

The provider is chosen for good coverage in China. Readings are published as
``sensor.weather_*`` entities so they appear in the dashboard and can be used in
automation conditions.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx

from app.config import WeatherConfig
from app.state import StateStore

logger = logging.getLogger(__name__)

QW_WEATHER_NOW = "/v7/weather/now"
QW_DAILY = "/v7/weather/3d"
DEFAULT_TIMEOUT = 10.0

#: QWeather entity IDs published into the state store. Each is one reading.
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

#: Map of QWeather condition codes to a short english label (subset of the full
#: list at https://dev.qweather.com/en/docs/resource/icons).
_CONDITION_LABELS = {
    "100": "sunny",
    "101": "cloudy",
    "102": "partly-cloudy",
    "103": "mostly-cloudy",
    "104": "overcast",
    "150": "clear-night",
    "151": "cloudy-night",
    "152": "partly-cloudy-night",
    "153": "mostly-cloudy-night",
    "300": "shower-rain",
    "301": "heavy-shower-rain",
    "302": "thunderstorm-shower",
    "303": "heavy-thunderstorm",
    "304": "thunderstorm",
    "305": "light-rain",
    "306": "moderate-rain",
    "307": "heavy-rain",
    "308": "extreme-rain",
    "309": "drizzle",
    "313": "freezing-rain",
    "314": "light-to-moderate-rain",
    "315": "moderate-to-heavy-rain",
    "316": "heavy-to-extreme-rain",
    "317": "light-snow",
    "318": "moderate-snow",
    "319": "heavy-snow",
    "320": "snowstorm",
    "321": "sleet",
    "399": "rain",
    "400": "snow",
    "401": "ice",
    "402": "frost",
    "403": "wind",
    "404": "wind",
    "405": "storm",
    "406": "storm",
    "407": "tornado",
    "507": "sandstorm",
    "508": "sandstorm",
    "509": "haze",
    "510": "haze",
    "511": "heavy-haze",
    "512": "heavy-haze",
    "513": "dense-fog",
    "514": "dense-fog",
    "515": "snow",
    "900": "hot",
    "901": "cold",
    "999": "unknown",
}


class WeatherError(Exception):
    """Raised when a weather fetch fails."""


def condition_label(code: Optional[str]) -> str:
    if code is None:
        return "unknown"
    return _CONDITION_LABELS.get(code, "unknown")


def weather_attributes(entity_id: str) -> dict[str, object]:
    """Describe readings, including all labels the condition decoder can publish."""
    attributes: dict[str, object] = {"device": "weather"}
    unit = WEATHER_UNITS.get(entity_id)
    if unit:
        attributes["unit_of_measurement"] = unit
    if entity_id in ("sensor.weather_condition", "sensor.weather_today_condition"):
        attributes["options"] = [
            {"value": value, "label": value.replace("-", " ").capitalize()}
            for value in sorted(set(_CONDITION_LABELS.values()))
        ]
    return attributes


def _parse_number(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


class WeatherPoller:
    """Periodically fetches QWeather and publishes readings as sensor entities."""

    def __init__(self, config: WeatherConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self._wake = asyncio.Event()
        self._headers = {"X-QW-Api-Key": config.api_key}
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
        host = self.config.host.rstrip("/")
        async with httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT, transport=self._transport
        ) as client:
            now = await self._get(client, host + QW_WEATHER_NOW)
            daily = await self._get(client, host + QW_DAILY)
        return _parse(now, daily)

    async def _get(self, client: httpx.AsyncClient, url: str) -> dict:
        response = await client.get(
            url, params={"location": self.config.location}, headers=self._headers
        )
        response.raise_for_status()
        data = response.json()
        if data.get("code") != "200":
            raise WeatherError(f"QWeather error code {data.get('code')}: {data.get('message')}")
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
        attributes = {**weather_attributes(entity_id), "updated_at": updated}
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


def _parse(now: dict, daily: dict) -> dict[str, object]:
    now_data = now.get("now", {})
    daily_data = daily.get("daily", [{}])
    today = daily_data[0] if daily_data else {}

    return {
        "temperature": _parse_number(now_data.get("temp")),
        "feels_like": _parse_number(now_data.get("feelsLike")),
        "humidity": _parse_number(now_data.get("humidity")),
        "wind_speed": _parse_number(now_data.get("windSpeed")),
        "wind_dir": now_data.get("windDir"),
        "condition": condition_label(now_data.get("icon")),
        "condition_code": now_data.get("icon"),
        "today_high": _parse_number(today.get("tempMax")),
        "today_low": _parse_number(today.get("tempMin")),
        "today_condition": condition_label(today.get("iconDay")),
        "today_condition_code": today.get("iconDay"),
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
