"""Weather service with caching and proxying."""

import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp

from nolongerevil.config import settings
from nolongerevil.lib.logger import get_logger
from nolongerevil.lib.types import WeatherData
from nolongerevil.services.abstract_device_state_manager import AbstractDeviceStateManager

logger = get_logger(__name__)

NEST_WEATHER_URL = "https://weather.nest.com/weather/v1"


class WeatherService:
    """Weather service with caching.

    Proxies requests to weather.nest.com and caches responses
    to reduce API calls.
    """

    def __init__(self, storage: AbstractDeviceStateManager) -> None:
        """Initialize the weather service.

        Args:
            storage: Storage backend for caching
        """
        self._storage = storage
        self._session: aiohttp.ClientSession | None = None
        # Latest readings from local outdoor sensors (MQTT): field -> (value,
        # time.monotonic() when it arrived). A field is absent when there is no
        # usable reading.
        self._local: dict[str, tuple[float, float]] = {}

    def _set_local(self, field: str, value: float | None) -> None:
        if value is None:
            self._local.pop(field, None)
        else:
            self._local[field] = (value, time.monotonic())

    def _get_local(self, field: str) -> float | None:
        reading = self._local.get(field)
        if reading is None:
            return None
        value, at = reading
        if time.monotonic() - at > settings.outdoor_sensor_max_age_seconds:
            return None
        return value

    def set_local_outdoor_temperature(self, temp_c: float | None) -> None:
        """Record a reading from a local outdoor temperature sensor.

        While the reading is fresh (OUTDOOR_SENSOR_MAX_AGE_SECONDS), it
        replaces the weather service's current temperature in the weather sent
        to thermostats and in the outdoor temperature sensor. None drops it, so
        the weather service's temperature is used again straight away.

        Args:
            temp_c: Temperature in Celsius, or None to drop the reading
        """
        self._set_local("temp_c", temp_c)

    def get_local_outdoor_temperature_c(self) -> float | None:
        """Return the local outdoor temperature if a fresh reading is known."""
        return self._get_local("temp_c")

    def set_local_outdoor_humidity(self, humidity: float | None) -> None:
        """Record a reading from a local outdoor humidity sensor.

        Like the temperature: while fresh, it replaces the weather service's
        current humidity in the weather sent to thermostats. None drops it.

        Args:
            humidity: Relative humidity in percent, or None to drop the reading
        """
        self._set_local("humidity", humidity)

    def get_local_outdoor_humidity(self) -> float | None:
        """Return the local outdoor humidity if a fresh reading is known."""
        return self._get_local("humidity")

    def _apply_local_readings(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the weather data with fresh local readings as the current ones.

        The cached response is left untouched: only the returned copy changes,
        so the weather service's own readings come back once the local sensors
        stop reporting. The forecast and other current conditions are kept.
        """
        temp_c = self.get_local_outdoor_temperature_c()
        humidity = self.get_local_outdoor_humidity()
        if (temp_c is None and humidity is None) or not isinstance(data, dict):
            return data
        result = dict(data)
        for key, value in data.items():
            if not isinstance(value, dict) or not isinstance(value.get("current"), dict):
                continue
            current = dict(value["current"])
            if temp_c is not None:
                current["temp_c"] = round(temp_c, 1)
                if "temp_f" in current:
                    current["temp_f"] = round(temp_c * 9 / 5 + 32, 1)
            if humidity is not None:
                # The weather service reports whole percent
                current["humidity"] = round(humidity)
            result[key] = {**value, "current": current}
        return result

    async def initialize(self) -> None:
        """Initialize the HTTP session.

        Note: SSL verification is disabled for weather.nest.com because it uses
        a private certificate authority (Nest Private Server Certificate Authority)
        that is not in public trust stores.
        """
        # Disable SSL verification for Nest's private CA
        connector = aiohttp.TCPConnector(ssl=False)
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=30),
        )
        logger.info("Weather service initialized (SSL verification disabled for Nest private CA)")

    async def close(self) -> None:
        """Close the HTTP session."""
        if self._session:
            await self._session.close()
            self._session = None
            logger.info("Weather service closed")

    def _is_cache_valid(self, weather: WeatherData) -> bool:
        """Check if cached weather data is still valid.

        Args:
            weather: Cached weather data

        Returns:
            True if cache is valid
        """
        age = datetime.now() - weather.fetched_at
        return age < timedelta(seconds=settings.weather_cache_ttl_seconds)

    async def get_weather(
        self,
        postal_code: str | None = None,
        country: str | None = None,
        query_string: str | None = None,
    ) -> dict[str, Any] | None:
        """Get weather data, using cache if available.

        Args:
            postal_code: Postal/ZIP code
            country: Country code (e.g., "US")
            query_string: Raw query string from request

        Returns:
            Weather data dictionary or None on error
        """
        # Determine cache key
        cache_postal = postal_code or "ip"
        cache_country = country or "auto"

        # Check cache
        cached = await self._storage.get_cached_weather(cache_postal, cache_country)
        if cached and self._is_cache_valid(cached):
            logger.debug(f"Weather cache hit for {cache_postal}/{cache_country}")
            return self._apply_local_readings(cached.data)

        # Fetch from Nest weather API
        logger.debug(f"Weather cache miss for {cache_postal}/{cache_country}, fetching...")

        try:
            data = await self._fetch_weather(query_string)
            if data:
                # Cache the result
                weather = WeatherData(
                    postal_code=cache_postal,
                    country=cache_country,
                    fetched_at=datetime.now(),
                    data=data,
                )
                await self._storage.cache_weather(weather)
                return self._apply_local_readings(data)
        except Exception as e:
            logger.error(f"Failed to fetch weather: {e}")

        # Return stale cache if available
        if cached:
            logger.warning(f"Returning stale weather cache for {cache_postal}/{cache_country}")
            return self._apply_local_readings(cached.data)

        return None

    async def get_outdoor_temperature_c(self) -> float | None:
        """Get the current outdoor temperature for the location the thermostat uses.

        The location is taken from the most recently cached weather response,
        which is keyed by the thermostat's own query (e.g. "94040,US"). Without
        such a response no location is known, and None is returned rather than
        querying the weather API without a location (which would geolocate the
        server instead of the house).

        A fresh reading from a local outdoor sensor wins, and needs no location.

        Returns:
            Temperature in Celsius, or None if no location or value is known
        """
        local = self.get_local_outdoor_temperature_c()
        if local is not None:
            return local

        cached = await self._storage.get_latest_cached_weather()
        if not cached:
            return None

        location = _find_location_key(cached.data)
        if not location:
            return None

        data = await self.get_weather(
            postal_code=cached.postal_code,
            country=cached.country,
            query_string=f"query={quote(location, safe=',')}",
        )
        if not data:
            return None

        current = (data.get(location) or {}).get("current") if isinstance(data, dict) else None
        if not isinstance(current, dict):
            return None
        temp_c = current.get("temp_c")
        if isinstance(temp_c, bool) or not isinstance(temp_c, (int, float)):
            return None
        return float(temp_c)

    async def _fetch_weather(self, query_string: str | None) -> dict[str, Any] | None:
        """Fetch weather data from Nest weather API.

        Args:
            query_string: Raw query string from original request

        Returns:
            Weather data dictionary or None on error
        """
        if not self._session:
            raise RuntimeError("Weather service not initialized")

        url = NEST_WEATHER_URL
        if query_string:
            url = f"{url}?{query_string}"

        logger.debug(f"Fetching weather from: {url}")

        try:
            async with self._session.get(url) as response:
                if response.status == 200:
                    result: dict[str, Any] = await response.json()
                    return result
                else:
                    logger.warning(f"Weather API returned status {response.status} for URL: {url}")
                    return None
        except aiohttp.ClientError as e:
            logger.error(f"Weather API request failed: {e}")
            return None


def _find_location_key(data: dict[str, Any] | None) -> str | None:
    """Return the location key of a Nest weather response, e.g. "94040,US"."""
    if not isinstance(data, dict):
        return None
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(value.get("current"), dict):
            return key
    return None
