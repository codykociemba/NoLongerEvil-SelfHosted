"""MQTT integration for Home Assistant and other MQTT consumers.

Bidirectional bridge between device state and MQTT:

Outbound (device → MQTT):
- Receives device state changes via on_device_state_change() callback,
  called by the state service whenever a device object is upserted.
- Publishes HA state to {prefix}/{serial}/ha/state (JSON)
- Republishes HA discovery config on every state change (required because
  heat-cool mode changes the set of temperature topics the climate entity
  exposes)

Inbound (MQTT → device):
- Subscribes to three command topic patterns:
    {prefix}/+/+/set       — atomic raw bucket writes (e.g., .../device/set)
    {prefix}/+/+/+/set     — raw field writes (e.g., .../shared/target_temperature/set)
    {prefix}/+/ha/+/set    — HA-native commands (e.g., .../ha/mode/set)
- Dispatches commands via execute_command() from command.py, which merges
  into the correct bucket and pushes to the device via
  subscription_manager.notify_all_subscribers()

Eco mode:
- HA "eco" preset maps to set_away(True) → manual_eco_all in structure bucket
- Uses manual_eco_all instead of away because the firmware's schedule
  preconditioning reverts auto-eco but respects manual-eco.
"""

import asyncio
import contextlib
import json
import re
import ssl
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiomqtt

from nolongerevil.config import settings
from nolongerevil.integrations.base_integration import BaseIntegration
from nolongerevil.integrations.mqtt.consts import (
    ALL_TEMPERATURE_TOPIC_SUFFIXES,
    MODE_TEMPERATURE_TOPICS,
)
from nolongerevil.integrations.mqtt.helpers import (
    battery_voltage_to_percent,
    derive_hvac_action,
    get_fan_mode,
    get_preset_mode,
    is_device_away,
    is_eco_active,
    is_fan_running,
    is_own_topic,
    nest_mode_to_ha,
    outdoor_topic_problem,
    parse_outdoor_humidity,
    parse_outdoor_temperature,
)
from nolongerevil.integrations.mqtt.home_assistant_discovery import (
    get_all_discovery_configs,
    get_discovery_removal_topics,
)
from nolongerevil.integrations.mqtt.topic_builder import (
    build_availability_topic,
    build_state_topic,
    parse_object_key,
)
from nolongerevil.lib.consts import HaPreset
from nolongerevil.lib.logger import get_logger
from nolongerevil.lib.types import DeviceStateChange, IntegrationConfig
from nolongerevil.routes.control.command import CommandError, execute_command
from nolongerevil.utils.fan_timer import record_server_fan_timer

if TYPE_CHECKING:
    from nolongerevil.services.device_state_service import DeviceStateService
    from nolongerevil.services.subscription_manager import SubscriptionManager
    from nolongerevil.services.weather_service import WeatherService

logger = get_logger(__name__)


class MqttIntegration(BaseIntegration):
    """MQTT integration for publishing device state and receiving commands."""

    def __init__(
        self,
        config: IntegrationConfig,
        state_service: "DeviceStateService",
        subscription_manager: "SubscriptionManager | None" = None,
        availability_checker: Callable[[str], bool] | None = None,
        weather_service: "WeatherService | None" = None,
    ) -> None:
        """Initialize the MQTT integration.

        Args:
            config: Integration configuration
            state_service: Device state service
            subscription_manager: Subscription manager for pushing updates to devices
            availability_checker: Returns whether a device is currently connected.
                Used when (re)publishing availability after an MQTT (re)connect so a
                device that has stopped checking in is not reported as online.
            weather_service: Source of the outdoor temperature sensor, published
                on its own cadence rather than on device updates.
        """
        super().__init__(config)
        self._state_service = state_service
        self._subscription_manager = subscription_manager
        self._availability_checker = availability_checker
        self._weather_service = weather_service
        self._weather_task: asyncio.Task[None] | None = None
        self._outdoor_expiry_task: asyncio.Task[None] | None = None
        self._client: aiomqtt.Client | None = None
        self._active_client: aiomqtt.Client | None = None
        self._listener_task: asyncio.Task[None] | None = None
        self._connected = False
        self._last_discovery: dict[str, str] = {}
        self._last_state: dict[str, str] = {}

        # Parse configuration with TypeScript-matching defaults
        self._broker_url = self.get_config_value("brokerUrl", "mqtt://localhost:1883")
        self._topic_prefix = self.get_config_value("topicPrefix", "nest")
        self._discovery_prefix = self.get_config_value("discoveryPrefix", "homeassistant")
        self._username = self.get_config_value("username")
        self._password = self.get_config_value("password")
        self._ha_discovery = self.get_config_value("homeAssistantDiscovery", False)
        self._publish_raw = self.get_config_value("publishRaw", True)
        # Optional local outdoor sensor; its readings go to the weather service.
        self._outdoor_temperature_topic = self._sensor_topic("outdoorTemperatureTopic")
        self._outdoor_temperature_unit: str = self.get_config_value("outdoorTemperatureUnit", "C")
        self._outdoor_humidity_topic = self._sensor_topic("outdoorHumidityTopic")
        # Serials whose retained outdoor temperature may be a local sensor
        # reading. Mirrors the retained "local" markers on the broker (see
        # _outdoor_source_topic), which also restore it after a restart, even
        # if the sensor has been unconfigured since.
        self._local_outdoor_retained: set[str] = set()
        # Serializes outdoor temperature publishes (sensor messages, the periodic
        # refresh, expiry and marker handling), so a slow one can't overwrite a
        # newer one.
        self._outdoor_publish_lock = asyncio.Lock()

    def _sensor_topic(self, key: str) -> str | None:
        """Return a configured local sensor topic filter, or None if unset or unusable.

        An unusable filter is logged and ignored, so it can't stop the listener
        from handling thermostat commands.
        """
        topic_filter: str | None = self.get_config_value(key)
        if not topic_filter:
            return None
        problem = outdoor_topic_problem(topic_filter, self._topic_prefix)
        if problem:
            logger.error(f"Ignoring {key}: {problem}")
            return None
        return topic_filter

    async def initialize(self) -> None:
        """Initialize the MQTT connection."""
        try:
            await self._connect()
            if self._ha_discovery and self._weather_service:
                self._weather_task = asyncio.create_task(self._run_outdoor_temperature_loop())
            logger.info(f"MQTT integration initialized for {self._broker_url}")
        except Exception as e:
            logger.error(f"Failed to initialize MQTT integration: {e}")
            raise

    async def shutdown(self) -> None:
        """Shutdown the MQTT connection."""
        self._connected = False

        for task in (self._weather_task, self._outdoor_expiry_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._weather_task = None
        self._outdoor_expiry_task = None

        if self._listener_task:
            self._listener_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener_task
            self._listener_task = None

        self._client = None
        logger.info("MQTT integration shut down")

    async def _connect(self) -> None:
        """Establish MQTT connection."""
        parsed = urlparse(self._broker_url)

        hostname = parsed.hostname or "localhost"
        port = parsed.port or (8883 if parsed.scheme == "mqtts" else 1883)

        tls_context = None
        if parsed.scheme == "mqtts":
            tls_context = ssl.create_default_context()

        self._client = aiomqtt.Client(
            hostname=hostname,
            port=port,
            username=self._username,
            password=self._password,
            tls_context=tls_context,
        )

        self._listener_task = asyncio.create_task(self._run_client())

    async def _run_client(self) -> None:
        """Run the MQTT client and message listener."""
        while self.enabled:
            try:
                if self._client is None:
                    logger.error("MQTT client not initialized")
                    return
                async with self._client as client:
                    self._active_client = client
                    self._connected = True
                    self._last_discovery.clear()  # broker may have lost retained configs
                    self._last_state.clear()
                    # The broker may have lost the retained markers too; any it
                    # kept are delivered again on subscribe.
                    self._local_outdoor_retained.clear()
                    logger.info("MQTT connected")

                    # Subscribe to command topics
                    await self._subscribe_to_commands(client)

                    # Publish discovery and initial state for all known devices
                    if self._ha_discovery:
                        await self._publish_all_discoveries(client)

                    await self._publish_initial_state(client)

                    if self._ha_discovery:
                        await self._publish_outdoor_temperature(client)

                    # Listen for messages
                    async for message in client.messages:
                        try:
                            await self._handle_message(client, message)
                        except Exception:  # one bad command must not end the listener
                            logger.exception("Failed to handle MQTT message")

            except aiomqtt.MqttError as e:
                logger.error(f"MQTT connection error: {e}")
                self._connected = False
                self._active_client = None
                if self.enabled:
                    await asyncio.sleep(5)
            except asyncio.CancelledError:
                break

    async def _subscribe_to_commands(self, client: aiomqtt.Client) -> None:
        """Subscribe to command topics, and to the local outdoor sensor if set."""
        for topic in self._command_subscriptions():
            await client.subscribe(topic)
            logger.debug(f"Subscribed to {topic}")
        if self._weather_service:
            for what, sensor_topic in (
                ("temperature", self._outdoor_temperature_topic),
                ("humidity", self._outdoor_humidity_topic),
            ):
                if not sensor_topic:
                    continue
                # Optional: a failure here must not stop command handling.
                try:
                    await client.subscribe(sensor_topic)
                except (aiomqtt.MqttError, ValueError) as e:
                    logger.error(f"Could not subscribe to outdoor {what} topic {sensor_topic}: {e}")
                    continue
                logger.info(f"Using local outdoor {what} from {sensor_topic}")
            if self._ha_discovery:
                # Always, sensor configured or not: a local reading retained by
                # an earlier run must be cleared once it can't be renewed.
                try:
                    await client.subscribe(self._outdoor_source_topic("+"))
                except (aiomqtt.MqttError, ValueError) as e:
                    logger.error(f"Could not subscribe to outdoor temperature markers: {e}")

    def _command_subscriptions(self) -> list[str]:
        """Return the command topic filters to subscribe to.

        HA command topics (``{prefix}/{serial}/ha/{cmd}/set``) also match the raw
        filter ``{prefix}/+/+/+/set``. Subscribing to both makes the broker deliver
        every HA command twice (once per matching subscription), so the command is
        executed twice. Use only the raw filters when they cover everything we
        handle; ``_handle_message`` routes by topic shape.
        """
        prefix = self._topic_prefix
        if self._publish_raw:
            return [f"{prefix}/+/+/set", f"{prefix}/+/+/+/set"]
        if self._ha_discovery:
            return [f"{prefix}/+/ha/+/set"]
        return []

    async def _handle_message(
        self,
        client: aiomqtt.Client,
        message: aiomqtt.Message,
    ) -> None:
        """Handle incoming MQTT message."""
        topic = str(message.topic)
        raw_payload = message.payload
        if isinstance(raw_payload, (bytes, bytearray)):
            payload = raw_payload.decode()
        elif raw_payload:
            payload = str(raw_payload)
        else:
            payload = ""

        if self._ha_discovery and self._weather_service:
            serial = self._outdoor_source_serial(topic)
            if serial is not None:
                await self._handle_outdoor_source(client, serial, payload)
                return

        # Never take a sensor reading from our own namespace: a filter such as
        # "+/+/ha/outdoor_temperature" would otherwise feed the server's own
        # published temperature back to it, renewing it forever.
        if not is_own_topic(topic, self._topic_prefix):
            if self._outdoor_temperature_topic and message.topic.matches(
                self._outdoor_temperature_topic
            ):
                await self._handle_outdoor_temperature(client, payload)
                return
            if self._outdoor_humidity_topic and message.topic.matches(self._outdoor_humidity_topic):
                self._handle_outdoor_humidity(payload)
                return

        if not topic.endswith("/set"):
            return

        # Handle HA command topics. They arrive through the raw filter too, so
        # keep handling them when only publishRaw is on, as before.
        if "/ha/" in topic:
            if self._ha_discovery or self._publish_raw:
                await self._handle_ha_command(topic, payload)
            return

        # Handle raw command topics
        if self._publish_raw:
            await self._handle_raw_command(topic, payload)

    async def _handle_ha_command(self, topic: str, payload: str) -> None:
        """Handle Home Assistant formatted command."""
        prefix = self._topic_prefix
        escaped_prefix = re.escape(prefix)
        match = re.match(rf"^{escaped_prefix}/([^/]+)/ha/(.+)/set$", topic)
        if not match:
            logger.warning(f"Invalid HA command topic: {topic}")
            return

        serial, command = match.groups()
        logger.info(f"HA Command: {serial}/{command} = {payload}")

        device_obj = self._state_service.get_object_by_prefix(serial, "device.")
        shared_obj = self._state_service.get_object_by_prefix(serial, "shared.")

        if not device_obj or not shared_obj:
            logger.warning(f"Device {serial} not fully initialized")
            return

        if not self._subscription_manager:
            logger.warning(
                f"Cannot execute command '{command}' for {serial}: no subscription manager"
            )
            return

        try:
            if command == "mode":
                await execute_command(
                    self._state_service,
                    self._subscription_manager,
                    serial,
                    "set_mode",
                    payload,
                )

            elif command == "target_temperature":
                temp = float(payload)
                await execute_command(
                    self._state_service,
                    self._subscription_manager,
                    serial,
                    "set_temperature",
                    temp,
                )

            elif command == "target_temperature_low":
                temp = float(payload)
                await execute_command(
                    self._state_service,
                    self._subscription_manager,
                    serial,
                    "set_temperature",
                    {"low": temp},
                )

            elif command == "target_temperature_high":
                temp = float(payload)
                await execute_command(
                    self._state_service,
                    self._subscription_manager,
                    serial,
                    "set_temperature",
                    {"high": temp},
                )

            elif command == "fan_mode":
                await execute_command(
                    self._state_service,
                    self._subscription_manager,
                    serial,
                    "set_fan",
                    payload.lower(),
                )

            elif command == "preset":
                if payload.lower() == HaPreset.AWAY:
                    await execute_command(
                        self._state_service,
                        self._subscription_manager,
                        serial,
                        "set_away",
                        True,
                    )
                # HA always offers a "none" preset; treat it as leaving Eco.
                elif payload.lower() in (HaPreset.HOME, "none"):
                    await execute_command(
                        self._state_service,
                        self._subscription_manager,
                        serial,
                        "set_away",
                        False,
                    )
                elif payload.lower() == HaPreset.ECO:
                    await execute_command(
                        self._state_service,
                        self._subscription_manager,
                        serial,
                        "set_away",
                        True,
                    )

            elif command == "eco_switch":
                if payload.upper() in ("ON", "OFF"):
                    await execute_command(
                        self._state_service,
                        self._subscription_manager,
                        serial,
                        "set_away",
                        payload.upper() == "ON",
                    )

            elif command == "fan_duration":
                # Store the fan duration preference
                try:
                    duration_minutes = int(float(payload))
                    # Clamp to valid range (15-1440 minutes = 15min to 24 hours)
                    duration_minutes = max(15, min(1440, duration_minutes))

                    # Store the preference
                    await self._update_device_value(
                        serial, device_obj, "fan_timer_duration_minutes", duration_minutes
                    )

                    # If fan is currently running, update the timer to use new duration
                    current_timeout = device_obj.value.get("fan_timer_timeout", 0)
                    now_seconds = int(time.time())
                    if current_timeout > now_seconds:
                        # Fan is active, update the timeout
                        new_timeout = now_seconds + (duration_minutes * 60)
                        await self._update_device_value(
                            serial, device_obj, "fan_timer_timeout", new_timeout
                        )
                except (ValueError, TypeError):
                    logger.warning(f"Invalid fan duration value: {payload}")

            else:
                logger.warning(f"Unknown HA command: {command}")

        except CommandError as e:
            logger.warning(f"Command failed for {serial}: {e}")

        # Republish state to reflect changes
        if self._ha_discovery and self._active_client:
            await self._publish_ha_state(self._active_client, serial)

    async def _handle_raw_command(self, topic: str, payload: str) -> None:
        """Handle an atomic bucket or legacy single-field raw MQTT command."""
        prefix = self._topic_prefix
        escaped_prefix = re.escape(prefix)
        field_match = re.match(rf"^{escaped_prefix}/([^/]+)/([^/]+)/([^/]+)/set$", topic)
        bucket_match = re.match(rf"^{escaped_prefix}/([^/]+)/([^/]+)/set$", topic)
        if not field_match and not bucket_match:
            return

        if field_match:
            serial, object_type, field = field_match.groups()
            value: Any = payload
            try:
                value = json.loads(payload)
            except json.JSONDecodeError:
                with contextlib.suppress(ValueError):
                    value = float(payload)
            values = {field: value}
            command_description = f"{object_type}.{field} = {value}"
        else:
            assert bucket_match is not None
            serial, object_type = bucket_match.groups()
            try:
                parsed_payload = json.loads(payload)
            except json.JSONDecodeError:
                logger.warning(f"Invalid raw bucket JSON for {serial}/{object_type}")
                return
            if not isinstance(parsed_payload, dict) or not parsed_payload:
                logger.warning(
                    f"Raw bucket command for {serial}/{object_type} must be a non-empty object"
                )
                return
            values = parsed_payload
            command_description = f"{object_type} = {values}"

        logger.info(f"Raw Command: {serial}/{command_description}")

        from datetime import datetime

        from nolongerevil.lib.types import DeviceObject

        current_obj = self._state_service.get_object_by_prefix(serial, f"{object_type}.")

        if not current_obj:
            logger.warning(f"Object not found: {object_type}.{serial}")
            return

        object_key = current_obj.object_key

        new_value = {**current_obj.value, **values}
        new_revision = current_obj.object_revision + 1
        new_timestamp = int(time.time() * 1000)

        obj = DeviceObject(
            serial=serial,
            object_key=object_key,
            object_revision=new_revision,
            object_timestamp=new_timestamp,
            value=new_value,
            updated_at=datetime.now(),
        )
        await self._state_service.upsert_object(obj)
        if object_key == f"device.{serial}":
            record_server_fan_timer(serial, values)
        logger.info(f"Applied raw command to {serial}: {values}")

        # Push to subscribed device immediately
        if self._subscription_manager:
            await self._subscription_manager.notify_all_subscribers(serial, [obj])

    async def _update_device_value(
        self, serial: str, current_obj: Any, field: str, value: Any
    ) -> None:
        """Update a field in the device object."""
        from datetime import datetime

        from nolongerevil.lib.types import DeviceObject

        object_key = current_obj.object_key
        new_value = {**current_obj.value, field: value}
        new_revision = current_obj.object_revision + 1
        new_timestamp = int(time.time() * 1000)

        obj = DeviceObject(
            serial=serial,
            object_key=object_key,
            object_revision=new_revision,
            object_timestamp=new_timestamp,
            value=new_value,
            updated_at=datetime.now(),
        )
        await self._state_service.upsert_object(obj)
        record_server_fan_timer(serial, {field: value})
        logger.info(f"Applied MQTT command to {serial}: {{{field}: {value}}}")

        # Push to subscribed device immediately
        if self._subscription_manager:
            await self._subscription_manager.notify_all_subscribers(serial, [obj])

    async def on_device_state_change(self, change: DeviceStateChange) -> None:
        """Handle device state change by publishing to MQTT."""
        if not self._connected or not self._active_client:
            return

        object_type, _ = parse_object_key(change.object_key)
        serial = change.serial

        if object_type not in ("device", "shared", "structure"):
            return

        try:
            # Publish raw state (device and shared only)
            if self._publish_raw and object_type in ("device", "shared"):
                await self._publish_raw_state(
                    self._active_client, serial, object_type, change.new_value
                )

            # Publish HA state (structure changes affect preset mode)
            if self._ha_discovery:
                await self._publish_ha_state(self._active_client, serial)
        except Exception as e:
            logger.error(f"Failed to publish state change: {e}")

    async def _publish_state(self, client: aiomqtt.Client, topic: str, payload: str) -> None:
        """Publish a retained state value, skipping it when it has not changed."""
        if self._last_state.get(topic) == payload:
            return
        await client.publish(topic, payload, retain=True)
        self._last_state[topic] = payload

    async def _publish_raw_state(
        self,
        client: aiomqtt.Client,
        serial: str,
        object_type: str,
        values: dict[str, Any],
    ) -> None:
        """Publish raw device state to MQTT."""
        prefix = self._topic_prefix

        # Publish full object
        full_topic = build_state_topic(prefix, serial, object_type)
        await self._publish_state(client, full_topic, json.dumps(values))

        # Publish individual fields
        for field, value in values.items():
            field_topic = build_state_topic(prefix, serial, object_type, field)
            payload = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
            await self._publish_state(client, field_topic, payload)

    def _get_structure_values(self, serial: str) -> dict[str, Any] | None:
        """Get structure bucket values for a device.

        Searches all objects for this serial to find a structure bucket.

        Args:
            serial: Device serial

        Returns:
            Structure bucket values dict, or None if not found
        """
        for obj in self._state_service.get_objects_by_serial(serial):
            if obj.object_key.startswith("structure."):
                return obj.value
        return None

    async def _publish_ha_state(
        self,
        client: aiomqtt.Client,
        serial: str,
    ) -> None:
        """Publish Home Assistant formatted state for a device."""
        prefix = self._topic_prefix

        device_obj = self._state_service.get_object_by_prefix(serial, "device.")
        shared_obj = self._state_service.get_object_by_prefix(serial, "shared.")

        if not device_obj or not shared_obj:
            logger.warning(f"Cannot publish HA state for {serial} - missing objects")
            return

        device_values = device_obj.value or {}
        shared_values = shared_obj.value or {}

        # Mode (convert Nest mode to HA mode) - calculate early as it affects discovery and temp publishing
        ha_mode = nest_mode_to_ha(shared_values.get("target_temperature_type"))

        # Republish discovery to ensure configuration matches current mode
        # This is critical for heat_cool mode to show dual temperature sliders
        await self._publish_discovery(client, serial)

        # Current temperature (from shared or device)
        current_temp = shared_values.get("current_temperature") or device_values.get(
            "current_temperature"
        )
        if current_temp is not None:
            await self._publish_state(
                client, f"{prefix}/{serial}/ha/current_temperature", str(current_temp)
            )

        # Current humidity
        if "current_humidity" in device_values:
            await self._publish_state(
                client,
                f"{prefix}/{serial}/ha/current_humidity",
                str(device_values["current_humidity"]),
            )

        # Target temperatures - publish based on mode
        allowed_topics = MODE_TEMPERATURE_TOPICS.get(ha_mode, ())
        allowed_suffixes = {t.topic_suffix for t in allowed_topics}

        # Clear topics not allowed for current mode (in case we switched modes)
        for suffix in ALL_TEMPERATURE_TOPIC_SUFFIXES:
            if suffix not in allowed_suffixes:
                await self._publish_state(client, f"{prefix}/{serial}/ha/{suffix}", "")

        # Publish allowed temperature topics
        for topic in allowed_topics:
            value = shared_values.get(topic.topic_suffix)
            if value is not None:
                await self._publish_state(
                    client, f"{prefix}/{serial}/ha/{topic.topic_suffix}", str(value)
                )

        # Mode - publish (already calculated above)
        await self._publish_state(client, f"{prefix}/{serial}/ha/mode", ha_mode)

        # HVAC action
        action = derive_hvac_action(device_values, shared_values)
        await self._publish_state(client, f"{prefix}/{serial}/ha/action", action)

        # Fan mode - only publish when the device has a fan
        has_fan = shared_values.get("has_fan", device_values.get("has_fan", False))
        if has_fan:
            fan_mode = get_fan_mode(device_values)
            await self._publish_state(client, f"{prefix}/{serial}/ha/fan_mode", fan_mode)

        # Preset mode (requires structure bucket for authoritative away state)
        structure_values = self._get_structure_values(serial)
        preset = get_preset_mode(device_values, shared_values, structure_values)
        await self._publish_state(client, f"{prefix}/{serial}/ha/preset", preset)

        # Eco switch: on whenever the preset is eco or away
        await self._publish_state(
            client, f"{prefix}/{serial}/ha/eco_switch", "OFF" if preset == HaPreset.HOME else "ON"
        )

        # Occupancy
        is_away = is_device_away(device_values)
        await self._publish_state(
            client, f"{prefix}/{serial}/ha/occupancy", HaPreset.AWAY if is_away else HaPreset.HOME
        )

        # Fan running
        fan_running = is_fan_running(shared_values)
        await self._publish_state(
            client, f"{prefix}/{serial}/ha/fan_running", str(fan_running).lower()
        )

        # Eco active
        eco_active = is_eco_active(device_values)
        await self._publish_state(client, f"{prefix}/{serial}/ha/eco", str(eco_active).lower())

        # Battery level (convert voltage to percentage)
        battery_voltage = device_values.get("battery_level")
        if battery_voltage is not None:
            try:
                battery_percent = battery_voltage_to_percent(float(battery_voltage))
                await self._publish_state(
                    client, f"{prefix}/{serial}/ha/battery", str(battery_percent)
                )
            except (ValueError, TypeError):
                pass  # Skip if battery_level is not a valid number

        # RSSI (WiFi signal strength)
        rssi = device_values.get("rssi")
        if rssi is not None:
            # RSSI is reported as positive value, convert to negative dBm
            rssi_dbm = -abs(float(rssi))
            await self._publish_state(client, f"{prefix}/{serial}/ha/rssi", str(rssi_dbm))

        # Filter replacement needed
        filter_replacement = device_values.get("filter_replacement_needed")
        if filter_replacement is not None:
            await self._publish_state(
                client,
                f"{prefix}/{serial}/ha/filter_replacement_needed",
                str(filter_replacement).lower(),
            )

        # Filter runtime (convert seconds to days)
        filter_runtime_sec = device_values.get("filter_runtime_sec")
        if filter_runtime_sec is not None:
            try:
                filter_runtime_days = round(float(filter_runtime_sec) / 86400, 1)
                await self._publish_state(
                    client, f"{prefix}/{serial}/ha/filter_runtime_days", str(filter_runtime_days)
                )
            except (ValueError, TypeError):
                pass

        # Time to target (convert from epoch timestamp to minutes remaining)
        # Skip if 0 (meaning thermostat has reached target or not actively heating/cooling)
        time_to_target = device_values.get("time_to_target")
        if time_to_target is not None and time_to_target != 0:
            try:
                target_timestamp = int(time_to_target)
                now_seconds = int(time.time())
                if target_timestamp > now_seconds:
                    minutes_remaining = (target_timestamp - now_seconds) // 60
                else:
                    minutes_remaining = 0
                await self._publish_state(
                    client, f"{prefix}/{serial}/ha/time_to_target", str(minutes_remaining)
                )
            except (ValueError, TypeError):
                pass

        # Sunlight correction active
        sunlight_correction = device_values.get("sunlight_correction_active")
        if sunlight_correction is not None:
            await self._publish_state(
                client,
                f"{prefix}/{serial}/ha/sunlight_correction_active",
                str(sunlight_correction).lower(),
            )

        # Compressor lockout timeout (from device bucket, not shared)
        compressor_lockout = device_values.get("compressor_lockout_timeout")
        if compressor_lockout is not None:
            await self._publish_state(
                client, f"{prefix}/{serial}/ha/compressor_lockout_timeout", str(compressor_lockout)
            )

        # Learning mode
        learning_mode = device_values.get("learning_mode")
        if learning_mode is not None:
            await self._publish_state(
                client, f"{prefix}/{serial}/ha/learning_mode", str(learning_mode).lower()
            )

        # Heat pump ready
        heat_pump_ready = device_values.get("heatpump_ready")
        if heat_pump_ready is not None:
            await self._publish_state(
                client, f"{prefix}/{serial}/ha/heat_pump_ready", str(heat_pump_ready).lower()
            )

        # Local IP
        local_ip = device_values.get("local_ip")
        if local_ip is not None:
            await self._publish_state(client, f"{prefix}/{serial}/ha/local_ip", str(local_ip))

        # Fan timer remaining (calculate from fan_timer_timeout)
        fan_timeout = device_values.get("fan_timer_timeout", 0)
        if fan_timeout and isinstance(fan_timeout, (int, float)):
            now_seconds = int(time.time())
            if fan_timeout > now_seconds:
                fan_minutes_remaining = max(0, (fan_timeout - now_seconds) // 60)
                await self._publish_state(
                    client, f"{prefix}/{serial}/ha/fan_timer_remaining", str(fan_minutes_remaining)
                )
            else:
                # Timer expired or not active
                await self._publish_state(client, f"{prefix}/{serial}/ha/fan_timer_remaining", "0")
        else:
            await self._publish_state(client, f"{prefix}/{serial}/ha/fan_timer_remaining", "0")

        # Fan duration preference (with default of 60 minutes)
        fan_duration = device_values.get("fan_timer_duration_minutes", 60)
        await self._publish_state(client, f"{prefix}/{serial}/ha/fan_duration", str(fan_duration))

        logger.debug(f"Published HA state for {serial}")

    def _outdoor_temperature_topic_for(self, serial: str) -> str:
        return f"{self._topic_prefix}/{serial}/ha/outdoor_temperature"

    def _outdoor_source_topic(self, serial: str) -> str:
        """Retained marker: "local" while a device's outdoor temperature may be a local reading."""
        return f"{self._topic_prefix}/{serial}/ha/outdoor_temperature_source"

    def _outdoor_source_serial(self, topic: str) -> str | None:
        match = re.match(
            rf"^{re.escape(self._topic_prefix)}/([^/]+)/ha/outdoor_temperature_source$", topic
        )
        return match.group(1) if match else None

    async def _handle_outdoor_source(
        self, client: aiomqtt.Client, serial: str, payload: str
    ) -> None:
        """Track a retained local-reading marker, e.g. one left by an earlier run.

        If there is no current local reading to back it, republish now: that
        replaces the old reading with the weather service's value, or with
        unknown when there is none.
        """
        if payload != "local":
            self._local_outdoor_retained.discard(serial)
            return
        self._local_outdoor_retained.add(serial)
        if (
            self._weather_service
            and self._weather_service.get_local_outdoor_temperature_c() is None
        ):
            await self._publish_outdoor_temperature(client)

    async def _publish_outdoor_temperature(self, client: aiomqtt.Client) -> None:
        """Publish the outdoor temperature from the weather service for all devices.

        Nothing is published while no location is known yet, except where the
        retained value may be a local sensor reading that is no longer current:
        there it publishes "None" (unknown in Home Assistant), so the old
        reading doesn't stay on as if it were current.

        A retained "local" marker is set before a local reading is published
        and removed only after the reading has been replaced, so a failed or
        partial publish, or a restart, can't leave a local reading behind
        unmarked.
        """
        async with self._outdoor_publish_lock:
            await self._publish_outdoor_temperature_locked(client)

    async def _publish_outdoor_temperature_locked(self, client: aiomqtt.Client) -> None:
        if not self._weather_service:
            return
        try:
            temp_c = await self._weather_service.get_outdoor_temperature_c()
        except Exception as e:
            logger.error(f"Failed to get outdoor temperature: {e}")
            return
        # A local reading may have arrived while the fallback was looked up; it wins.
        local = self._weather_service.get_local_outdoor_temperature_c()
        from_local = local is not None
        if local is not None:
            temp_c = local

        if temp_c is None:
            if not self._local_outdoor_retained:
                logger.debug("No outdoor temperature available yet, not publishing")
                return
            logger.debug("Local outdoor reading gone and no fallback, publishing unknown")
            for serial in sorted(self._local_outdoor_retained):
                await client.publish(
                    self._outdoor_temperature_topic_for(serial), "None", retain=True
                )
                await self._clear_outdoor_source(client, serial)
            return

        for serial in self._state_service.get_all_serials():
            if from_local and serial not in self._local_outdoor_retained:
                await client.publish(self._outdoor_source_topic(serial), "local", retain=True)
                self._local_outdoor_retained.add(serial)
            await client.publish(
                self._outdoor_temperature_topic_for(serial), str(temp_c), retain=True
            )
            if not from_local and serial in self._local_outdoor_retained:
                await self._clear_outdoor_source(client, serial)

    async def _clear_outdoor_source(self, client: aiomqtt.Client, serial: str) -> None:
        """Remove a device's local-reading marker, once its reading has been replaced."""
        await client.publish(self._outdoor_source_topic(serial), "", retain=True)
        self._local_outdoor_retained.discard(serial)

    async def _handle_outdoor_temperature(self, client: aiomqtt.Client, payload: str) -> None:
        """Take a reading from the local outdoor sensor topic.

        A payload that isn't a usable temperature (e.g. "unavailable") drops
        the previous reading, so the weather service is used again at once
        instead of after the reading ages out.
        """
        if not self._weather_service:
            return
        temp_c = parse_outdoor_temperature(payload, self._outdoor_temperature_unit)
        if temp_c is None:
            logger.debug(f"Ignoring outdoor temperature payload {payload!r}")
        self._weather_service.set_local_outdoor_temperature(temp_c)
        if self._ha_discovery:
            await self._publish_outdoor_temperature(client)
            self._schedule_outdoor_expiry_refresh(temp_c is not None)

    def _schedule_outdoor_expiry_refresh(self, have_reading: bool) -> None:
        """Republish the outdoor temperature once the latest local reading expires.

        Readings expire lazily in the weather service, so without this the Home
        Assistant sensor would keep the stale reading until the next periodic
        refresh. Each new reading restarts the timer.
        """
        if self._outdoor_expiry_task:
            self._outdoor_expiry_task.cancel()
            self._outdoor_expiry_task = None
        if have_reading:
            self._outdoor_expiry_task = asyncio.create_task(self._refresh_after_expiry())

    async def _refresh_after_expiry(self) -> None:
        await asyncio.sleep(settings.outdoor_sensor_max_age_seconds + 1)
        client = self._active_client
        if client is not None and self._connected:
            try:
                await self._publish_outdoor_temperature(client)
            except Exception as e:
                logger.error(f"Outdoor temperature refresh failed: {e}")

    def _handle_outdoor_humidity(self, payload: str) -> None:
        """Take a reading from the local outdoor humidity topic.

        It only feeds the weather sent to thermostats; there is no outdoor
        humidity sensor in Home Assistant to update. An unusable payload drops
        the previous reading, as for the temperature.
        """
        if not self._weather_service:
            return
        humidity = parse_outdoor_humidity(payload)
        if humidity is None:
            logger.debug(f"Ignoring outdoor humidity payload {payload!r}")
        self._weather_service.set_local_outdoor_humidity(humidity)

    async def _run_outdoor_temperature_loop(self) -> None:
        """Refresh the outdoor temperature sensor on the weather cache cadence."""
        interval = max(settings.weather_cache_ttl_seconds, 60.0)
        while self.enabled:
            try:
                await asyncio.sleep(interval)
                client = self._active_client
                if client is not None and self._connected:
                    await self._publish_outdoor_temperature(client)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Outdoor temperature refresh failed: {e}")

    async def on_device_connected(self, serial: str) -> None:
        """Handle device connected - publish availability."""
        if not self._connected or not self._active_client:
            return

        try:
            topic = build_availability_topic(self._topic_prefix, serial)
            await self._active_client.publish(topic, "online", retain=True)
            logger.debug(f"Published availability: {serial} = online")

            if self._ha_discovery:
                await self._publish_discovery(self._active_client, serial)
        except Exception as e:
            logger.error(f"Failed to publish device connected: {e}")

    async def on_device_disconnected(self, serial: str) -> None:
        """Handle device disconnected - publish unavailability."""
        if not self._connected or not self._active_client:
            return

        try:
            topic = build_availability_topic(self._topic_prefix, serial)
            await self._active_client.publish(topic, "offline", retain=True)
            logger.debug(f"Published availability: {serial} = offline")
        except Exception as e:
            logger.error(f"Failed to publish device disconnected: {e}")

    async def _publish_discovery(self, client: aiomqtt.Client, serial: str) -> None:
        """Publish Home Assistant discovery message for a device.

        Args:
            client: MQTT client
            serial: Device serial
        """
        device_obj = self._state_service.get_object_by_prefix(serial, "device.")
        shared_obj = self._state_service.get_object_by_prefix(serial, "shared.")

        device_values = device_obj.value if device_obj else {}
        shared_values = shared_obj.value if shared_obj else {}

        configs = get_all_discovery_configs(
            serial,
            device_values,
            shared_values,
            self._topic_prefix,
            self._discovery_prefix,
        )

        for topic, payload in configs:
            serialized = json.dumps(payload)
            if self._last_discovery.get(topic) == serialized:
                continue
            await client.publish(topic, serialized, retain=True)
            self._last_discovery[topic] = serialized

        ha_mode = nest_mode_to_ha(shared_values.get("target_temperature_type"))
        logger.info(f"Published HA discovery for {serial} (mode: {ha_mode})")

    async def _remove_discovery(self, client: aiomqtt.Client, serial: str) -> None:
        """Remove Home Assistant discovery messages for a device."""
        topics = get_discovery_removal_topics(serial, self._discovery_prefix)

        for topic in topics:
            await client.publish(topic, "", retain=True)

        logger.info(f"Removed HA discovery for {serial}")

    async def _publish_all_discoveries(self, client: aiomqtt.Client) -> None:
        """Publish discovery messages for all known devices."""
        serials = self._state_service.get_all_serials()
        for serial in serials:
            try:
                await self._publish_discovery(client, serial)
            except Exception as e:
                logger.error(f"Failed to publish discovery for {serial}: {e}")

    def _is_device_available(self, serial: str) -> bool:
        """Return whether a device is currently connected.

        Falls back to True when no availability source is configured, which
        preserves the previous behavior.
        """
        if self._availability_checker is None:
            return True
        try:
            return self._availability_checker(serial)
        except Exception as e:
            logger.warning(f"Availability check failed for {serial}: {e}")
            return True

    async def _publish_initial_state(self, client: aiomqtt.Client) -> None:
        """Publish initial state and availability for all known devices."""
        serials = self._state_service.get_all_serials()
        logger.info(f"Publishing initial state for {len(serials)} device(s)")

        for serial in serials:
            try:
                device_obj = self._state_service.get_object_by_prefix(serial, "device.")
                shared_obj = self._state_service.get_object_by_prefix(serial, "shared.")

                if device_obj:
                    # Publish raw state
                    if self._publish_raw:
                        await self._publish_raw_state(client, serial, "device", device_obj.value)

                    if shared_obj and self._publish_raw:
                        await self._publish_raw_state(client, serial, "shared", shared_obj.value)

                # Publish HA state (only if both objects exist - otherwise wait for state change)
                if self._ha_discovery and device_obj and shared_obj:
                    await self._publish_ha_state(client, serial)

                # Publish availability. This runs on every MQTT (re)connect, so it
                # must reflect whether the device is actually checking in; blindly
                # publishing "online" would mask a device that has gone silent.
                availability = "online" if self._is_device_available(serial) else "offline"
                availability_topic = build_availability_topic(self._topic_prefix, serial)
                await client.publish(availability_topic, availability, retain=True)
                logger.info(f"Published availability to {availability_topic}: {availability}")

            except Exception as e:
                logger.error(f"Failed to publish initial state for {serial}: {e}")
