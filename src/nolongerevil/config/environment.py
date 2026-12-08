"""Environment configuration with validation."""

from pathlib import Path
from typing import Literal
from urllib.parse import urlparse, urlunparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Server configuration
    api_origin: str = Field(
        default="http://localhost:8000",
        description="Base URL for thermostat connections",
    )
    server_host: str = Field(
        default="0.0.0.0",
        description="Host/IP to bind the server",
    )
    server_port: int = Field(
        default=8000,
        description="Port for thermostat connections",
    )
    control_host: str = Field(
        default="0.0.0.0",
        description="Host/IP to bind control API server",
    )
    control_port: int = Field(
        default=8082,
        description="Port for control API (dashboard/automation)",
    )

    # Control panel login
    control_auth: bool = Field(
        default=False,
        description="Require a login for the control panel and control API",
    )
    control_password: str | None = Field(
        default=None,
        description="Set (or reset) the control panel password at startup",
    )
    control_trusted_ingress_ip: str = Field(
        default="172.30.32.2",
        description="Home Assistant ingress proxy address; inside the add-on its requests skip the login",
    )

    # TLS configuration
    cert_dir: str | None = Field(
        default=None,
        description="Directory containing TLS certificates",
    )

    # Entry key configuration
    entry_key_ttl_seconds: int = Field(
        default=3600,
        description="Pairing code expiration time in seconds",
    )

    # Weather configuration
    weather_cache_ttl_ms: int = Field(
        default=600000,
        description="Weather cache duration in milliseconds",
    )

    # Subscription configuration
    max_subscriptions_per_device: int = Field(
        default=100,
        description="Maximum concurrent subscriptions per device",
    )
    suspend_time_max: int = Field(
        default=300,
        ge=5,
        le=350,
        description="Maximum time (seconds) device may sleep before its safety-net wake timer fires. "
        "The server closes the connection BEFORE this to drive the subscribe cycle. "
        "Must not exceed ~350s due to WiFi keepalive probe timeout constraints. "
        "Recommended: 300 seconds.",
    )
    defer_device_window: int = Field(
        default=15,
        ge=0,
        le=3599,
        description="X-nl-defer-device-window: Delay (seconds) before device sends PUT "
        "after local changes. Batches 'dial turning' jitter into single request. "
        "0 = disabled (immediate PUT on every change). Recommended: 15-30.",
    )
    disable_defer_window: int = Field(
        default=60,
        ge=0,
        le=3599,
        description="X-nl-disable-defer-window: After pushing updates, temporarily disable "
        "defer delay for this many seconds. Allows immediate confirmation. "
        "Only sent when server pushes temperature/mode changes.",
    )

    # Pairing configuration
    require_device_pairing: bool = Field(
        default=False,
        description="Require devices to complete registration before transport access. "
        "When False, any device can PUT and subscribe without pairing.",
    )

    # Debug configuration
    debug_logging: bool = Field(
        default=False,
        description="Enable detailed request/response logging",
    )
    debug_logs_dir: str = Field(
        default="./data/debug-logs",
        description="Directory for debug log files",
    )
    store_device_logs: bool = Field(
        default=False,
        description="Store uploaded device logs to disk",
    )
    device_logs_dir: str = Field(
        default="./data/device-logs",
        description="Directory for device log files",
    )

    # Database configuration
    sqlite3_db_path: str = Field(
        default="./data/database.sqlite",
        description="Path to SQLite3 database file",
    )

    # MQTT configuration (from environment variables set by run.sh)
    mqtt_host: str | None = Field(
        default=None,
        description="MQTT broker hostname",
    )
    mqtt_port: int = Field(
        default=1883,
        description="MQTT broker port",
    )
    mqtt_tls: bool = Field(
        default=False,
        description="Connect to the MQTT broker over TLS (mqtts)",
    )
    mqtt_user: str | None = Field(
        default=None,
        description="MQTT username",
    )
    mqtt_password: str | None = Field(
        default=None,
        description="MQTT password",
    )
    mqtt_topic_prefix: str = Field(
        default="nolongerevil",
        description="Prefix for MQTT topics",
    )
    mqtt_discovery_prefix: str = Field(
        default="homeassistant",
        description="Home Assistant MQTT discovery prefix",
    )
    mqtt_outdoor_temperature_topic: str | None = Field(
        default=None,
        description=(
            "MQTT topic of a local outdoor temperature sensor. While it reports, "
            "its reading replaces the weather service's current temperature."
        ),
    )
    mqtt_outdoor_temperature_unit: Literal["C", "F"] = Field(
        default="C",
        description="Unit of the readings on MQTT_OUTDOOR_TEMPERATURE_TOPIC (C or F)",
    )
    mqtt_outdoor_humidity_topic: str | None = Field(
        default=None,
        description=(
            "MQTT topic of a local outdoor relative humidity sensor (percent). While "
            "it reports, its reading replaces the weather service's current humidity."
        ),
    )
    outdoor_sensor_max_age_seconds: int = Field(
        default=1800,
        gt=0,
        description=(
            "How long a local outdoor sensor reading is used after it arrives; "
            "after that the weather service's value is used again"
        ),
    )

    # Read a secret from a file instead (Docker secrets): <NAME>_FILE=/run/secrets/...
    mqtt_user_file: str | None = Field(
        default=None,
        description="File containing the MQTT username",
    )
    mqtt_password_file: str | None = Field(
        default=None,
        description="File containing the MQTT password",
    )
    control_password_file: str | None = Field(
        default=None,
        description="File containing the control panel password",
    )

    @model_validator(mode="after")
    def _read_secret_files(self) -> "Settings":
        """Fill secrets from their *_FILE paths, the way Docker secrets are passed."""
        for name in ("mqtt_user", "mqtt_password", "control_password"):
            path = getattr(self, f"{name}_file")
            if not path:
                continue
            if getattr(self, name):
                raise ValueError(
                    f"{name.upper()} and {name.upper()}_FILE are both set; use only one"
                )
            try:
                value = Path(path).read_text(encoding="utf-8")
            except OSError as e:
                raise ValueError(f"Cannot read {name.upper()}_FILE {path}: {e}") from e
            setattr(self, name, value.rstrip("\r\n"))
        return self

    @property
    def mqtt_broker_url(self) -> str | None:
        """Get MQTT broker URL from host/port."""
        if not self.mqtt_host:
            return None
        scheme = "mqtts" if self.mqtt_tls else "mqtt"
        return f"{scheme}://{self.mqtt_host}:{self.mqtt_port}"

    @property
    def api_origin_with_port(self) -> str:
        """Get API origin with explicit port for device URLs.

        URLs without explicit ports may cause the device to fail port extraction,
        breaking TCP keepalive offload (WoWLAN). This ensures the port is always
        explicit in URLs sent to devices.
        """
        parsed = urlparse(self.api_origin)
        if parsed.port is None:
            netloc = f"{parsed.hostname}:{self.server_port}"
            return urlunparse(parsed._replace(netloc=netloc))
        return self.api_origin

    @property
    def weather_cache_ttl_seconds(self) -> float:
        """Get weather cache TTL in seconds."""
        return self.weather_cache_ttl_ms / 1000.0

    @property
    def connection_hold_timeout(self) -> float:
        """Maximum time to hold a chunked subscribe connection open before closing it.

        The server closing the connection drives the subscribe cycle:
        1. Server closes → WoWLAN wakes device → device resubscribes
        2. Device's wake timer at suspend_time_max is only a safety net

        Must be shorter than BOTH:
        - suspend_time_max (so the server closes before the safety-net timer)
        - ~350s (WiFi keepalive probe timeout — exceeding this causes overlapping
          subscriptions as the device resubscribes without closing the old connection)
        """
        return float(self.suspend_time_max - 10)

    @property
    def data_dir(self) -> Path:
        """Get the data directory path."""
        return Path(self.sqlite3_db_path).parent

    def ensure_data_dir(self) -> None:
        """Ensure the data directory exists."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.debug_logging:
            Path(self.debug_logs_dir).mkdir(parents=True, exist_ok=True)


settings = Settings()
