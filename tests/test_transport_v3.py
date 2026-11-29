"""Transport API versions: v3 bucket format next to the objects-array format.

Older firmware (Gen 2 on 4.3.3) calls /nest/transport/v3/... and sends and
expects buckets keyed by type and serial. Every other version path keeps the
objects array.
"""

import json
from base64 import b64encode
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from nolongerevil.routes.nest.transport import (
    handle_transport_put,
    handle_transport_subscribe,
    is_v3_request,
    parse_put_body,
    parse_subscribe_body,
    parse_v3_buckets,
    serialize_objects,
)
from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.subscription_manager import SubscriptionManager

SERIAL = "02AA01AC051502X0"
AUTH_HEADER = "Basic " + b64encode(f"{SERIAL}:password".encode()).decode()

OBJECTS_VERSIONS = ["v1", "v2", "v5", "v7"]


def _request(path: str, body: dict, app: dict) -> Mock:
    req = Mock(spec=web.Request)
    req.path = path
    req.headers = {"Authorization": AUTH_HEADER}
    req.json = AsyncMock(return_value=body)
    req.app = app
    return req


def _v3_put_body() -> dict:
    return {
        "session": f"18b4302da04f{SERIAL}",
        "device": {SERIAL: {"battery_level": 3.9, "current_humidity": 40}},
        "shared": {SERIAL: {"current_temperature": 19.7, "base_object_revision": 1}},
    }


def _objects_put_body() -> dict:
    return {
        "session": f"18b4302da04f{SERIAL}",
        "objects": [
            {"object_key": f"device.{SERIAL}", "value": {"battery_level": 3.9}},
            {
                "object_key": f"shared.{SERIAL}",
                "base_object_revision": 1,
                "value": {"current_temperature": 19.7},
            },
        ],
    }


# ---------------------------------------------------------------------------
# Version detection and serialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/nest/transport/v3/put", True),
        ("/nest/transport/v3/subscribe", True),
        ("/nest/transport/v3", True),
        ("/nest/transport/v1/put", False),
        ("/nest/transport/v2/subscribe", False),
        ("/nest/transport/v7/put", False),
        ("/nest/transport/put", False),
        ("/nest/transport", False),
    ],
)
def test_is_v3_request(path: str, expected: bool) -> None:
    req = Mock(spec=web.Request)
    req.path = path
    assert is_v3_request(req) is expected


def test_serialize_v3_groups_by_bucket_with_inline_fields() -> None:
    req = Mock(spec=web.Request)
    req.path = "/nest/transport/v3/subscribe"
    body = serialize_objects(
        req,
        [
            {
                "object_revision": 5,
                "object_timestamp": 1000,
                "object_key": f"shared.{SERIAL}",
                "updatedAt": 1,
                "value": {"target_temperature": 20.5},
            },
            {"object_revision": 2, "object_timestamp": 900, "object_key": f"device.{SERIAL}"},
        ],
    )
    assert body == {
        "shared": {
            SERIAL: {"object_revision": 5, "object_timestamp": 1000, "target_temperature": 20.5}
        },
        "device": {SERIAL: {"object_revision": 2, "object_timestamp": 900}},
    }


@pytest.mark.parametrize("version", OBJECTS_VERSIONS)
def test_serialize_other_versions_keep_objects_array(version: str) -> None:
    req = Mock(spec=web.Request)
    req.path = f"/nest/transport/{version}/put"
    objs = [{"object_revision": 1, "object_timestamp": 2, "object_key": f"device.{SERIAL}"}]
    assert serialize_objects(req, objs) == {"objects": objs}


# ---------------------------------------------------------------------------
# Body parsing
# ---------------------------------------------------------------------------


def test_parse_v3_put_body() -> None:
    session, objects = parse_put_body(_v3_put_body())
    assert session == f"18b4302da04f{SERIAL}"
    by_key = {o["object_key"]: o for o in objects}
    assert by_key[f"device.{SERIAL}"]["value"] == {"battery_level": 3.9, "current_humidity": 40}
    shared = by_key[f"shared.{SERIAL}"]
    assert shared["value"] == {"current_temperature": 19.7}
    assert shared["base_object_revision"] == 1


def test_parse_v3_subscribe_body_metadata_only() -> None:
    session, chunked, objects = parse_subscribe_body(
        {
            "session": "s",
            "chunked": True,
            "device": {SERIAL: {"object_revision": 3, "object_timestamp": 1234}},
        }
    )
    assert (session, chunked) == ("s", True)
    assert objects == [
        {"object_key": f"device.{SERIAL}", "object_revision": 3, "object_timestamp": 1234}
    ]


def test_parse_objects_array_unchanged() -> None:
    body = _objects_put_body()
    _, objects = parse_put_body(body)
    assert objects == body["objects"]


def test_parse_named_bucket_subscribe_not_taken_as_v3() -> None:
    bucket = {"object_key": f"device.{SERIAL}", "object_revision": 1, "object_timestamp": 2}
    _, _, objects = parse_subscribe_body({"session": "s", "device": bucket})
    assert objects == [bucket]
    assert parse_v3_buckets({"device": bucket}) is None


def test_parse_bucket_keyed_put_unchanged() -> None:
    _, objects = parse_put_body(
        {
            "session": "s",
            f"shared.{SERIAL}": {
                "object_key": f"shared.{SERIAL}",
                "if_object_revision": 4,
                "target_temperature": 21.5,
            },
        }
    )
    assert objects == [
        {
            "object_key": f"shared.{SERIAL}",
            "base_object_revision": None,
            "if_object_revision": 4,
            "value": {"target_temperature": 21.5},
        }
    ]


# ---------------------------------------------------------------------------
# Handlers end to end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v3_put_stores_state_and_replies_in_v3(state_service: DeviceStateService) -> None:
    req = _request("/nest/transport/v3/put", _v3_put_body(), {"state_service": state_service})
    resp = await handle_transport_put(req)
    assert resp.status == 200
    body = json.loads(resp.body)
    assert "objects" not in body
    assert set(body) == {"device", "shared"}
    assert set(body["device"][SERIAL]) == {"object_revision", "object_timestamp"}
    assert body["shared"][SERIAL]["object_revision"] >= 1

    device = state_service.get_object(SERIAL, f"device.{SERIAL}")
    shared = state_service.get_object(SERIAL, f"shared.{SERIAL}")
    assert device is not None and device.value["battery_level"] == 3.9
    assert shared is not None and shared.value["current_temperature"] == 19.7


@pytest.mark.asyncio
@pytest.mark.parametrize("version", OBJECTS_VERSIONS)
async def test_other_version_put_keeps_objects_reply(
    state_service: DeviceStateService, version: str
) -> None:
    req = _request(
        f"/nest/transport/{version}/put", _objects_put_body(), {"state_service": state_service}
    )
    resp = await handle_transport_put(req)
    assert resp.status == 200
    body = json.loads(resp.body)
    assert set(body) == {"objects"}
    assert {o["object_key"] for o in body["objects"]} == {f"device.{SERIAL}", f"shared.{SERIAL}"}
    device = state_service.get_object(SERIAL, f"device.{SERIAL}")
    assert device is not None and device.value["battery_level"] == 3.9


async def _subscribe(
    path: str,
    body: dict,
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
) -> dict:
    app = {
        "state_service": state_service,
        "subscription_manager": subscription_manager,
        "mac_to_serial": {},
        "device_availability": Mock(mark_device_seen=AsyncMock()),
    }
    resp = await handle_transport_subscribe(_request(path, body, app))
    assert resp.status == 200
    return json.loads(resp.body)


@pytest.mark.asyncio
async def test_v3_subscribe_returns_newer_server_state_in_v3(
    state_service: DeviceStateService, subscription_manager: SubscriptionManager
) -> None:
    await handle_transport_put(
        _request("/nest/transport/v3/put", _v3_put_body(), {"state_service": state_service})
    )
    body = await _subscribe(
        "/nest/transport/v3/subscribe",
        {
            "session": "s",
            "chunked": False,
            "shared": {SERIAL: {"object_revision": 0, "object_timestamp": 0}},
        },
        state_service,
        subscription_manager,
    )
    assert "objects" not in body
    shared = body["shared"][SERIAL]
    assert shared["current_temperature"] == 19.7
    assert shared["object_timestamp"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("version", OBJECTS_VERSIONS)
async def test_other_version_subscribe_keeps_objects_reply(
    state_service: DeviceStateService, subscription_manager: SubscriptionManager, version: str
) -> None:
    await handle_transport_put(
        _request("/nest/transport/v7/put", _objects_put_body(), {"state_service": state_service})
    )
    body = await _subscribe(
        f"/nest/transport/{version}/subscribe",
        {
            "session": "s",
            "chunked": False,
            "objects": [
                {"object_key": f"shared.{SERIAL}", "object_revision": 0, "object_timestamp": 0}
            ],
        },
        state_service,
        subscription_manager,
    )
    assert "objects" in body
    shared = next(o for o in body["objects"] if o["object_key"] == f"shared.{SERIAL}")
    assert shared["value"]["current_temperature"] == 19.7
