"""Control API history endpoint - a thermostat's recorded history."""

import time

from aiohttp import web

from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.history_service import HistoryService

DEFAULT_WINDOW_MS = 24 * 3600 * 1000


def _parse_ms(raw: str | None, name: str) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        raise web.HTTPBadRequest(
            text=f'{{"error": "{name} must be a millisecond timestamp"}}',
            content_type="application/json",
        )


async def handle_history(request: web.Request) -> web.Response:
    """Handle GET /api/history - a device's history samples.

    Query parameters:
        serial: Device serial (required)
        from: Window start, Unix epoch milliseconds (default: to - 24h)
        to: Window end, Unix epoch milliseconds (default: now)

    History is change-based: each sample holds until the next one. The first
    sample returned is the one in effect at `from`, so it may predate it.
    Temperatures are Celsius.

    Returns:
        {"serial", "from", "to", "retention_days", "samples": [...]}
    """
    history: HistoryService | None = request.app.get("history_service")
    if history is None:
        return web.json_response({"error": "History is disabled"}, status=503)

    serial = request.query.get("serial")
    if not serial:
        return web.json_response({"error": "Serial parameter required"}, status=400)

    state_service: DeviceStateService = request.app["state_service"]
    if not state_service.get_objects_by_serial(serial):
        return web.json_response({"error": "Device not found"}, status=404)

    to_ms = _parse_ms(request.query.get("to"), "to")
    from_ms = _parse_ms(request.query.get("from"), "from")
    if to_ms is None:
        to_ms = int(time.time() * 1000)
    if from_ms is None:
        from_ms = to_ms - DEFAULT_WINDOW_MS
    if from_ms > to_ms:
        return web.json_response({"error": "from must not be after to"}, status=400)

    samples = await history.get_history(serial, from_ms, to_ms)
    return web.json_response(
        {
            "serial": serial,
            "from": from_ms,
            "to": to_ms,
            "retention_days": history.retention_days,
            "samples": samples,
        }
    )


def create_history_routes(app: web.Application) -> None:
    """Register history routes."""
    app.router.add_get("/api/history", handle_history)
