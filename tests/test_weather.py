"""Tests for the qc-meteo weather client, parsing and entity publishing."""

from __future__ import annotations

import httpx

from app.config import WeatherConfig
from app.state import Entity, StateStore
from app.weather import WeatherPoller, _parse_forecast, _parse_weather, condition_label


def test_condition_label_known_and_unknown():
    assert condition_label("sunny") == "sunny"
    assert condition_label("light_rain") == "light-rain"
    assert condition_label(63) == "moderate-rain"
    assert condition_label("999") == "unknown"
    assert condition_label(None) == "unknown"
    assert condition_label("bogus") == "bogus"


def test_parse_weather_now_and_daily():
    data = {
        "location": {"display_name": "北京市"},
        "now": {
            "temp": 25.3,
            "feels_like": 24.1,
            "humidity": 62,
            "wind_speed": 3.0,
            "wind_dir": "北风",
            "icon": "sunny",
            "weather_code": 0,
        },
        "daily": [
            {
                "temp_max": 31,
                "temp_min": 18,
                "icon": "light_rain",
                "weather_code": 61,
            }
        ],
    }

    parsed = _parse_weather(data)

    assert parsed["temperature"] == 25.3
    assert parsed["feels_like"] == 24.1
    assert parsed["humidity"] == 62
    assert parsed["wind_speed"] == 10.8
    assert parsed["wind_dir"] == "北风"
    assert parsed["condition"] == "sunny"
    assert parsed["today_high"] == 31.0
    assert parsed["today_low"] == 18.0
    assert parsed["today_condition"] == "light-rain"


def test_parse_weather_missing_fields():
    parsed = _parse_weather({"now": {"time": "2026-01-01T00:00"}, "daily": [{}]})
    assert parsed["temperature"] is None
    assert parsed["condition"] == "unknown"
    assert parsed["today_high"] is None


def test_parse_forecast_fills_snapshot():
    parsed = _parse_forecast(
        {
            "utc_offset_seconds": 28800,
            "hourly": {
                "time": ["2000-01-01T00:00"],
                "temperature_2m": [3.5],
                "apparent_temperature": [1.0],
                "relative_humidity_2m": [74],
                "wind_speed_10m": [2.0],
                "weather_code": [2],
            },
            "daily": {
                "temperature_2m_max": [6.0],
                "temperature_2m_min": [-1.0],
                "weather_code": [61],
            },
        }
    )

    assert parsed["temperature"] == 3.5
    assert parsed["feels_like"] == 1.0
    assert parsed["humidity"] == 74
    assert parsed["wind_speed"] == 7.2
    assert parsed["condition"] == "cloudy"
    assert parsed["today_high"] == 6.0
    assert parsed["today_low"] == -1.0
    assert parsed["today_condition"] == "light-rain"


async def test_poller_publishes_entities():
    store = StateStore()
    for entity_id in (
        "sensor.weather_temperature",
        "sensor.weather_humidity",
        "sensor.weather_condition",
    ):
        store.add(Entity(entity_id=entity_id, name=entity_id, domain="sensor"))

    weather_body = {
        "now": {
            "temp": 21,
            "feels_like": 20,
            "humidity": 55,
            "wind_speed": 2.0,
            "icon": "sunny",
        },
        "daily": [{"temp_max": 25, "temp_min": 14, "icon": "light_rain"}],
    }
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=weather_body)

    poller = WeatherPoller(WeatherConfig(api_key="k", location="101010100"), store)
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    assert seen["path"] == "/api/v1/meteo/weather"
    assert seen["auth"] == "Bearer k"
    assert seen["params"]["city"] == "101010100"

    temp = store.get("sensor.weather_temperature")
    assert temp is not None
    assert temp.state == 21.0
    assert temp.available is True
    assert temp.attributes["unit_of_measurement"] == "°C"
    hum = store.get("sensor.weather_humidity")
    assert hum is not None
    assert hum.state == 55.0
    assert hum.attributes["unit_of_measurement"] == "%"
    cond = store.get("sensor.weather_condition")
    assert cond is not None
    assert cond.state == "sunny"
    assert cond.attributes["device"] == "weather"
    assert "unit_of_measurement" not in cond.attributes


async def test_poller_marks_unavailable_on_failure():
    store = StateStore()
    store.add(Entity(entity_id="sensor.weather_temperature", name="T", domain="sensor"))

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={})

    poller = WeatherPoller(WeatherConfig(api_key="k", location="101010100"), store)
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    temp = store.get("sensor.weather_temperature")
    assert temp is not None
    assert temp.available is False


async def test_poller_uses_custom_host_and_coordinates():
    store = StateStore()
    store.add(Entity(entity_id="sensor.weather_temperature", name="T", domain="sensor"))

    seen_hosts = []
    seen_params = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        seen_params.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "now": {"temp": 21, "icon": "sunny"},
                "daily": [{"temp_max": 25, "icon": "sunny"}],
            },
        )

    poller = WeatherPoller(
        WeatherConfig(
            api_key="k",
            location="39.905,116.4053",
            host="https://meteo.example.test",
        ),
        store,
    )
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    assert seen_hosts == ["meteo.example.test"]
    assert seen_params["latitude"] == "39.905"
    assert seen_params["longitude"] == "116.4053"
    assert "city" not in seen_params
    assert store.get("sensor.weather_temperature").state == 21.0


async def test_poller_falls_back_to_forecast_endpoint():
    store = StateStore()
    store.add(Entity(entity_id="sensor.weather_temperature", name="T", domain="sensor"))
    store.add(Entity(entity_id="sensor.weather_condition", name="C", domain="sensor"))

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/meteo/weather":
            return httpx.Response(500, text="Internal Server Error")
        return httpx.Response(
            200,
            json={
                "utc_offset_seconds": 28800,
                "hourly": {
                    "time": ["2000-01-01T00:00"],
                    "temperature_2m": [12.0],
                    "weather_code": [61],
                },
                "daily": {
                    "temperature_2m_max": [15.0],
                    "temperature_2m_min": [5.0],
                    "weather_code": [61],
                },
            },
        )

    poller = WeatherPoller(WeatherConfig(api_key="k", location="101010100"), store)
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    temp = store.get("sensor.weather_temperature")
    assert temp is not None
    assert temp.state == 12.0
    assert temp.available is True
    assert store.get("sensor.weather_condition").state == "light-rain"
