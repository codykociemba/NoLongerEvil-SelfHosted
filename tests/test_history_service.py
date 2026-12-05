"""Tests for change-based thermostat history and GET /api/history."""

import json
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from unittest.mock import Mock

import pytest
import pytest_asyncio
from aiohttp import web

from nolongerevil.integrations.integration_manager import IntegrationManager
from nolongerevil.lib.types import DeviceObject
from nolongerevil.models.history import HistorySampleModel
from nolongerevil.routes.control.history import handle_history
from nolongerevil.services.device_availability import DeviceAvailability
from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.history_service import HistoryService
from nolongerevil.services.sqlmodel_service import SQLModelService

SERIAL = "02AA01AC43140GH2"
DAY_MS = 86_400_000


async def _put(
    state_service: DeviceStateService, bucket: str, values: dict[str, Any], rev: int = 1
) -> None:
    await state_service.merge_object_values(
        SERIAL, f"{bucket}.{SERIAL.lower()}", values, revision=rev, timestamp=rev
    )


@pytest_asyncio.fixture
async def history(
    sqlmodel_service: SQLModelService,
    state_service: DeviceStateService,
    device_availability: DeviceAvailability,
) -> AsyncGenerator[HistoryService, None]:
    device_availability.initialize_from_serials([SERIAL])
    manager = IntegrationManager(sqlmodel_service, state_service)
    state_service.set_integration_manager(manager)
    device_availability.set_integration_manager(manager)
    service = HistoryService(sqlmodel_service, state_service, device_availability, 10)
    manager.add_state_callback(service.on_state_change)
    manager.add_availability_callback(service.on_availability_change)
    yield service


async def _all(history: HistoryService) -> list[dict[str, Any]]:
    return await history.get_history(SERIAL, 0, 2**62)


async def test_records_state_and_skips_unchanged(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(
        state_service,
        "shared",
        {
            "current_temperature": 20.04,
            "target_temperature": 21.0,
            "target_temperature_type": "heat",
            "hvac_heater_state": True,
        },
    )
    await _put(state_service, "device", {"current_humidity": 45})
    # Sensor noise below 0.1 °C and an untracked field don't create rows.
    await _put(state_service, "shared", {"current_temperature": 20.01, "name": "x"}, rev=2)

    samples = await _all(history)
    assert len(samples) == 2
    assert samples[0]["current_temperature"] == 20.0
    assert samples[0]["heating"] is True
    assert samples[0]["cooling"] is False
    assert samples[0]["mode"] == "heat"
    assert samples[0]["available"] is True
    assert samples[1]["humidity"] == 45


async def test_heat_and_cool_stages_are_folded(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(state_service, "shared", {"current_temperature": 20.0, "hvac_aux_heater_state": 1})
    await _put(
        state_service,
        "shared",
        {"hvac_aux_heater_state": 0, "hvac_cool_x2_state": True, "hvac_fan_state": True},
        rev=2,
    )

    samples = await _all(history)
    assert [(s["heating"], s["cooling"], s["fan"]) for s in samples] == [
        (True, False, False),
        (False, True, True),
    ]


async def test_device_without_temperature_is_not_recorded(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(state_service, "device", {"current_version": "5.9"})
    assert await _all(history) == []


async def test_availability_changes_are_recorded(
    history: HistoryService,
    state_service: DeviceStateService,
    device_availability: DeviceAvailability,
) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0})
    await device_availability._mark_device_unavailable(SERIAL)
    await device_availability.mark_device_seen(SERIAL)

    samples = await _all(history)
    assert [s["available"] for s in samples] == [True, False, True]


async def test_stop_closes_history_as_unavailable(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0, "hvac_heater_state": True})
    await history.stop()

    samples = await _all(history)
    assert samples[-1]["available"] is False


async def test_dedupe_survives_restart(
    history: HistoryService,
    sqlmodel_service: SQLModelService,
    state_service: DeviceStateService,
    device_availability: DeviceAvailability,
) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0})
    restarted = HistoryService(sqlmodel_service, state_service, device_availability, 10)
    assert await restarted.record(SERIAL) is False
    assert len(await _all(history)) == 1


async def test_window_starts_with_sample_in_effect(history: HistoryService) -> None:
    for ts, temp in [(1000, 18.0), (2000, 19.0), (3000, 20.0), (4000, 21.0)]:
        history._state_service.get_object = Mock(  # type: ignore[method-assign]
            return_value=DeviceObject(
                serial=SERIAL,
                object_key="shared.x",
                object_revision=1,
                object_timestamp=1,
                value={"current_temperature": temp},
                updated_at=datetime.now(),
            )
        )
        await history.record(SERIAL, ts=ts)

    window = await history.get_history(SERIAL, 2500, 3500)
    assert [s["ts"] for s in window] == [2000, 3000]


async def test_prune_keeps_sample_in_effect_at_cutoff(
    history: HistoryService, sqlmodel_service: SQLModelService
) -> None:
    now = 20 * DAY_MS
    for i, ts in enumerate([1 * DAY_MS, 2 * DAY_MS, 15 * DAY_MS]):
        await sqlmodel_service.add_history_sample(
            HistorySampleModel(serial=SERIAL, ts=ts, available=1, current_temperature=float(i))
        )

    deleted = await history.prune(now_ms=now)  # cutoff is day 10

    assert deleted == 1
    assert [s["ts"] for s in await _all(history)] == [2 * DAY_MS, 15 * DAY_MS]


async def test_forget_deletes_history(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0})
    await history.forget(SERIAL)
    assert await _all(history) == []


def _request(app: dict[str, Any], query: dict[str, str]) -> Mock:
    req = Mock(spec=web.Request)
    req.query = query
    req.app = app
    return req


async def test_route_returns_window(
    history: HistoryService, state_service: DeviceStateService
) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0})
    app = {"history_service": history, "state_service": state_service}

    resp = await handle_history(_request(app, {"serial": SERIAL}))

    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["to"] - body["from"] == DAY_MS
    assert body["retention_days"] == 10
    assert len(body["samples"]) == 1
    assert body["samples"][0]["current_temperature"] == 19.0


async def test_route_errors(history: HistoryService, state_service: DeviceStateService) -> None:
    await _put(state_service, "shared", {"current_temperature": 19.0})
    app = {"history_service": history, "state_service": state_service}

    assert (await handle_history(_request({"state_service": state_service}, {}))).status == 503
    assert (await handle_history(_request(app, {}))).status == 400
    assert (await handle_history(_request(app, {"serial": "NOPE"}))).status == 404
    resp = await handle_history(_request(app, {"serial": SERIAL, "from": "5", "to": "4"}))
    assert resp.status == 400
    with pytest.raises(web.HTTPBadRequest):
        await handle_history(_request(app, {"serial": SERIAL, "from": "yesterday"}))
