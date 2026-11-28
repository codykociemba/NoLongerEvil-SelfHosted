from datetime import datetime
from unittest.mock import AsyncMock

from nolongerevil.integrations.mqtt.mqtt_integration import MqttIntegration
from nolongerevil.lib.types import DeviceObject, IntegrationConfig

SERIAL = "TEST12345678"


def integration(state_service) -> MqttIntegration:
    now = datetime.now()
    config = IntegrationConfig(
        user_id="test",
        type="mqtt",
        enabled=True,
        config={"topicPrefix": "nolongerevil", "homeAssistantDiscovery": True},
        created_at=now,
        updated_at=now,
    )
    return MqttIntegration(config, state_service, None)


def published(client) -> dict[str, str]:
    return {call.args[0]: call.args[1] for call in client.publish.await_args_list}


async def add(state_service, key: str, value: dict) -> None:
    await state_service.upsert_object(
        DeviceObject(
            serial=SERIAL,
            object_key=f"{key}.{SERIAL}",
            object_revision=1,
            object_timestamp=1000,
            value=value,
            updated_at=datetime.now(),
        )
    )


async def test_unchanged_raw_state_is_not_republished(state_service):
    mqtt = integration(state_service)
    client = AsyncMock()
    values = {"local_ip": "192.168.1.20", "current_humidity": 40}

    await mqtt._publish_raw_state(client, SERIAL, "device", dict(values))
    assert "nolongerevil/TEST12345678/device/local_ip" in published(client)

    client.publish.reset_mock()
    await mqtt._publish_raw_state(client, SERIAL, "device", dict(values))
    assert client.publish.await_count == 0

    values["current_humidity"] = 41
    await mqtt._publish_raw_state(client, SERIAL, "device", dict(values))
    topics = published(client)
    assert topics["nolongerevil/TEST12345678/device/current_humidity"] == "41"
    assert "nolongerevil/TEST12345678/device" in topics
    assert "nolongerevil/TEST12345678/device/local_ip" not in topics


async def test_unchanged_ha_state_is_not_republished(state_service):
    await add(state_service, "device", {"current_humidity": 40})
    await add(
        state_service,
        "shared",
        {
            "target_temperature_type": "heat",
            "target_temperature": 20.0,
            "current_temperature": 21.0,
        },
    )
    mqtt = integration(state_service)
    client = AsyncMock()

    await mqtt._publish_ha_state(client, SERIAL)
    assert published(client)["nolongerevil/TEST12345678/ha/current_temperature"] == "21.0"

    client.publish.reset_mock()
    await mqtt._publish_ha_state(client, SERIAL)
    assert client.publish.await_count == 0

    state_service.get_object(SERIAL, f"shared.{SERIAL}").value["current_temperature"] = 21.5
    await mqtt._publish_ha_state(client, SERIAL)
    assert published(client) == {"nolongerevil/TEST12345678/ha/current_temperature": "21.5"}


async def test_state_cache_is_per_connection(state_service):
    mqtt = integration(state_service)
    client = AsyncMock()

    await mqtt._publish_raw_state(client, SERIAL, "device", {"local_ip": "192.168.1.20"})
    mqtt._last_state.clear()  # what a reconnect does
    client.publish.reset_mock()
    await mqtt._publish_raw_state(client, SERIAL, "device", {"local_ip": "192.168.1.20"})
    assert "nolongerevil/TEST12345678/device/local_ip" in published(client)
