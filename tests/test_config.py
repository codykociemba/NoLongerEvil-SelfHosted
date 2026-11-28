"""Tests for configuration module."""

from nolongerevil.config.environment import Settings


class TestSettings:
    """Tests for Settings class."""

    def test_default_values(self):
        """Test default configuration values."""
        settings = Settings()

        assert settings.api_origin == "http://localhost:8000"
        assert settings.server_port == 8000
        assert settings.control_port == 8082
        assert settings.entry_key_ttl_seconds == 3600
        assert settings.weather_cache_ttl_ms == 600000
        assert settings.max_subscriptions_per_device == 100
        assert settings.debug_logging is False

    def test_weather_cache_ttl_seconds(self):
        """Test weather cache TTL conversion."""
        settings = Settings(weather_cache_ttl_ms=300000)
        assert settings.weather_cache_ttl_seconds == 300.0

    def test_data_dir_property(self):
        """Test data directory property."""
        settings = Settings(sqlite3_db_path="./data/test.sqlite")
        assert settings.data_dir.name == "data"

    def test_env_override(self, monkeypatch):
        """Test environment variable override."""
        monkeypatch.setenv("SERVER_PORT", "8443")
        monkeypatch.setenv("DEBUG_LOGGING", "true")

        # Need to create new instance to pick up env vars
        settings = Settings()

        assert settings.server_port == 8443
        assert settings.debug_logging is True

    def test_mqtt_broker_url_plain_by_default(self):
        settings = Settings(mqtt_host="broker", mqtt_port=1883)
        assert settings.mqtt_broker_url == "mqtt://broker:1883"

    def test_mqtt_broker_url_tls(self, monkeypatch):
        monkeypatch.setenv("MQTT_HOST", "broker")
        monkeypatch.setenv("MQTT_PORT", "8883")
        monkeypatch.setenv("MQTT_TLS", "true")
        settings = Settings()
        assert settings.mqtt_broker_url == "mqtts://broker:8883"


class TestSecretFiles:
    """Secrets can be read from *_FILE paths (Docker secrets)."""

    def test_mqtt_password_from_file(self, tmp_path, monkeypatch):
        secret = tmp_path / "mqtt_password"
        secret.write_text("s3cret\n")
        monkeypatch.setenv("MQTT_PASSWORD_FILE", str(secret))
        assert Settings().mqtt_password == "s3cret"

    def test_control_password_and_user_from_file(self, tmp_path):
        user = tmp_path / "user"
        user.write_text("nest")
        pw = tmp_path / "pw"
        pw.write_text("pa ss\r\n")
        settings = Settings(mqtt_user_file=str(user), control_password_file=str(pw))
        assert settings.mqtt_user == "nest"
        assert settings.control_password == "pa ss"

    def test_plain_value_still_works(self, monkeypatch):
        monkeypatch.setenv("MQTT_PASSWORD", "plain")
        assert Settings().mqtt_password == "plain"

    def test_both_set_is_an_error(self, tmp_path, monkeypatch):
        import pytest

        secret = tmp_path / "pw"
        secret.write_text("x")
        monkeypatch.setenv("MQTT_PASSWORD", "plain")
        monkeypatch.setenv("MQTT_PASSWORD_FILE", str(secret))
        with pytest.raises(ValueError, match="both set"):
            Settings()

    def test_missing_file_is_an_error(self, tmp_path, monkeypatch):
        import pytest

        monkeypatch.setenv("MQTT_PASSWORD_FILE", str(tmp_path / "nope"))
        with pytest.raises(ValueError, match="Cannot read"):
            Settings()
