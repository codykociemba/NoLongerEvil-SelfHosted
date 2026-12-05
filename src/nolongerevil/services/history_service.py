"""Change-based history of each thermostat's temperatures and HVAC activity.

A sample is written only when a tracked value changes (current temperature is
rounded to 0.1 °C first, so sensor noise doesn't create rows). Each sample
holds until the next one, which makes HVAC on/off transitions exact and keeps
storage small. Availability changes are recorded too, so a client can leave
out the time a device was offline when it adds up runtime.
"""

import asyncio
import contextlib
import time
from typing import Any

from nolongerevil.lib.logger import get_logger
from nolongerevil.lib.mac_alias import MAC_ALIAS_SERIAL_PREFIX
from nolongerevil.lib.types import DeviceStateChange
from nolongerevil.models.history import HistorySampleModel
from nolongerevil.services.device_availability import DeviceAvailability
from nolongerevil.services.device_state_service import DeviceStateService
from nolongerevil.services.sqlmodel_service import SQLModelService

logger = get_logger(__name__)

PRUNE_INTERVAL_SECONDS = 3600

# The fields compared to decide whether a new sample is needed (everything but ts).
TRACKED_FIELDS = (
    "available",
    "current_temperature",
    "target_temperature",
    "target_temperature_low",
    "target_temperature_high",
    "humidity",
    "mode",
    "heating",
    "cooling",
    "fan",
    "away",
)

_HEAT_STATES = (
    "hvac_heater_state",
    "hvac_heat_x2_state",
    "hvac_heat_x3_state",
    "hvac_aux_heater_state",
    "hvac_emer_heat_state",
    "hvac_alt_heat_state",
)
_COOL_STATES = ("hvac_ac_state", "hvac_cool_x2_state", "hvac_cool_x3_state")


def _round(value: Any, digits: int) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), digits)


def sample_to_dict(sample: HistorySampleModel) -> dict[str, Any]:
    """Serialize a sample for the Control API."""
    return {
        "ts": sample.ts,
        "available": bool(sample.available),
        "current_temperature": sample.current_temperature,
        "target_temperature": sample.target_temperature,
        "target_temperature_low": sample.target_temperature_low,
        "target_temperature_high": sample.target_temperature_high,
        "humidity": sample.humidity,
        "mode": sample.mode,
        "heating": bool(sample.heating),
        "cooling": bool(sample.cooling),
        "fan": bool(sample.fan),
        "away": bool(sample.away),
    }


class HistoryService:
    """Records history samples and prunes those past the retention window."""

    def __init__(
        self,
        storage: SQLModelService,
        state_service: DeviceStateService,
        device_availability: DeviceAvailability,
        retention_days: int,
    ) -> None:
        self._storage = storage
        self._state_service = state_service
        self._device_availability = device_availability
        self.retention_days = retention_days
        # serial -> tracked-field values of the latest stored sample
        self._last: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._prune_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the hourly prune loop."""
        self._prune_task = asyncio.create_task(self._prune_loop())
        logger.info(f"History recording enabled (retention={self.retention_days}d)")

    async def stop(self) -> None:
        """Stop pruning and close every device's history as unavailable.

        Without the closing sample, a device that was heating when the server
        stopped would look like it heated for the whole downtime.
        """
        if self._prune_task:
            self._prune_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._prune_task
            self._prune_task = None
        for serial in list(self._last):
            await self.record(serial, available=False)

    async def on_state_change(self, change: DeviceStateChange) -> None:
        """State-change callback: record when a device or shared bucket changes."""
        if change.object_key.startswith(("device.", "shared.")):
            await self.record(change.serial)

    async def on_availability_change(self, serial: str, available: bool) -> None:
        """Availability callback."""
        await self.record(serial, available=available)

    async def forget(self, serial: str) -> None:
        """Drop a deleted device's history."""
        async with self._lock:
            self._last.pop(serial, None)
            await self._storage.delete_history(serial)

    def snapshot(self, serial: str, available: bool | None = None) -> dict[str, Any]:
        """Build the tracked-field values for a device's current state."""
        device_obj = self._state_service.get_object(
            serial, f"device.{serial.lower()}"
        ) or self._state_service.get_object_by_prefix(serial, "device.")
        shared_obj = self._state_service.get_object(
            serial, f"shared.{serial.lower()}"
        ) or self._state_service.get_object_by_prefix(serial, "shared.")
        device = device_obj.value if device_obj else {}
        shared = shared_obj.value if shared_obj else {}

        def pick(key: str) -> Any:
            # Same precedence as format_device_status: shared, then device.
            value = shared.get(key)
            return value if value is not None else device.get(key)

        if available is None:
            available = self._device_availability.is_available(serial)

        return {
            "available": int(available),
            "current_temperature": _round(pick("current_temperature"), 1),
            "target_temperature": _round(pick("target_temperature"), 2),
            "target_temperature_low": _round(pick("target_temperature_low"), 2),
            "target_temperature_high": _round(pick("target_temperature_high"), 2),
            "humidity": _round(device.get("current_humidity"), 0),
            "mode": pick("target_temperature_type"),
            "heating": int(any(bool(shared.get(k)) for k in _HEAT_STATES)),
            "cooling": int(any(bool(shared.get(k)) for k in _COOL_STATES)),
            "fan": int(bool(shared.get("hvac_fan_state"))),
            "away": int(bool(shared.get("away"))),
        }

    async def record(
        self, serial: str, available: bool | None = None, ts: int | None = None
    ) -> bool:
        """Store a sample for a device if its tracked values changed.

        Returns:
            True if a sample was written
        """
        if serial.startswith(MAC_ALIAS_SERIAL_PREFIX):
            return False
        try:
            async with self._lock:
                current = self.snapshot(serial, available)
                last = self._last.get(serial)
                if last is None:
                    latest = await self._storage.get_latest_history_sample(serial)
                    if latest is not None:
                        last = {f: getattr(latest, f) for f in TRACKED_FIELDS}
                if last == current:
                    return False
                if last is None and current["current_temperature"] is None:
                    return False  # nothing known about this device yet
                sample = HistorySampleModel(
                    serial=serial,
                    ts=ts if ts is not None else int(time.time() * 1000),
                    **current,
                )
                await self._storage.add_history_sample(sample)
                self._last[serial] = current
                return True
        except Exception as e:
            logger.error(f"Failed to record history for {serial}: {e}")
            return False

    async def get_history(self, serial: str, from_ms: int, to_ms: int) -> list[dict[str, Any]]:
        """Samples in [from_ms, to_ms], led by the one in effect at from_ms."""
        samples = await self._storage.get_history(serial, from_ms, to_ms)
        return [sample_to_dict(s) for s in samples]

    async def prune(self, now_ms: int | None = None) -> int:
        """Delete samples older than the retention window."""
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        cutoff = now_ms - self.retention_days * 86_400_000
        deleted = await self._storage.prune_history(cutoff)
        if deleted:
            logger.info(f"Pruned {deleted} history sample(s)")
        return deleted

    async def _prune_loop(self) -> None:
        while True:
            try:
                await self.prune()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"History prune failed: {e}")
            await asyncio.sleep(PRUNE_INTERVAL_SECONDS)
