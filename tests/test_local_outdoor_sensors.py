"""Tests for using local outdoor temperature and humidity sensors over MQTT (issue #70)."""

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiomqtt
import pytest
from pydantic import ValidationError

from nolongerevil.config import settings
from nolongerevil.config.environment import Settings
from nolongerevil.integrations.mqtt.helpers import (
    outdoor_topic_problem,
    parse_outdoor_humidity,
    parse_outdoor_temperature,
)
from nolongerevil.integrations.mqtt.mqtt_integration import MqttIntegration
from nolongerevil.lib.types import IntegrationConfig, WeatherData
from nolongerevil.routes.control.registration import handle_mqtt_config
from nolongerevil.services.weather_service import WeatherService

SERIAL = "02AA01AB471205C0"
SENSOR_TOPIC = "home/outdoor/temperature"
HUMIDITY_TOPIC = "home/outdoor/humidity"
HA_TOPIC = f"nolongerevil/{SERIAL}/ha/outdoor_temperature"
LOCATION = "94040,US"


def weather_payload(temp_c: float, temp_f: float) -> dict[str, Any]:
    return {
        LOCATION: {
            "current": {
                "temp_c": temp_c,
                "temp_f": temp_f,
                "humidity": 40,
                "condition": "Sunny",
            },
            "forecast": {"daily": [{"temp_high_c": 21.1}]},
        }
    }


def make_weather_service(data: dict[str, Any] | None = None) -> WeatherService:
    storage = AsyncMock()
    cached = (
        WeatherData(
            postal_code="ip",
            country="auto",
            fetched_at=datetime.now(),
            data=data,
        )
        if data is not None
        else None
    )
    storage.get_cached_weather = AsyncMock(return_value=cached)
    storage.get_latest_cached_weather = AsyncMock(return_value=cached)
    storage.cache_weather = AsyncMock()
    service = WeatherService(storage)
    service._fetch_weather = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return service


def make_integration(
    weather: WeatherService | None,
    topic: str | None = SENSOR_TOPIC,
    unit: str | None = None,
    humidity_topic: str | None = HUMIDITY_TOPIC,
) -> MqttIntegration:
    config: dict[str, Any] = {"topicPrefix": "nolongerevil", "homeAssistantDiscovery": True}
    if topic:
        config["outdoorTemperatureTopic"] = topic
    if humidity_topic:
        config["outdoorHumidityTopic"] = humidity_topic
    if unit:
        config["outdoorTemperatureUnit"] = unit
    now = datetime.now()
    state_service = MagicMock()
    state_service.get_all_serials.return_value = [SERIAL]
    return MqttIntegration(
        IntegrationConfig(
            user_id="homeassistant",
            type="mqtt",
            enabled=True,
            config=config,
            created_at=now,
            updated_at=now,
        ),
        state_service,
        weather_service=weather,
    )


def message(topic: str, payload: bytes) -> aiomqtt.Message:
    return aiomqtt.Message(
        topic=topic, payload=payload, qos=0, retain=False, mid=1, properties=None
    )


def published(client: AsyncMock) -> dict[str, Any]:
    return {c.args[0]: c.args[1] for c in client.publish.await_args_list}


class TestParseOutdoorTemperature:
    def test_number(self) -> None:
        assert parse_outdoor_temperature("12.5") == 12.5
        assert parse_outdoor_temperature(" -3 \n") == -3.0

    def test_zero(self) -> None:
        assert parse_outdoor_temperature("0") == 0.0

    def test_fahrenheit_is_converted(self) -> None:
        assert parse_outdoor_temperature("50", "F") == pytest.approx(10.0)

    @pytest.mark.parametrize("payload", ["unavailable", "unknown", "", "nan", "inf", '{"t": 1}'])
    def test_unusable_payloads(self, payload: str) -> None:
        assert parse_outdoor_temperature(payload) is None

    def test_implausible_readings(self) -> None:
        assert parse_outdoor_temperature("85") is None  # 85 °C: a sensor fault
        assert parse_outdoor_temperature("-100") is None
        assert parse_outdoor_temperature("85", "F") == pytest.approx(29.444, abs=0.001)


class TestParseOutdoorHumidity:
    def test_number(self) -> None:
        assert parse_outdoor_humidity("63.4") == 63.4
        assert parse_outdoor_humidity("0") == 0.0
        assert parse_outdoor_humidity("100") == 100.0

    @pytest.mark.parametrize("payload", ["unavailable", "", "nan", "-1", "100.5", "inf"])
    def test_unusable_payloads(self, payload: str) -> None:
        assert parse_outdoor_humidity(payload) is None


class TestWeatherServiceOverride:
    async def test_fresh_reading_replaces_current_temperature(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        weather.set_local_outdoor_temperature(10.0)

        data = await weather.get_weather(query_string=f"query={LOCATION}")

        assert data is not None
        current = data[LOCATION]["current"]
        assert current["temp_c"] == 10.0
        assert current["temp_f"] == 50.0
        assert current["humidity"] == 40  # no local humidity: the weather service's
        assert current["condition"] == "Sunny"
        assert data[LOCATION]["forecast"] == {"daily": [{"temp_high_c": 21.1}]}

    async def test_cached_response_is_not_modified(self) -> None:
        payload = weather_payload(15.0, 59.0)
        weather = make_weather_service(payload)
        weather.set_local_outdoor_temperature(10.0)

        await weather.get_weather()

        assert payload[LOCATION]["current"]["temp_c"] == 15.0
        assert payload[LOCATION]["current"]["temp_f"] == 59.0

    async def test_no_temp_f_added_when_upstream_has_none(self) -> None:
        weather = make_weather_service({LOCATION: {"current": {"temp_c": 15.0}}})
        weather.set_local_outdoor_temperature(10.0)

        data = await weather.get_weather()

        assert data == {LOCATION: {"current": {"temp_c": 10.0}}}

    async def test_stale_reading_falls_back_to_weather_service(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        with patch("nolongerevil.services.weather_service.time.monotonic", return_value=1000.0):
            weather.set_local_outdoor_temperature(10.0)
        later = 1000.0 + settings.outdoor_sensor_max_age_seconds + 1
        with patch("nolongerevil.services.weather_service.time.monotonic", return_value=later):
            data = await weather.get_weather()
            assert weather.get_local_outdoor_temperature_c() is None

        assert data is not None
        assert data[LOCATION]["current"]["temp_c"] == 15.0

    async def test_dropped_reading_falls_back_at_once(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        weather.set_local_outdoor_temperature(10.0)
        weather.set_local_outdoor_temperature(None)

        data = await weather.get_weather()

        assert data is not None
        assert data[LOCATION]["current"]["temp_c"] == 15.0

    async def test_override_applies_to_stale_cache_after_fetch_failure(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        cached = await weather._storage.get_cached_weather("ip", "auto")
        cached.fetched_at = datetime.now() - timedelta(hours=2)
        weather.set_local_outdoor_temperature(-2.5)

        data = await weather.get_weather()

        assert data is not None
        assert data[LOCATION]["current"]["temp_c"] == -2.5

    async def test_outdoor_sensor_uses_local_reading_without_location(self) -> None:
        weather = make_weather_service(None)
        weather.set_local_outdoor_temperature(7.25)

        assert await weather.get_outdoor_temperature_c() == 7.25
        weather._storage.get_latest_cached_weather.assert_not_awaited()


class TestHumidityOverride:
    async def test_fresh_humidity_replaces_current_humidity(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        weather.set_local_outdoor_humidity(72.6)

        data = await weather.get_weather()

        assert data is not None
        current = data[LOCATION]["current"]
        assert current["humidity"] == 73
        assert current["temp_c"] == 15.0  # temperature untouched

    async def test_humidity_and_temperature_together(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        weather.set_local_outdoor_temperature(10.0)
        weather.set_local_outdoor_humidity(55)

        data = await weather.get_weather()

        assert data is not None
        assert data[LOCATION]["current"]["temp_c"] == 10.0
        assert data[LOCATION]["current"]["humidity"] == 55

    async def test_stale_humidity_falls_back(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        with patch("nolongerevil.services.weather_service.time.monotonic", return_value=1000.0):
            weather.set_local_outdoor_humidity(90)
        later = 1000.0 + settings.outdoor_sensor_max_age_seconds + 1
        with patch("nolongerevil.services.weather_service.time.monotonic", return_value=later):
            data = await weather.get_weather()

        assert data is not None
        assert data[LOCATION]["current"]["humidity"] == 40

    async def test_humidity_message(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        integration = make_integration(weather)
        client = AsyncMock()

        await integration._handle_message(client, message(HUMIDITY_TOPIC, b"81"))

        assert weather.get_local_outdoor_humidity() == 81.0
        assert weather.get_local_outdoor_temperature_c() is None
        client.publish.assert_not_awaited()

    async def test_unavailable_humidity_drops_reading(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather)
        await integration._handle_message(AsyncMock(), message(HUMIDITY_TOPIC, b"81"))

        await integration._handle_message(AsyncMock(), message(HUMIDITY_TOPIC, b"unavailable"))

        assert weather.get_local_outdoor_humidity() is None

    async def test_subscribes_to_humidity_topic_alone(self) -> None:
        integration = make_integration(make_weather_service(), topic=None)
        client = AsyncMock()

        await integration._subscribe_to_commands(client)

        topics = [c.args[0] for c in client.subscribe.await_args_list]
        assert HUMIDITY_TOPIC in topics
        assert SENSOR_TOPIC not in topics


class TestMqttIntegration:
    async def test_subscribes_to_sensor_topic(self) -> None:
        integration = make_integration(make_weather_service())
        client = AsyncMock()

        await integration._subscribe_to_commands(client)

        assert SENSOR_TOPIC in [c.args[0] for c in client.subscribe.await_args_list]

    async def test_not_subscribed_without_topic(self) -> None:
        integration = make_integration(make_weather_service(), topic=None)
        client = AsyncMock()

        await integration._subscribe_to_commands(client)

        assert SENSOR_TOPIC not in [c.args[0] for c in client.subscribe.await_args_list]

    async def test_reading_reaches_weather_and_ha_sensor(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        integration = make_integration(weather)
        client = AsyncMock()

        await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))

        assert weather.get_local_outdoor_temperature_c() == 11.5
        assert published(client)[HA_TOPIC] == "11.5"

    async def test_fahrenheit_sensor(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather, unit="F")

        await integration._handle_message(AsyncMock(), message(SENSOR_TOPIC, b"50"))

        assert weather.get_local_outdoor_temperature_c() == pytest.approx(10.0)

    async def test_unavailable_falls_back_to_weather_service(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        weather._fetch_weather = AsyncMock(  # type: ignore[method-assign]
            return_value=weather_payload(15.0, 59.0)
        )
        integration = make_integration(weather)
        client = AsyncMock()
        await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))

        await integration._handle_message(client, message(SENSOR_TOPIC, b"unavailable"))

        assert weather.get_local_outdoor_temperature_c() is None
        assert published(client)[HA_TOPIC] == "15.0"

    async def test_wildcard_topic(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather, topic="home/+/temperature")

        await integration._handle_message(AsyncMock(), message("home/outdoor/temperature", b"4"))

        assert weather.get_local_outdoor_temperature_c() == 4.0


class TestTopicFilters:
    def test_valid_filters(self) -> None:
        assert outdoor_topic_problem("home/outdoor/temperature", "nolongerevil") is None
        assert outdoor_topic_problem("home/+/temperature", "nolongerevil") is None
        assert outdoor_topic_problem("weather/#", "nolongerevil") is None

    @pytest.mark.parametrize("topic", ["home/#/temperature", "home/out+door", "", "a/#/"])
    def test_invalid_filters(self, topic: str) -> None:
        assert outdoor_topic_problem(topic, "nolongerevil") is not None

    @pytest.mark.parametrize("topic", ["nolongerevil/outdoor", "nolongerevil/+/ha/#"])
    def test_filters_in_own_namespace(self, topic: str) -> None:
        problem = outdoor_topic_problem(topic, "nolongerevil")
        assert problem is not None
        assert "topic prefix" in problem

    def test_other_prefix_with_same_start_is_fine(self) -> None:
        assert outdoor_topic_problem("nolongerevil-sensors/temp", "nolongerevil") is None


class TestFeedbackAndFailures:
    async def test_own_published_temperature_is_not_a_reading(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        integration = make_integration(weather, topic="+/+/ha/outdoor_temperature")
        client = AsyncMock()

        await integration._handle_message(client, message(HA_TOPIC, b"11.5"))

        assert weather.get_local_outdoor_temperature_c() is None
        client.publish.assert_not_awaited()

    async def test_catch_all_filter_ignores_own_state_topics(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather, topic="#", humidity_topic=None)

        await integration._handle_message(
            AsyncMock(), message(f"nolongerevil/{SERIAL}/ha/current_temperature", b"21")
        )

        assert weather.get_local_outdoor_temperature_c() is None

    async def test_filter_under_prefix_is_ignored(self) -> None:
        integration = make_integration(make_weather_service(), topic="nolongerevil/outdoor")

        assert integration._outdoor_temperature_topic is None

    async def test_invalid_filter_does_not_stop_command_handling(self) -> None:
        integration = make_integration(make_weather_service(), topic="home/#/temperature")
        client = AsyncMock()

        await integration._subscribe_to_commands(client)
        await integration._handle_message(client, message("home/x/temperature", b"4"))

        subscribed = [c.args[0] for c in client.subscribe.await_args_list]
        assert "home/#/temperature" not in subscribed
        assert HUMIDITY_TOPIC in subscribed
        assert "nolongerevil/+/+/set" in subscribed

    async def test_failed_sensor_subscription_is_isolated(self) -> None:
        integration = make_integration(make_weather_service())
        client = AsyncMock()

        async def subscribe(topic: str) -> None:
            if topic == SENSOR_TOPIC:
                raise aiomqtt.MqttError("rejected")

        client.subscribe.side_effect = subscribe

        await integration._subscribe_to_commands(client)

        subscribed = [c.args[0] for c in client.subscribe.await_args_list]
        assert HUMIDITY_TOPIC in subscribed

    async def test_unknown_published_when_there_is_no_fallback(self) -> None:
        weather = make_weather_service()  # no location, so no weather service temperature
        integration = make_integration(weather)
        client = AsyncMock()
        await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))
        assert published(client)[HA_TOPIC] == "11.5"

        await integration._handle_message(client, message(SENSOR_TOPIC, b"unavailable"))

        assert published(client)[HA_TOPIC] == "None"
        assert integration._outdoor_expiry_task is None

    async def test_expired_reading_refreshes_ha_sensor(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather)
        client = AsyncMock()
        integration._active_client = client
        integration._connected = True
        with patch("nolongerevil.services.weather_service.time.monotonic", return_value=1000.0):
            await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))
        task = integration._outdoor_expiry_task
        assert task is not None
        task.cancel()

        later = 1000.0 + settings.outdoor_sensor_max_age_seconds + 1
        with (
            patch("nolongerevil.services.weather_service.time.monotonic", return_value=later),
            patch.object(asyncio, "sleep", AsyncMock()) as sleep,
        ):
            await integration._refresh_after_expiry()

        sleep.assert_awaited_once_with(settings.outdoor_sensor_max_age_seconds + 1)
        assert published(client)[HA_TOPIC] == "None"

    async def test_new_reading_restarts_expiry_timer(self) -> None:
        integration = make_integration(make_weather_service())
        client = AsyncMock()
        await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))
        first = integration._outdoor_expiry_task

        await integration._handle_message(client, message(SENSOR_TOPIC, b"12"))
        await asyncio.sleep(0)

        assert first is not None and first.cancelled()
        second = integration._outdoor_expiry_task
        assert second is not None and not second.done()
        await integration.shutdown()
        assert second.cancelled()


SOURCE_TOPIC = f"nolongerevil/{SERIAL}/ha/outdoor_temperature_source"
SERIAL_2 = "02AA01AB471205C1"
HA_TOPIC_2 = f"nolongerevil/{SERIAL_2}/ha/outdoor_temperature"
SOURCE_TOPIC_2 = f"nolongerevil/{SERIAL_2}/ha/outdoor_temperature_source"


class TestRetainedTemperatureCleanup:
    async def test_local_reading_is_marked_before_it_is_published(self) -> None:
        integration = make_integration(make_weather_service())
        client = AsyncMock()

        await integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))

        topics = [c.args[0] for c in client.publish.await_args_list]
        assert topics.index(SOURCE_TOPIC) < topics.index(HA_TOPIC)
        assert published(client)[SOURCE_TOPIC] == "local"

    async def test_subscribes_to_markers_without_a_sensor(self) -> None:
        integration = make_integration(make_weather_service(), topic=None, humidity_topic=None)
        client = AsyncMock()

        await integration._subscribe_to_commands(client)

        subscribed = [c.args[0] for c in client.subscribe.await_args_list]
        assert "nolongerevil/+/ha/outdoor_temperature_source" in subscribed

    @pytest.mark.parametrize("topic", [SENSOR_TOPIC, None])
    async def test_marker_from_earlier_run_clears_reading(self, topic: str | None) -> None:
        # After a restart, with the sensor still configured or removed since:
        # the retained marker says the retained reading is local, and there is
        # neither a current reading nor a weather service value.
        integration = make_integration(make_weather_service(), topic=topic)
        client = AsyncMock()

        await integration._handle_message(client, message(SOURCE_TOPIC, b"local"))

        assert published(client)[HA_TOPIC] == "None"
        assert published(client)[SOURCE_TOPIC] == ""
        assert integration._local_outdoor_retained == set()

    async def test_marker_from_earlier_run_replaced_by_weather(self) -> None:
        weather = make_weather_service(weather_payload(15.0, 59.0))
        integration = make_integration(weather, topic=None)
        client = AsyncMock()

        await integration._handle_message(client, message(SOURCE_TOPIC, b"local"))

        assert published(client)[HA_TOPIC] == "15.0"
        assert published(client)[SOURCE_TOPIC] == ""

    async def test_marker_echo_with_current_reading_publishes_nothing(self) -> None:
        integration = make_integration(make_weather_service())
        await integration._handle_message(AsyncMock(), message(SENSOR_TOPIC, b"11.5"))
        client = AsyncMock()

        await integration._handle_message(client, message(SOURCE_TOPIC, b"local"))

        client.publish.assert_not_awaited()

    async def test_nothing_published_without_marker_or_location(self) -> None:
        integration = make_integration(make_weather_service())
        client = AsyncMock()

        await integration._publish_outdoor_temperature(client)

        client.publish.assert_not_awaited()

    async def test_partial_publish_still_clears_published_device(self) -> None:
        weather = make_weather_service()
        integration = make_integration(weather)
        integration._state_service.get_all_serials.return_value = [SERIAL, SERIAL_2]  # type: ignore[attr-defined]
        weather.set_local_outdoor_temperature(11.5)
        failing = AsyncMock()

        async def publish(topic: str, *_args: Any, **_kwargs: Any) -> None:
            if topic == HA_TOPIC_2:
                raise aiomqtt.MqttError("disconnected")

        failing.publish.side_effect = publish
        with pytest.raises(aiomqtt.MqttError):
            await integration._publish_outdoor_temperature(failing)

        weather.set_local_outdoor_temperature(None)  # expired before a good refresh
        client = AsyncMock()
        await integration._publish_outdoor_temperature(client)

        assert published(client)[HA_TOPIC] == "None"
        assert published(client)[HA_TOPIC_2] == "None"  # marked before its failed publish
        assert integration._local_outdoor_retained == set()

    async def test_failed_clear_is_retried(self) -> None:
        integration = make_integration(make_weather_service())
        await integration._handle_message(AsyncMock(), message(SENSOR_TOPIC, b"11.5"))
        integration._weather_service.set_local_outdoor_temperature(None)  # type: ignore[union-attr]
        failing = AsyncMock()
        failing.publish.side_effect = aiomqtt.MqttError("disconnected")

        with pytest.raises(aiomqtt.MqttError):
            await integration._publish_outdoor_temperature(failing)
        client = AsyncMock()
        await integration._publish_outdoor_temperature(client)

        assert published(client)[HA_TOPIC] == "None"
        assert published(client)[SOURCE_TOPIC] == ""


class TestOutdoorPublishOrdering:
    async def test_markers_republished_after_cache_reset(self) -> None:
        # The connect path clears the marker cache (the broker may have lost
        # retained state); the next local publish must write the marker again.
        integration = make_integration(make_weather_service())
        await integration._handle_message(AsyncMock(), message(SENSOR_TOPIC, b"11.5"))
        integration._local_outdoor_retained.clear()
        client = AsyncMock()

        await integration._publish_outdoor_temperature(client)

        assert published(client)[SOURCE_TOPIC] == "local"
        assert published(client)[HA_TOPIC] == "11.5"

    async def test_slow_refresh_does_not_overwrite_newer_reading(self) -> None:
        weather = make_weather_service()  # no fallback
        integration = make_integration(weather)
        client = AsyncMock()
        integration._local_outdoor_retained.add(SERIAL)  # an older local reading is retained
        release = asyncio.Event()
        original = weather.get_outdoor_temperature_c

        async def slow_lookup() -> float | None:
            result = await original()  # None: no local reading, no location
            await release.wait()
            return result

        weather.get_outdoor_temperature_c = slow_lookup  # type: ignore[method-assign]
        refresh = asyncio.create_task(integration._publish_outdoor_temperature(client))
        await asyncio.sleep(0)
        sensor = asyncio.create_task(
            integration._handle_message(client, message(SENSOR_TOPIC, b"11.5"))
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(refresh, sensor)

        assert published(client)[HA_TOPIC] == "11.5"
        # Already marked, so the marker is neither removed nor rewritten, and no
        # stale "None" goes out.
        assert SOURCE_TOPIC not in published(client)
        assert "None" not in [c.args[1] for c in client.publish.await_args_list]
        assert integration._local_outdoor_retained == {SERIAL}
        await integration.shutdown()


class TestRegistration:
    @staticmethod
    def request(body: dict[str, Any]) -> MagicMock:
        req = MagicMock()
        req.json = AsyncMock(return_value=body)
        return req

    @pytest.mark.parametrize(
        ("key", "topic"),
        [
            ("outdoorTemperatureTopic", "home/#/temperature"),
            ("outdoorHumidityTopic", "nolongerevil/humidity"),
            ("outdoorHumidityTopic", 5),
        ],
    )
    async def test_rejects_unusable_topics(self, key: str, topic: Any) -> None:
        response = await handle_mqtt_config(
            self.request({"brokerUrl": "mqtt://broker:1883", key: topic})
        )

        assert response.status == 400
        assert key in json.loads(response.text or "")["message"]


class TestSettings:
    def test_defaults(self) -> None:
        s = Settings()
        assert s.mqtt_outdoor_humidity_topic is None
        assert s.mqtt_outdoor_temperature_topic is None
        assert s.mqtt_outdoor_temperature_unit == "C"
        assert s.outdoor_sensor_max_age_seconds == 1800

    def test_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MQTT_OUTDOOR_TEMPERATURE_TOPIC", SENSOR_TOPIC)
        monkeypatch.setenv("MQTT_OUTDOOR_TEMPERATURE_UNIT", "F")
        s = Settings()
        assert s.mqtt_outdoor_temperature_topic == SENSOR_TOPIC
        assert s.mqtt_outdoor_temperature_unit == "F"

    def test_unit_is_validated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MQTT_OUTDOOR_TEMPERATURE_UNIT", "K")
        with pytest.raises(ValidationError):
            Settings()
