"""Tests for the QWeather client, parsing and entity publishing."""

from __future__ import annotations

import httpx

from app.config import WeatherConfig
from app.state import Entity, StateStore
from app.weather import WeatherPoller, _parse, condition_label, weather_attributes


def test_condition_label_known_and_unknown():
    assert condition_label("100") == "sunny"
    assert condition_label("306") == "moderate-rain"
    assert condition_label("999") == "unknown"
    assert condition_label(None) == "unknown"
    assert condition_label("bogus") == "unknown"


def test_parse_now_and_daily():
    now = {
        "now": {
            "temp": "25.3",
            "feelsLike": "24.1",
            "humidity": "62",
            "windSpeed": "12",
            "windDir": "N",
            "icon": "100",
        }
    }
    daily = {"daily": [{"tempMax": "31", "tempMin": "18", "iconDay": "305"}]}

    parsed = _parse(now, daily)

    assert parsed["temperature"] == 25.3
    assert parsed["feels_like"] == 24.1
    assert parsed["humidity"] == 62
    assert parsed["wind_speed"] == 12.0
    assert parsed["wind_dir"] == "N"
    assert parsed["condition"] == "sunny"
    assert parsed["today_high"] == 31.0
    assert parsed["today_low"] == 18.0
    assert parsed["today_condition"] == "light-rain"


def test_parse_missing_fields():
    parsed = _parse({}, {})
    assert parsed["temperature"] is None
    assert parsed["condition"] == "unknown"
    assert parsed["today_high"] is None


async def test_poller_publishes_entities():
    store = StateStore()
    for entity_id in (
        "sensor.weather_temperature",
        "sensor.weather_humidity",
        "sensor.weather_condition",
    ):
        store.add(Entity(entity_id=entity_id, name=entity_id, domain="sensor"))

    now_body = {
        "code": "200",
        "now": {"temp": "21", "feelsLike": "20", "humidity": "55", "windSpeed": "8", "icon": "100"},
    }
    daily_body = {
        "code": "200",
        "daily": [{"tempMax": "25", "tempMin": "14", "iconDay": "305"}],
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/weather/now"):
            return httpx.Response(200, json=now_body)
        return httpx.Response(200, json=daily_body)

    poller = WeatherPoller(WeatherConfig(api_key="k", location="101010100"), store)
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    temp = store.get("sensor.weather_temperature")
    assert temp is not None
    assert temp.state == 21.0
    assert temp.available is True
    assert temp.attributes["unit_of_measurement"] == "°C"
    hum = store.get("sensor.weather_humidity")
    assert hum is not None
    assert hum.state == 55
    assert hum.attributes["unit_of_measurement"] == "%"
    cond = store.get("sensor.weather_condition")
    assert cond is not None
    assert cond.state == "sunny"
    assert cond.attributes["device"] == "weather"
    assert "unit_of_measurement" not in cond.attributes
    options = cond.attributes["options"]
    assert {"value": "sunny", "label": "Sunny"} in options
    assert {"value": "moderate-rain", "label": "Moderate rain"} in options
    assert len({entry["value"] for entry in options}) == len(options)


def test_weather_options_available_before_fetch():
    for entity_id in ("sensor.weather_condition", "sensor.weather_today_condition"):
        options = weather_attributes(entity_id)["options"]
        values = {entry["value"] for entry in options}
        # The choices cover every value the provider's decoder can publish.
        assert {condition_label(str(code)) for code in range(1000)} <= values
    assert "options" not in weather_attributes("sensor.weather_temperature")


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


async def test_poller_uses_custom_host():
    store = StateStore()
    store.add(Entity(entity_id="sensor.weather_temperature", name="T", domain="sensor"))

    seen_hosts = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.path.endswith("/weather/now"):
            return httpx.Response(
                200, json={"code": "200", "now": {"temp": "21", "icon": "100"}}
            )
        return httpx.Response(
            200,
            json={
                "code": "200",
                "daily": [{"tempMax": "25", "iconDay": "100"}],
            },
        )

    poller = WeatherPoller(
        WeatherConfig(
            api_key="k",
            location="101010100",
            host="https://p22tut8q6v.re.qweatherapi.com",
        ),
        store,
    )
    poller._transport = httpx.MockTransport(handler)

    await poller.poll_once()

    assert seen_hosts == ["p22tut8q6v.re.qweatherapi.com", "p22tut8q6v.re.qweatherapi.com"]
    assert store.get("sensor.weather_temperature").state == 21.0
