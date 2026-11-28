"""Tests for the set_label command (renaming a thermostat)."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from nolongerevil.integrations.mqtt.helpers import get_device_name
from nolongerevil.lib.types import DeviceObject
from nolongerevil.routes.control.command import CommandError, execute_command
from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.subscription_manager import SubscriptionManager

SERIAL = "02AA01AC43140GH2"


async def _seed_shared(state_service: DeviceStateService, key: str) -> None:
    await state_service.upsert_object(
        DeviceObject(
            serial=SERIAL,
            object_key=key,
            object_revision=5,
            object_timestamp=1,
            value={"target_temperature": 20.0, "target_temperature_type": "heat"},
            updated_at=datetime.now(),
        )
    )


@pytest.mark.asyncio
async def test_set_label_writes_shared_label_and_keeps_other_fields(
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
) -> None:
    await _seed_shared(state_service, f"shared.{SERIAL}")
    subscription_manager.notify_all_subscribers = AsyncMock(return_value=0)

    result = await execute_command(
        state_service, subscription_manager, SERIAL, "set_label", "  Hallway  "
    )

    assert result["object_key"] == f"shared.{SERIAL}"
    obj = state_service.get_object(SERIAL, f"shared.{SERIAL}")
    assert obj is not None
    assert obj.value["label"] == "Hallway"
    assert obj.value["target_temperature"] == 20.0
    assert obj.object_revision == 6
    subscription_manager.notify_all_subscribers.assert_awaited_once()
    assert get_device_name({}, obj.value, SERIAL) == "Hallway"


@pytest.mark.asyncio
async def test_set_label_updates_lowercase_shared_key_in_place(
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
) -> None:
    await _seed_shared(state_service, f"shared.{SERIAL.lower()}")
    subscription_manager.notify_all_subscribers = AsyncMock(return_value=0)

    result = await execute_command(
        state_service, subscription_manager, SERIAL, "set_label", "Office"
    )

    assert result["object_key"] == f"shared.{SERIAL.lower()}"
    assert state_service.get_object(SERIAL, f"shared.{SERIAL}") is None


@pytest.mark.asyncio
async def test_set_label_empty_clears_name(
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
) -> None:
    await _seed_shared(state_service, f"shared.{SERIAL}")
    subscription_manager.notify_all_subscribers = AsyncMock(return_value=0)

    await execute_command(state_service, subscription_manager, SERIAL, "set_label", "Office")
    await execute_command(state_service, subscription_manager, SERIAL, "set_label", "")

    obj = state_service.get_object(SERIAL, f"shared.{SERIAL}")
    assert obj is not None
    assert obj.value["label"] == ""
    assert get_device_name({}, obj.value, SERIAL) == SERIAL


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 5, {"name": "x"}, "x" * 65])
async def test_set_label_rejects_bad_values(
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
    value: object,
) -> None:
    subscription_manager.notify_all_subscribers = AsyncMock(return_value=0)

    with pytest.raises(CommandError):
        await execute_command(state_service, subscription_manager, SERIAL, "set_label", value)
    subscription_manager.notify_all_subscribers.assert_not_awaited()
