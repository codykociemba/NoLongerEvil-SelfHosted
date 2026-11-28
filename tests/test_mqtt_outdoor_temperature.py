"""Tests for the Home Assistant outdoor temperature sensor."""

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nolongerevil.integrations.integration_manager import IntegrationManager
from nolongerevil.integrations.mqtt.mqtt_integration import MqttIntegration
from nolongerevil.lib.types import DeviceObject, IntegrationConfig, WeatherData
from nolongerevil.services.weather_service import WeatherService

SERIAL = "02AA01AB471205C0"
TOPIC = f"nolongerevil/{SERIAL}/ha/outdoor_temperature"


def make_config() -> IntegrationConfig:
    now = datetime.now()
    return IntegrationConfig(
        user_id="homeassistant",
        type="mqtt",
        enabled=True,
        config={"topicPrefix": "nolongerevil", "homeAssistantDiscovery": True},
        created_at=now,
        updated_at=now,
    )


def make_state_service(device_values: dict[str, Any] | None = None) -> MagicMock:
    state_service = MagicMock()
    state_service.get_all_serials.return_value = [SERIAL]
    objects = {
        "device.": DeviceObject(
            SERIAL, f"device.{SERIAL}", 1, 1, device_values or {}, datetime.now()
        ),
        "shared.": DeviceObject(SERIAL, f"shared.{SERIAL}", 1, 1, {}, datetime.now()),
    }
    state_service.get_object_by_prefix.side_effect = lambda _s, prefix: objects.get(prefix)
    state_service.get_object.return_value = None
    return state_service


def published(client: AsyncMock) -> dict[str, Any]:
    return {c.args[0]: c.args[1] for c in client.publish.await_args_list}


def make_weather_service(data: dict[str, Any] | None, fetched: dict[str, Any] | None = None):
    storage = AsyncMock()
    cached = (
        WeatherData(
            postal_code="ip",
            country="auto",
            fetched_at=datetime.now() - timedelta(hours=1),
            data=data,
        )
        if data is not None
        else None
    )
    storage.get_latest_cached_weather = AsyncMock(return_value=cached)
    storage.get_cached_weather = AsyncMock(return_value=cached)
    storage.cache_weather = AsyncMock()
    service = WeatherService(storage)
    service._fetch_weather = AsyncMock(return_value=fetched)  # type: ignore[method-assign]
    return service, storage


class TestOutdoorTemperatureFromWeather:
    async def test_publishes_fresh_weather_for_cached_location(self) -> None:
        weather, _ = make_weather_service(
            {"94040,US": {"current": {"temp_c": 11.1}}},
            fetched={"94040,US": {"current": {"temp_c": 21.7}}},
        )
        integration = MqttIntegration(make_config(), make_state_service(), weather_service=weather)
        client = AsyncMock()

        await integration._publish_outdoor_temperature(client)

        assert published(client)[TOPIC] == "21.7"
        weather._fetch_weather.assert_awaited_once_with("query=94040,US")

    async def test_postal_code_with_space_is_encoded(self) -> None:
        weather, _ = make_weather_service(
            {"A1B 2C3,CA": {"current": {"temp_c": 1}}},
            fetched={"A1B 2C3,CA": {"current": {"temp_c": 2}}},
        )

        assert await weather.get_outdoor_temperature_c() == 2.0
        weather._fetch_weather.assert_awaited_once_with("query=A1B%202C3,CA")

    async def test_zero_celsius_is_published(self) -> None:
        weather, _ = make_weather_service(
            {"94040,US": {"current": {"temp_c": 5}}},
            fetched={"94040,US": {"current": {"temp_c": 0}}},
        )
        integration = MqttIntegration(make_config(), make_state_service(), weather_service=weather)
        client = AsyncMock()

        await integration._publish_outdoor_temperature(client)

        assert published(client)[TOPIC] == "0.0"

    async def test_nothing_published_without_known_location(self) -> None:
        weather, _ = make_weather_service(None)
        integration = MqttIntegration(make_config(), make_state_service(), weather_service=weather)
        client = AsyncMock()

        await integration._publish_outdoor_temperature(client)

        assert TOPIC not in published(client)
        weather._fetch_weather.assert_not_awaited()

    async def test_unkeyed_payload_does_not_query_without_location(self) -> None:
        weather, _ = make_weather_service({"current": {"temp_c": 20}})

        assert await weather.get_outdoor_temperature_c() is None
        weather._fetch_weather.assert_not_awaited()

    async def test_stale_cache_used_when_fetch_fails(self) -> None:
        weather, _ = make_weather_service({"94040,US": {"current": {"temp_c": 11.1}}})

        assert await weather.get_outdoor_temperature_c() == 11.1

    async def test_device_bucket_fields_are_not_published(self) -> None:
        integration = MqttIntegration(
            make_config(),
            make_state_service({"outdoor_temperature": 11.1, "outside_temperature": 11.1}),
        )
        integration._publish_discovery = AsyncMock()  # type: ignore[method-assign]
        client = AsyncMock()

        await integration._publish_ha_state(client, SERIAL)

        assert TOPIC not in published(client)


class TestWiring:
    def test_manager_passes_weather_service(self) -> None:
        weather = MagicMock()
        manager = IntegrationManager(
            MagicMock(), make_state_service(), MagicMock(), weather_service=weather
        )

        integration = manager._instantiate_integration(make_config())

        assert isinstance(integration, MqttIntegration)
        assert integration._weather_service is weather


@pytest.mark.asyncio
async def test_latest_cached_weather_returns_most_recent(sqlmodel_service) -> None:
    older = WeatherData("ip", "auto", datetime.now() - timedelta(hours=2), {"a": 1})
    newer = WeatherData("94040", "US", datetime.now(), {"b": 2})
    await sqlmodel_service.cache_weather(older)
    await sqlmodel_service.cache_weather(newer)

    latest = await sqlmodel_service.get_latest_cached_weather()

    assert latest is not None
    assert latest.postal_code == "94040"
    assert latest.data == {"b": 2}
