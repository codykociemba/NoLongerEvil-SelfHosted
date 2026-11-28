"""Tests for the device passphrase (entry key) endpoint."""

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from nolongerevil.routes.nest.passphrase import create_passphrase_routes

SERIAL = "02AA01AB501203EQ"


async def test_passphrase_returns_same_unexpired_key(state_service):
    app = web.Application()
    create_passphrase_routes(app, state_service)

    async with TestClient(TestServer(app)) as client:
        headers = {"X-NL-Device-Serial": SERIAL}
        first = await client.get("/nest/passphrase", headers=headers)
        assert first.status == 200
        first_body = await first.json()

        second = await client.get("/nest/passphrase", headers=headers)
        assert second.status == 200
        second_body = await second.json()

    assert second_body["value"] == first_body["value"]
    assert isinstance(second_body["expires"], int)
