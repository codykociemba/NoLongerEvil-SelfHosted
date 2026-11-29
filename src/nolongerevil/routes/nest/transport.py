"""Nest transport endpoint - device state management and subscriptions.

Two endpoints:
- POST /subscribe: Device sends bucket revisions, receives updates via chunked
  long-poll. Also accepts inline state updates (value with rev/ts = 0).
- POST /put: Device sends state deltas. Server merges into stored buckets and
  returns the merged result. Supports conditional writes (if_object_revision).

Subscribe Flow (Chunked Mode):
1. Receive POST /subscribe with client's bucket revisions (and optional inline
   state updates when value provided with rev/ts = 0)
2. Compare timestamps against server state (timestamp is sole authority)
3. Inject user + structure buckets for paired devices (completes pairing)
4. Send HTTP headers immediately with Transfer-Encoding: chunked
5. Device receives headers → becomes eligible to sleep immediately
6. Server either:
   - Sends JSON body immediately if server has newer data
   - Holds connection open, waiting for server-side data to push
7. When server has data to push: send body chunk, device wakes via WoWLAN.
   Server then holds up to 3s for additional data before closing (inter-chunk
   batching), since the device resets its 5s closing timer on each chunk.
8. Device processes data, resubscribes

PUT Flow:
1. Receive POST /put with object deltas (partial bucket updates)
2. Merge each delta into existing server state
3. Only bump revision/timestamp when values actually changed (prevents
   spurious full-bucket pushes on next subscribe)
4. Return merged state to device. No subscribe notification is sent —
   the PUT response is the only path back to the device.

Key timing (configurable):
- suspend_time_max: Device's safety-net wake timer (default 300s). If the
  server hasn't closed the connection by this time, the device wakes anyway.
- connection_hold_timeout: Server closes the connection after this many
  seconds (default: suspend_time_max - 10). This is the PRIMARY mechanism
  that drives the subscribe cycle. Must be shorter than suspend_time_max
  and must not exceed ~350s (WiFi keepalive probe timeout constraint).

IMPORTANT: Tickles (empty responses) are NOT used for normal operation.
Tickles are for administrative use only (server shutdown, load balancer
migration). On timeout, the connection is closed without sending a body.

Protocol compliance notes:
- Uses Transfer-Encoding: chunked
- Supports both request formats: objects array and named bucket fields
- Implements X-nl-defer-device-window for batching rapid dial changes
- Implements X-nl-disable-defer-window when pushing temperature changes
"""

import asyncio
import json
import time
from datetime import datetime
from typing import Any

from aiohttp import web

from nolongerevil.config.environment import settings
from nolongerevil.lib.logger import get_logger
from nolongerevil.lib.mac_alias import (
    MAC_ALIAS_SERIAL_PREFIX,
    adopt_mac_ownership,
    is_mac_alias_trusted,
    looks_like_mac_serial,
    objects_to_device_keys,
    resolve_mac_alias,
)
from nolongerevil.lib.serial_parser import (
    extract_serial_from_request,
    extract_serial_from_session,
    extract_weave_device_id,
)
from nolongerevil.lib.types import DeviceObject
from nolongerevil.services.device_availability import DeviceAvailability
from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.sqlmodel_service import SQLModelService
from nolongerevil.services.subscription_manager import SubscriptionManager
from nolongerevil.utils.fan_timer import preserve_fan_timer_state
from nolongerevil.utils.structure_assignment import assign_structure_id, derive_structure_id

logger = get_logger(__name__)

# Devices that have received the structure bucket this server session.
# On first connect after server/device restart, we force-send the structure
# bucket even if timestamps match, because the device's internal mode may
# have reset while the cached timestamp persists in flash.
_structure_sent: set[str] = set()

# After sending the first chunk on a subscribe connection, wait this long for
# additional data before closing.  Must be under the device's 5-second
# inter-chunk timeout so the connection never idles out on the device side.
INTER_CHUNK_BATCH_TIMEOUT = 3.0


def parse_object_key(object_key: str) -> tuple[str, str]:
    """Parse an object key into type and serial."""
    parts = object_key.split(".", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return object_key, ""


# Known bucket types from Nest protocol
KNOWN_BUCKET_TYPES = {
    "device",
    "shared",
    "structure",
    "schedule",
    "custom_schedule",
    "user",
    "topaz",
    "demand_response",
    "demand_response_event",
    "where",
    "kryptonite",
    "diagnostics",
    "device_alert_dialog",
    "servicegroup",
    "link",
    "message",
    "tuneups",
    "utility",
    "diamond_sensor_config",
    "diamond_sensor_event",
    "rate_plan",
    "tou",
    "demand_charge",
    "demand_charge_event",
    "hvac_partner",
    "rcs_settings",
    "cloud_algo",
    "occupancy",
}

# Older firmware (e.g. Gen 2 on 4.3.3) talks the v3 transport API. Instead of an
# "objects" array it sends one top-level key per bucket type, each holding a dict
# keyed by serial with the fields inline next to the revision metadata:
#   {"device": {"SERIAL": {"object_revision": 1, "battery_level": 3.9}}}
# It expects responses in the same shape.
V3_BUCKET_TYPES = {
    "device",
    "shared",
    "schedule",
    "structure",
    "user",
    "link",
    "device_alert_dialog",
}
V3_META_FIELDS = {
    "object_revision",
    "object_timestamp",
    "base_object_revision",
    "if_object_revision",
}


def is_v3_request(request: web.Request) -> bool:
    """Return True when the device called a v3 transport path."""
    path = getattr(request, "path", "")
    if not isinstance(path, str):
        return False
    return "/v3/" in path or path.endswith("/v3")


def parse_v3_buckets(body: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Convert a v3 bucket body into the objects list used internally.

    Returns None when the body holds no v3 buckets. A bucket dict that carries
    its own object_key is the named-bucket format, not v3, and is left alone.
    """
    objects: list[dict[str, Any]] = []
    for bucket_type, bucket in body.items():
        if bucket_type not in V3_BUCKET_TYPES or not isinstance(bucket, dict):
            continue
        if "object_key" in bucket:
            continue
        for sub_key, fields in bucket.items():
            if not isinstance(fields, dict):
                continue
            obj: dict[str, Any] = {
                "object_key": f"{bucket_type}.{sub_key}",
                "object_revision": 0,
                "object_timestamp": 0,
            }
            value: dict[str, Any] = {}
            for field, field_value in fields.items():
                if field in V3_META_FIELDS:
                    obj[field] = field_value
                else:
                    value[field] = field_value
            if value:
                obj["value"] = value
            objects.append(obj)
    return objects or None


def format_v3_response(objects: list[dict[str, Any]]) -> dict[str, Any]:
    """Group formatted objects into the v3 bucket response shape."""
    buckets: dict[str, dict[str, Any]] = {}
    for obj in objects:
        object_key = obj.get("object_key", "")
        if "." not in object_key:
            continue
        bucket_type, sub_key = object_key.split(".", 1)
        entry: dict[str, Any] = {
            "object_revision": obj.get("object_revision", 0),
            "object_timestamp": obj.get("object_timestamp", 0),
        }
        value = obj.get("value")
        if isinstance(value, dict):
            entry.update(value)
        buckets.setdefault(bucket_type, {})[sub_key] = entry
    return buckets


def serialize_objects(request: web.Request, objects: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the response body in the format the device's API version expects."""
    if is_v3_request(request):
        return format_v3_response(objects)
    return {"objects": objects}


def parse_subscribe_body(body: dict[str, Any]) -> tuple[str, bool, list[dict[str, Any]]]:
    """Parse subscribe request body supporting both formats.

    Format 1 (named bucket fields):
    {
        "chunked": true,
        "session": "session_id",
        "device": {"object_key": "device.SERIAL", "object_revision": 123, ...},
        "shared": {"object_key": "shared.SERIAL", ...}
    }

    Format 2 (objects array - alternate):
    {
        "chunked": true,
        "session": "session_id",
        "objects": [{"object_key": "device.SERIAL", ...}, ...]
    }

    Returns:
        Tuple of (session, chunked, objects_list)
    """
    session = body.get("session", "")
    chunked = body.get("chunked", False)

    # Check for objects array first
    if "objects" in body and isinstance(body["objects"], list):
        return session, chunked, body["objects"]

    # v3 bucket format: {"device": {"SERIAL": {...}}, "shared": {"SERIAL": {...}}}
    v3_objects = parse_v3_buckets(body)
    if v3_objects:
        return session, chunked, v3_objects

    # Parse named bucket fields
    objects: list[dict[str, Any]] = []
    for key, value in body.items():
        if key in KNOWN_BUCKET_TYPES and isinstance(value, dict):
            # This is a bucket field
            if "object_key" in value:
                objects.append(value)
            else:
                # Bucket field without object_key - skip or log
                logger.debug(f"Bucket field '{key}' missing object_key, skipping")

    return session, chunked, objects


def parse_put_body(body: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Parse PUT request body supporting both formats.

    Format 1 (objects array):
    {"session": "...", "objects": [{"object_key": "...", "value": {...}}]}

    Format 2 (bucket-keyed - per spec):
    {"session": "...", "shared.SERIAL": {"object_key": "...", "target_temperature": 21.5}}

    In bucket-keyed format, data fields are inline with metadata (object_key,
    base_object_revision, if_object_revision). We extract inline fields into
    a value dict.

    Returns:
        Tuple of (session, objects_list)
    """
    session = body.get("session", "")

    # Check for objects array first
    if "objects" in body and isinstance(body["objects"], list):
        return session, body["objects"]

    # v3 bucket format: {"device": {"SERIAL": {...}}, "shared": {"SERIAL": {...}}}
    v3_objects = parse_v3_buckets(body)
    if v3_objects:
        return session, v3_objects

    # Parse bucket-keyed format
    objects: list[dict[str, Any]] = []
    metadata_fields = {"object_key", "base_object_revision", "if_object_revision"}

    for key, value in body.items():
        if key == "session":
            continue
        # Keys like "shared.SERIAL" or "device.SERIAL"
        if isinstance(value, dict) and "object_key" in value:
            # Extract inline fields into value dict (excluding metadata)
            inline_value = {k: v for k, v in value.items() if k not in metadata_fields}
            objects.append(
                {
                    "object_key": value["object_key"],
                    "base_object_revision": value.get("base_object_revision"),
                    "if_object_revision": value.get("if_object_revision"),
                    "value": inline_value if inline_value else None,
                }
            )

    return session, objects


def format_object_for_response(obj: DeviceObject, include_value: bool = True) -> dict[str, Any]:
    """Format a device object for JSON response.

    IMPORTANT: Field order matters! object_revision and object_timestamp MUST
    appear before object_key in the JSON, or the device may not apply them correctly.
    """
    result: dict[str, Any] = {
        "object_revision": obj.object_revision,
        "object_timestamp": obj.object_timestamp,
        "object_key": obj.object_key,
    }
    if obj.updated_at:
        result["updatedAt"] = int(obj.updated_at.timestamp() * 1000)
    if include_value:
        result["value"] = obj.value
    return result


async def handle_transport_get(request: web.Request) -> web.Response:
    """Handle GET /nest/transport/device/{serial} - list device objects.

    Also handles legacy paths like /nest/transport/v7/device/device.{serial}
    """
    # Try to get serial from match_info first
    serial = request.match_info.get("serial")

    # If not found, try to extract from the path (legacy paths)
    if not serial:
        # Check for pattern like /device/device.{serial} in path
        path = request.path
        if "/device/" in path:
            # Extract everything after /device/
            device_part = path.split("/device/")[-1]
            # Remove "device." prefix if present
            serial = device_part[7:] if device_part.startswith("device.") else device_part

    # Also try extracting from request headers/body
    if not serial:
        serial = extract_serial_from_request(request)

    if not serial:
        return web.json_response({"error": "Serial required"}, status=400)

    state_service: DeviceStateService = request.app["state_service"]

    # Ensure device alert dialog exists (matches TypeScript behavior)
    await state_service.storage.ensure_device_alert_dialog(serial)

    objects = state_service.get_objects_by_serial(serial)

    # Return only metadata, not values
    response_objects = [
        {
            "object_revision": obj.object_revision,
            "object_timestamp": obj.object_timestamp,
            "object_key": obj.object_key,
        }
        for obj in objects
    ]

    return web.json_response(
        serialize_objects(request, response_objects),
        headers=_make_response_headers(),
    )


def _make_response_headers(
    include_disable_defer: bool = False,
) -> dict[str, str]:
    """Create standard response headers for Nest protocol.

    Args:
        include_disable_defer: If True, include X-nl-disable-defer-window header.
                               Use when pushing temperature/mode changes to get
                               immediate device confirmation.
    """
    headers = {
        "X-nl-service-timestamp": str(int(time.time() * 1000)),
        "X-nl-suspend-time-max": str(settings.suspend_time_max),
        "X-nl-defer-device-window": str(settings.defer_device_window),
    }

    if include_disable_defer:
        headers["X-nl-disable-defer-window"] = str(settings.disable_defer_window)

    return headers


def _contains_temperature_fields(objects: list[DeviceObject]) -> bool:
    """Check if any objects contain temperature-related fields.

    Used to determine if X-nl-disable-defer-window should be sent,
    which triggers immediate device confirmation instead of waiting
    for the defer_device_window delay.
    """
    temp_fields = {
        "target_temperature",
        "target_temperature_high",
        "target_temperature_low",
        "target_temperature_type",
        "hvac_mode",
    }
    return any(obj.value and any(field in obj.value for field in temp_fields) for obj in objects)


async def handle_transport_subscribe(request: web.Request) -> web.StreamResponse:
    """Handle POST /nest/transport - subscribe to device updates.

    This is the main Nest protocol endpoint. It handles:
    1. Device sending inline state updates (when value provided with rev/ts = 0)
    2. Device subscribing to updates (long-poll with chunked response)
    3. Server responding with outdated objects if server timestamp is newer
    4. Injecting user/structure buckets for paired devices

    Chunked Response Flow:
    1. Send headers with Transfer-Encoding: chunked immediately
    2. Device can sleep after receiving headers
    3. Server holds connection, waiting for push data or timeout
    4. On data: send chunk, then batch additional data for up to 3s
    5. On timeout: close connection without sending body (no tickle)
    """
    serial = extract_serial_from_request(request)
    if not serial:
        return web.json_response({"error": "Device serial required"}, status=400)

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    # Parse body supporting both formats (named fields or objects array)
    session, chunked, objects = parse_subscribe_body(body)
    if not session:
        session = f"session_{serial}_{int(time.time() * 1000)}"

    # Move service references up so they're available for MAC resolution
    state_service: DeviceStateService = request.app["state_service"]
    subscription_manager: SubscriptionManager = request.app["subscription_manager"]

    # Some devices (e.g. Display-2.12) only send their MAC at entry time.
    # Their session ID is <mac><serial>, so extract the real serial from it.
    mac_alias = None
    if session and looks_like_mac_serial(serial):
        extracted = extract_serial_from_session(session, serial)
        if extracted and not await is_mac_alias_trusted(request, serial, extracted):
            logger.warning(
                f"Not aliasing MAC {serial} to {extracted}: serial is owned by another user"
            )
            extracted = None
        if extracted:
            logger.debug(f"Resolved MAC-only device {serial} to serial {extracted} via session ID")
            mac_alias = serial.lower()
            real_serial = extracted
            request.app["mac_to_serial"][mac_alias] = real_serial
            serial = real_serial
            await adopt_mac_ownership(request, mac_alias, real_serial)
            # Persist MAC->serial mapping so PUT handler survives restarts
            await state_service.upsert_object(
                DeviceObject(
                    serial=f"{MAC_ALIAS_SERIAL_PREFIX}{mac_alias}",
                    object_key="mac_alias",
                    object_revision=1,
                    object_timestamp=int(time.time() * 1000),
                    value={"serial": real_serial},
                    updated_at=datetime.now(),
                )
            )
            # Migrate any MAC-keyed objects to real serial
            mac_objects = state_service.get_objects_by_serial(mac_alias.upper())
            if mac_objects:
                logger.debug(
                    f"Migrating {len(mac_objects)} objects from {mac_alias.upper()} to {real_serial}"
                )
                for mac_obj in mac_objects:
                    # Rewrite object_key if it contains the MAC
                    new_key = mac_obj.object_key
                    if new_key.endswith(mac_alias):
                        new_key = new_key[: -len(mac_alias)] + real_serial.lower()
                    await state_service.upsert_object(
                        DeviceObject(
                            serial=real_serial,
                            object_key=new_key,
                            object_revision=mac_obj.object_revision,
                            object_timestamp=mac_obj.object_timestamp,
                            value=mac_obj.value,
                            updated_at=datetime.now(),
                        )
                    )
                await state_service.delete_device(mac_alias.upper())
                logger.debug(f"Migration complete, deleted MAC device {mac_alias.upper()}")

    weave_device_id = extract_weave_device_id(request)

    # Log device-reported wake duration (X-nl-longest-wake is device-to-server only)
    longest_wake = request.headers.get("X-nl-longest-wake")
    if longest_wake:
        logger.debug(f"Device {serial} reported longest-wake: {longest_wake}s")

    logger.debug(
        f"Subscribe from {serial}: chunked={chunked}, {len(objects)} objects, session={session}, "
        f"suspend_max={settings.suspend_time_max}s, connection_hold={settings.connection_hold_timeout}s"
    )
    for obj in objects:  # Log all objects
        logger.debug(
            f"  Object: key={obj.get('object_key')} rev={obj.get('object_revision')} ts={obj.get('object_timestamp')}"
        )

    if not isinstance(objects, list):
        return web.Response(text="Invalid request: objects array required", status=400)

    response_objects: list[DeviceObject] = []
    # Track which client objects we processed (those with valid object_key)
    processed_client_objects: list[dict[str, Any]] = []

    # Process each object from the device
    for client_obj in objects:
        object_key = client_obj.get("object_key")
        if not object_key:
            continue

        # Rewrite MAC-based object keys to real serial-based keys
        if mac_alias and object_key.endswith(mac_alias):
            object_key = object_key[: -len(mac_alias)] + serial.lower()
            client_obj = {**client_obj, "object_key": object_key}  # rewrite in dict too

        processed_client_objects.append(client_obj)
        object_revision = client_obj.get("object_revision", 0)
        object_timestamp = client_obj.get("object_timestamp", 0)
        value = client_obj.get("value")

        # Get current server state
        server_obj = state_service.get_object(serial, object_key)

        # Check if this is an UPDATE from the device
        # (has value, and revision/timestamp are 0 or not provided)
        is_update = (
            value is not None
            and (object_revision == 0 or object_revision is None)
            and (object_timestamp == 0 or object_timestamp is None)
        )

        # Special case: target_change_pending is transient - device clears it after acknowledging
        # Always accept target_change_pending:false from device to avoid update loops
        if (
            value is not None
            and object_key.startswith("shared.")
            and value.get("target_change_pending") is False
            and server_obj
            and server_obj.value.get("target_change_pending") is True
        ):
            logger.debug(f"Device cleared target_change_pending for {object_key}")
            updated_value = {**server_obj.value, "target_change_pending": False}
            await state_service.upsert_object(
                DeviceObject(
                    serial=serial,
                    object_key=object_key,
                    object_revision=server_obj.object_revision,
                    object_timestamp=server_obj.object_timestamp,
                    value=updated_value,
                    updated_at=datetime.now(),
                )
            )
            # Update server_obj reference for later use
            server_obj = state_service.get_object(serial, object_key)

        if is_update:
            # Device is sending us an update
            existing_value = server_obj.value if server_obj else {}
            merged_value = {**existing_value, **(value or {})}

            # Store weave_device_id if provided
            if weave_device_id:
                merged_value["weave_device_id"] = weave_device_id

            # Apply object-type specific logic
            if object_key == f"device.{serial}":
                # Preserve fan timer state for device objects
                merged_value = preserve_fan_timer_state(existing_value, merged_value, serial)

                # Auto-assign structure_id based on device owner if needed
                from nolongerevil.utils.structure_assignment import needs_structure_id

                if needs_structure_id(merged_value):
                    device_owner = await state_service.storage.get_device_owner(serial)
                    if device_owner:
                        result = assign_structure_id(merged_value, device_owner.user_id, serial)
                        if result.get("assigned"):
                            await state_service.storage.update_user_away_status(
                                device_owner.user_id
                            )
                            await state_service.storage.sync_user_weather_from_device(
                                device_owner.user_id
                            )

                # Sync user state when away or postal_code changes
                if value and ("away" in value or "postal_code" in value):
                    device_owner = await state_service.storage.get_device_owner(serial)
                    if device_owner:
                        await state_service.storage.update_user_away_status(device_owner.user_id)
                        await state_service.storage.sync_user_weather_from_device(
                            device_owner.user_id
                        )

            # Check if values actually changed
            values_equal = server_obj and _values_equal(server_obj.value, merged_value)
            new_revision = (
                (server_obj.object_revision if server_obj else 0)
                if values_equal
                else (server_obj.object_revision if server_obj else 0) + 1
            )
            new_timestamp = int(time.time() * 1000)

            # Save the update
            server_obj = await state_service.upsert_object(
                DeviceObject(
                    serial=serial,
                    object_key=object_key,
                    object_revision=new_revision,
                    object_timestamp=new_timestamp,
                    value=merged_value,
                    updated_at=datetime.now(),
                )
            )

        # Build response object
        if server_obj:
            response_objects.append(server_obj)
        else:
            # No server state yet - create placeholder
            response_objects.append(
                DeviceObject(
                    serial=serial,
                    object_key=object_key,
                    object_revision=0,
                    object_timestamp=0,
                    value={},
                    updated_at=datetime.now(),
                )
            )

    # Find outdated objects (server has newer data than client)
    # Per rev/ts spec: timestamp is sole authority
    outdated_objects: list[DeviceObject] = []
    objects_to_merge: list[tuple[dict[str, Any], DeviceObject]] = []

    for i, client_obj in enumerate(processed_client_objects):
        response_obj = response_objects[i]
        client_timestamp = client_obj.get("object_timestamp", 0)
        object_key = client_obj.get("object_key", "")

        # Use timestamp-only comparison (no revision tiebreaker)
        server_newer = _is_server_newer(
            response_obj.object_timestamp,
            client_timestamp,
        )

        if server_newer:
            # Server has newer data - send our data to device
            outdated_objects.append(response_obj)
        elif client_timestamp > response_obj.object_timestamp:
            # Client has newer data (timestamp only, no revision tiebreaker)
            # Equal timestamps = already synced, no merge needed
            objects_to_merge.append((client_obj, response_obj))

    # Merge client updates that are newer than server
    for client_obj, server_obj in objects_to_merge:
        object_key = client_obj.get("object_key")
        client_value = client_obj.get("value")
        if client_value and object_key:
            merged_value = {**server_obj.value, **client_value}
            await state_service.upsert_object(
                DeviceObject(
                    serial=serial,
                    object_key=object_key,
                    object_revision=client_obj.get("object_revision", 0),
                    object_timestamp=client_obj.get("object_timestamp", 0),
                    value=merged_value,
                    updated_at=datetime.now(),
                )
            )

    # Before any structure bucket is sent back, drop a manual eco flag the
    # device has already left.
    await _sync_manual_eco_from_device(state_service, serial)

    # Include user + structure buckets for paired devices.
    # The user bucket's "name" field completes pairing on the device.
    # The structure bucket alone is not sufficient — the device requires
    # the user bucket first.
    storage: SQLModelService | None = request.app.get("storage")
    if storage:
        owner = await storage.get_device_owner(serial)
        if owner:
            now_ts = int(time.time() * 1000)

            # User bucket — triggers pairing completion via "name" field.
            # Only send if device doesn't already have the latest version.
            user_key = f"user.{owner.user_id}"
            has_user_in_outdated = any(obj.object_key == user_key for obj in outdated_objects)
            if not has_user_in_outdated:
                user_obj = state_service.get_object(serial, user_key)
                if not user_obj:
                    user_obj = DeviceObject(
                        serial=serial,
                        object_key=user_key,
                        object_revision=1,
                        object_timestamp=now_ts,
                        value={"name": owner.user_id},
                        updated_at=datetime.now(),
                    )
                    await state_service.upsert_object(user_obj)
                    logger.info(f"Created user bucket {user_key} for paired device {serial}")

                # Check if device already has this version (matching timestamp)
                client_user = next(
                    (o for o in processed_client_objects if o.get("object_key") == user_key),
                    None,
                )
                client_ts = client_user.get("object_timestamp", 0) if client_user else 0

                if client_ts < user_obj.object_timestamp:
                    outdated_objects.append(user_obj)
                    logger.debug(f"Including user bucket {user_key} for paired device {serial}")

            # Structure bucket — establishes device-home association
            structure_id = derive_structure_id(owner.user_id)
            structure_key = f"structure.{structure_id}"
            has_structure = any(obj.object_key == structure_key for obj in outdated_objects)
            if not has_structure:
                structure_obj = state_service.get_object(serial, structure_key)
                if not structure_obj:
                    structure_obj = DeviceObject(
                        serial=serial,
                        object_key=structure_key,
                        object_revision=1,
                        object_timestamp=now_ts,
                        value={
                            "name": "Home",
                            "devices": [serial],
                        },
                        updated_at=datetime.now(),
                    )
                    await state_service.upsert_object(structure_obj)
                    logger.info(
                        f"Created structure bucket {structure_key} for paired device {serial}"
                    )

                # Check if device already has this version
                client_structure = next(
                    (o for o in processed_client_objects if o.get("object_key") == structure_key),
                    None,
                )
                client_struct_ts = (
                    client_structure.get("object_timestamp", 0) if client_structure else 0
                )

                first_time = serial not in _structure_sent
                if client_struct_ts < structure_obj.object_timestamp or first_time:
                    _structure_sent.add(serial)
                    outdated_objects.append(structure_obj)
                    logger.debug(
                        f"Including structure bucket {structure_key} for paired device {serial}"
                        f"{' (first connect)' if first_time else ''}"
                    )

    # Include default structure bucket for unclaimed devices (enables away mode)
    if storage:
        owner = await storage.get_device_owner(serial) if storage else None
        if not owner:
            structure_key = "structure.default"
            has_structure = any(obj.object_key == structure_key for obj in outdated_objects)
            if not has_structure:
                structure_obj = state_service.get_object(serial, structure_key)
                if structure_obj:
                    client_structure = next(
                        (
                            o
                            for o in processed_client_objects
                            if o.get("object_key") == structure_key
                        ),
                        None,
                    )
                    client_struct_ts = (
                        client_structure.get("object_timestamp", 0) if client_structure else 0
                    )
                    first_time = serial not in _structure_sent
                    if client_struct_ts < structure_obj.object_timestamp or first_time:
                        _structure_sent.add(serial)
                        outdated_objects.append(structure_obj)
                        logger.debug(
                            f"Including default structure bucket for unclaimed device {serial}"
                            f"{' (first connect)' if first_time else ''}"
                        )

    # =========================================================================
    # Response handling - chunked vs non-chunked mode
    # =========================================================================
    # Chunked vs non-chunked:
    # - Chunked: Send headers immediately, device can sleep, then send body
    # - Non-chunked: Must send body within 7 seconds or device times out
    # =========================================================================

    if not chunked:
        # Non-chunked mode - respond immediately (7s timeout on device side)
        if outdated_objects:
            formatted_objs = objects_to_device_keys(
                [format_object_for_response(obj) for obj in outdated_objects], mac_alias
            )
            return web.json_response(
                serialize_objects(request, formatted_objs),
                headers=_make_response_headers(),
            )
        return web.json_response(
            serialize_objects(request, []),
            headers=_make_response_headers(),
        )

    # =========================================================================
    # Chunked mode
    # =========================================================================
    # 1. Send headers with Transfer-Encoding: chunked immediately
    # 2. Device receives headers → becomes eligible to sleep
    # 3. If updates available: send body immediately, close connection
    # 4. If no updates: hold connection, wait for push data or timeout
    # 5. On data: send chunk, batch additional data for up to 3s, close
    # 6. On timeout: close connection without body (no tickle)
    # =========================================================================

    # Determine if we should disable defer window (pushing temp changes)
    # Must check BEFORE response.prepare() since headers are sent there
    include_disable_defer = bool(outdated_objects) and _contains_temperature_fields(
        outdated_objects
    )

    # Create chunked streaming response
    response_headers = {
        "Content-Type": "application/json",
        "Transfer-Encoding": "chunked",
        "X-nl-service-timestamp": str(int(time.time() * 1000)),
        "X-nl-suspend-time-max": str(settings.suspend_time_max),
        "X-nl-defer-device-window": str(settings.defer_device_window),
    }
    if include_disable_defer:
        response_headers["X-nl-disable-defer-window"] = str(settings.disable_defer_window)

    response = web.StreamResponse(status=200, headers=response_headers)

    # Send headers immediately - device can now sleep
    await response.prepare(request)
    logger.debug(
        f"Sent chunked headers to {serial}, device can now sleep "
        f"(disable_defer={include_disable_defer})"
    )

    # If we have outdated objects, send them immediately
    if outdated_objects:
        formatted_objs = objects_to_device_keys(
            [format_object_for_response(obj) for obj in outdated_objects], mac_alias
        )
        logger.debug(f"Sending {len(outdated_objects)} outdated object(s) immediately for {serial}")
        body_data = json.dumps(serialize_objects(request, formatted_objs)).encode("utf-8")
        await response.write(body_data)
        await response.write_eof()
        return response

    # No immediate updates - hold connection and wait for server-push
    subscription = await subscription_manager.add_long_poll_subscription(serial, session)

    if subscription is None:
        # Too many subscriptions - send empty response and close
        logger.warning(f"Too many subscriptions for {serial}")
        await response.write(json.dumps(serialize_objects(request, [])).encode("utf-8"))
        await response.write_eof()
        return response

    logger.debug(
        f"Holding chunked connection for {serial} (subscription={subscription.id}, session={session}), "
        f"server closes at {settings.connection_hold_timeout:.0f}s (device safety-net timer at {settings.suspend_time_max}s)"
    )

    # Direct queue access - no lookup needed
    notify_queue = subscription.notify_queue
    data_sent = False
    changed_objects = None

    try:
        # Hold connection until data arrives, timeout, or device disconnects.
        # On timeout, close cleanly (no tickle) — the close itself wakes the
        # device via WoWLAN and triggers a resubscribe.
        try:
            changed_objects = await asyncio.wait_for(
                notify_queue.get(),
                timeout=settings.connection_hold_timeout,
            )
            # Real data arrived - send it to wake the device
            body_bytes = json.dumps(
                serialize_objects(request, objects_to_device_keys(changed_objects, mac_alias))
            ).encode("utf-8")
            await response.write(body_bytes)
            data_sent = True
            total_bytes = len(body_bytes)
            chunk_count = 1
            changed_objects = None  # written successfully, clear pending ref

            # Batch loop: hold the connection briefly for additional data.
            # The device resets its 5s closing timer on each chunk, so we can
            # safely wait up to INTER_CHUNK_BATCH_TIMEOUT (3s) between chunks.
            while True:
                try:
                    changed_objects = await asyncio.wait_for(
                        notify_queue.get(),
                        timeout=INTER_CHUNK_BATCH_TIMEOUT,
                    )
                    body_bytes = json.dumps(
                        serialize_objects(
                            request, objects_to_device_keys(changed_objects, mac_alias)
                        )
                    ).encode("utf-8")
                    await response.write(body_bytes)
                    total_bytes += len(body_bytes)
                    chunk_count += 1
                    changed_objects = None
                except TimeoutError:
                    # No more data within batch window - done
                    break

            logger.info(
                f"Subscription {subscription.id}: sent {chunk_count} chunk(s), "
                f"{total_bytes} bytes total to {serial}"
            )

        except TimeoutError:
            # Server hold timeout expired — this is the normal path.
            # Closing the connection wakes the device via WoWLAN → resubscribe.
            # DO NOT send a tickle/empty body — just close cleanly.
            sub_count = subscription_manager.get_subscription_count(serial)
            if sub_count > 1:
                logger.info(
                    f"Subscription {subscription.id}: held dead connection for "
                    f"{settings.connection_hold_timeout:.0f}s — device already resubscribed"
                )
            else:
                logger.debug(
                    f"Subscription {subscription.id}: server hold timeout at "
                    f"{settings.connection_hold_timeout:.0f}s"
                )

    except (asyncio.CancelledError, ConnectionResetError, ConnectionError) as e:
        # Device disconnected (network change, reboot, or NAT timeout)
        logger.info(f"Subscription {subscription.id}: connection closed ({type(e).__name__}): {e}")
        # Buffer undelivered data so the next subscribe replays it
        if changed_objects is not None:
            await subscription_manager.store_pending_push(serial, changed_objects)

    finally:
        logger.debug(f"Removing subscription {subscription.id} for {serial}")
        await subscription_manager.remove_long_poll_subscription(subscription)

    # Only terminate chunked response if we actually sent data
    # Empty body (0\r\n\r\n) is a "tickle" that forces reconnect
    # On timeout, device has already resubscribed, so don't send tickle
    if data_sent:
        try:
            await response.write_eof()
            logger.debug(f"Subscription {subscription.id}: write_eof completed for {serial}")
        except (ConnectionResetError, ConnectionError) as e:
            logger.info(
                f"Subscription {subscription.id}: write_eof failed ({type(e).__name__}): {e}"
            )

    return response


async def handle_transport_put(request: web.Request) -> web.Response:
    """Handle POST /nest/transport/put - device state updates."""
    serial = extract_serial_from_request(request)
    if not serial:
        return web.json_response({"error": "Device serial required"}, status=400)

    state_service: DeviceStateService = request.app["state_service"]

    # Resolve MAC-only devices to their real serial
    serial, mac_alias = resolve_mac_alias(request, serial)

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    # Parse body supporting both formats (objects array or bucket-keyed)
    _session, objects = parse_put_body(body)
    if not isinstance(objects, list):
        return web.Response(text="Invalid request: objects array required", status=400)

    weave_device_id = extract_weave_device_id(request)
    response_objects: list[dict[str, Any]] = []
    device_object_changed = False

    for client_obj in objects:
        object_key = client_obj.get("object_key")
        value = client_obj.get("value")

        # Rewrite MAC-based object keys to real serial-based keys
        if mac_alias and object_key and object_key.endswith(mac_alias):
            object_key = object_key[: -len(mac_alias)] + serial.lower()

        if not object_key or not value:
            logger.warning(f"No value provided for {serial}/{object_key}")
            continue

        # Get existing state
        server_obj = state_service.get_object(serial, object_key)

        # Check conditional write (if_object_revision must match server's revision)
        if_rev = client_obj.get("if_object_revision")
        if if_rev is not None:
            server_rev = server_obj.object_revision if server_obj else 0
            if if_rev != server_rev:
                # CAS conflict: reject this bucket's write but keep processing
                # the rest.  Return rev/ts/key only — no value echo.  Including
                # value here would overwrite the device's local state (the
                # fields it was trying to PUT) and clear its dirty flags,
                # silently dropping the rejected write with no retry.  Without
                # value, the device keeps its local state, dirty flags survive,
                # and it retries the PUT next cycle with the updated revision.
                logger.debug(
                    f"PUT: Conditional write conflict for {object_key}: "
                    f"if_object_revision={if_rev} != server_revision={server_rev}, "
                    f"skipping merge (device will retry with updated revision)"
                )
                response_objects.append(
                    {
                        "object_revision": server_obj.object_revision if server_obj else 0,
                        "object_timestamp": server_obj.object_timestamp if server_obj else 0,
                        "object_key": object_key,
                    }
                )
                continue

        # Log base_object_revision (informational only, no rejection)
        base_rev = client_obj.get("base_object_revision")
        if base_rev is not None:
            logger.debug(f"PUT: {object_key} base_object_revision={base_rev}")

        existing_value = server_obj.value if server_obj else {}
        merged_value = {**existing_value, **value}

        # Store weave_device_id if provided
        if weave_device_id:
            merged_value["weave_device_id"] = weave_device_id

        # Preserve fan timer for device objects
        if object_key == f"device.{serial}":
            device_object_changed = True
            merged_value = preserve_fan_timer_state(existing_value, merged_value, serial)

        # Check if values changed
        values_changed = not server_obj or not _values_equal(server_obj.value, merged_value)
        new_revision = (
            ((server_obj.object_revision if server_obj else 0) + 1)
            if values_changed
            else (server_obj.object_revision if server_obj else 0)
        )
        # Only bump timestamp when values actually changed. Duplicate PUTs with
        # identical values would advance the server timestamp while the device
        # tracks the older timestamp, causing a spurious full-bucket push on the
        # next subscribe that can override the device's local schedule.
        new_timestamp = (
            int(time.time() * 1000)
            if values_changed
            else (server_obj.object_timestamp if server_obj else int(time.time() * 1000))
        )

        # Save update
        new_obj = DeviceObject(
            serial=serial,
            object_key=object_key,
            object_revision=new_revision,
            object_timestamp=new_timestamp,
            value=merged_value,
            updated_at=datetime.now(),
        )
        await state_service.upsert_object(new_obj)

        # Build response — rev/ts/key only, no value echo.
        # The device already knows what it sent, and the subscribe channel
        # handles server→device pushes.  Echoing the full merged bucket here
        # caused stale target_temperature from the server's stored state to
        # overwrite the device's schedule-derived setpoint (race between
        # HVAC-state PUT and SetTargetTemperature on the device side).
        response_obj: dict[str, Any] = {
            "object_revision": new_obj.object_revision,
            "object_timestamp": new_obj.object_timestamp,
            "object_key": new_obj.object_key,
        }

        response_objects.append(response_obj)

    # Sync user state if device object changed
    if device_object_changed:
        await _sync_manual_eco_from_device(state_service, serial)
        device_owner = await state_service.storage.get_device_owner(serial)
        if device_owner:
            await state_service.storage.update_user_away_status(device_owner.user_id)
            await state_service.storage.sync_user_weather_from_device(device_owner.user_id)

    # NOTE: Previously notified long-poll subscribers here with the full merged
    # bucket after every PUT.  This was always redundant (the device already
    # receives the same data in the PUT response) and created a race condition:
    # if TCP delivery of the subscribe chunk was delayed even 1-2 seconds past a
    # schedule transition, the stale target_temperature from the pre-schedule
    # state would overwrite the schedule-set value.  Removed 2026-02-10.
    #
    # NOTE: Previously piggybacked shared.{serial} on every PUT response as a
    # "reliable sync point."  This caused stale target_temperature values from
    # old user commands to be re-pushed to the device after server restarts or
    # eco-exit, overriding the device's schedule-derived setpoint.  The subscribe
    # path already handles pushing newer server data via timestamp comparison,
    # which is the correct mechanism.  Removed 2026-02-09.

    return web.json_response(
        serialize_objects(request, objects_to_device_keys(response_objects, mac_alias)),
        headers=_make_response_headers(),
    )


async def _sync_manual_eco_from_device(state_service: DeviceStateService, serial: str) -> None:
    """Clear structure manual_eco_all once the device reports it left manual eco.

    The firmware exits manual eco on its own when the setpoint changes (dial,
    Nest app, HA/HomeKit). Without this, manual_eco_all stays true and HA keeps
    showing Eco on / preset away, and the stale flag is re-sent to the device
    on its next first-connect structure push.

    Only clears when the device's eco.mode_update_timestamp is newer than the
    server's manual_eco_timestamp, so a device report from before an Eco-on
    command lands cannot undo that command.
    """
    device_obj = state_service.get_object(serial, f"device.{serial}")
    eco = device_obj.value.get("eco") if device_obj else None
    if not isinstance(eco, dict) or eco.get("mode") == "manual-eco":
        return
    exited_at = eco.get("mode_update_timestamp")
    if not isinstance(exited_at, (int, float)):
        return

    for obj in state_service.get_objects_by_serial(serial):
        if not obj.object_key.startswith("structure.") or not obj.value.get("manual_eco_all"):
            continue
        if exited_at <= obj.value.get("manual_eco_timestamp", 0):
            continue
        await state_service.merge_object_values(
            serial=serial,
            object_key=obj.object_key,
            values={"manual_eco_all": False, "manual_eco_timestamp": int(time.time())},
            revision=obj.object_revision + 1,
            timestamp=int(time.time() * 1000),
        )
        logger.info(
            f"Device {serial} left manual eco (eco.mode={eco.get('mode')}); "
            f"cleared manual_eco_all on {obj.object_key}"
        )


def _values_equal(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Check if two value dictionaries are equal."""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return a == b


def _is_server_newer(server_ts: int, client_ts: int) -> bool:
    """Determine if server data is newer than client data.

    Per the rev/ts protocol spec:
    https://github.com/cjserio/nest-thermostat-protocol-docs/blob/main/server_rev_ts_guide.md

    1. Compare timestamps only - larger timestamp wins
    2. Zero timestamp means "no data" - always yields to non-zero
    3. Equal timestamps means already synced - no action needed
    """
    # Special case: client ts=0 means "no data", server should send its data
    if client_ts == 0:
        return True

    # Special case: server ts=0 means "no data", server has nothing to send
    if server_ts == 0:
        return False

    # Timestamp comparison only - no revision tiebreaker
    # Equal timestamps = already synced
    return server_ts > client_ts


def create_transport_routes(
    app: web.Application,
    state_service: DeviceStateService,
    subscription_manager: SubscriptionManager,
    device_availability: DeviceAvailability,
) -> None:
    """Register transport routes."""
    app["state_service"] = state_service
    app["subscription_manager"] = subscription_manager
    app["device_availability"] = device_availability
    app["mac_to_serial"] = {}  # MAC (lowercase, no colons) -> real serial (uppercase)

    # Device object listing - specific route first
    app.router.add_get("/nest/transport/device/{serial}", handle_transport_get)

    # Long-poll subscription - both direct and versioned paths (e.g., /nest/transport, /nest/transport/v7/subscribe)
    app.router.add_post("/nest/transport", handle_transport_subscribe)
    app.router.add_post("/nest/transport/{version}/subscribe", handle_transport_subscribe)

    # State updates - both direct and versioned paths (e.g., /nest/transport/put, /nest/transport/v7/put)
    app.router.add_post("/nest/transport/put", handle_transport_put)
    app.router.add_post("/nest/transport/{version}/put", handle_transport_put)

    # Legacy czfe paths - catch all for GET requests to transport
    app.router.add_get("/nest/transport/{path:.*}", handle_transport_get)
