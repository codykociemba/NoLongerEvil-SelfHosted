# NoLongerEvil Self-Hosted Server

[![Discord](https://img.shields.io/badge/Discord-Join%20Us-5865F2?logo=discord&logoColor=white)](https://discord.gg/hackhouse)
[![codecov](https://codecov.io/gh/codykociemba/NoLongerEvil-SelfHosted/graph/badge.svg)](https://codecov.io/gh/codykociemba/NoLongerEvil-SelfHosted)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![CI](https://github.com/codykociemba/NoLongerEvil-SelfHosted/actions/workflows/ci.yml/badge.svg)](https://github.com/codykociemba/NoLongerEvil-SelfHosted/actions/workflows/ci.yml)
[![GitHub Release](https://img.shields.io/github/v/release/codykociemba/NoLongerEvil-SelfHosted)](https://github.com/codykociemba/NoLongerEvil-SelfHosted/releases/latest)

A self-hosted server implementation for Nest thermostats, written in Python. This server emulates Nest cloud endpoints, allowing you to maintain control of your Nest thermostat locally without relying on external cloud services.

## Features

- **Full Nest Protocol Support**: Emulates Nest cloud API endpoints for seamless device communication
- **Dual-Port Architecture**: Separate APIs for thermostat communication and dashboard/automation
- **Long-Polling Subscriptions**: Real-time device state updates without constant polling
- **Temperature Safety Bounds**: Configurable min/max temperature limits to prevent extreme settings
- **Device Availability Tracking**: Monitor device connectivity with automatic timeout detection
- **Weather Service**: Proxied weather data with caching to reduce API calls
- **MQTT Integration**: Publish device state to MQTT brokers for Home Assistant integration
- **Home Assistant Auto-Discovery**: Automatic device discovery in Home Assistant via MQTT
- **Network Scanner**: Scan your local subnet to discover unconfigured Nest devices and point them at this server in one click
- **Device Credentials**: Captures and displays each thermostat's api_key in the dashboard for easy local API configuration
- **API Key Authentication**: Secure control API access with API keys
- **Device Sharing**: Share device access with other users
- **Persistent Storage**: SQLite3 database for reliable state persistence
- **Docker Support**: Easy deployment with Docker and Docker Compose

## Quick Start

### Pull from GitHub Container Registry (Easiest)

Pre-built images are published to `ghcr.io/codykociemba/nolongerevil-selfhosted` for every release. No build step required, works great on Unraid, TrueNAS, Portainer, or any Docker host.

```bash
docker run -d \
  -p 8000:8000 \
  -p 8082:8082 \
  -e API_ORIGIN=http://YOUR_SERVER_IP:8000 \
  -v nolongerevil-data:/app/data \
  ghcr.io/codykociemba/nolongerevil-selfhosted:latest
```

> Replace `YOUR_SERVER_IP` with the LAN IP of the machine running the container. Do not use `localhost` as Nest devices need a reachable IP.

**Unraid / TrueNAS / Portainer users:** Use the image `ghcr.io/codykociemba/nolongerevil-selfhosted:latest`, map host ports `8000` and `8082`, set the `API_ORIGIN` environment variable, and mount a volume to `/app/data` for persistence.

### Using Docker Compose

1. Clone the repository:
   ```bash
   git clone https://github.com/codykociemba/NoLongerEvil-SelfHosted.git
   cd NoLongerEvil-SelfHosted
   ```

2. Set the LAN IP of this machine (not `localhost`):
   ```bash
   echo "API_ORIGIN=http://YOUR_SERVER_IP:8000" > .env
   ```

3. Start the server:
   ```bash
   docker compose up -d
   ```

4. **Prepare your thermostat.** The thermostat only sends its complete state during a fresh boot. If your thermostat was previously connected to another server (or Nest's cloud), it will only send small updates and the server won't have a full picture of the device. Either:
   - **Factory reset** the thermostat before connecting it to the server, or
   - **Reboot** the thermostat after the server is running (press and hold the display until the screen goes black, wait a few seconds, then press it again until the Nest logo appears)

The server will be available at:
- **Device API**: Port 8000
- **Control API**: Port 8082

### Using Python Directly

Requires Python 3.11 or higher.

1. Create a virtual environment:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

2. Install the package (uses `pyproject.toml` for dependencies):
   ```bash
   pip install .
   ```

3. Configure environment:
   ```bash
   cp .env.example .env
   # Edit .env with your settings
   ```

4. Run the server:
   ```bash
   nolongerevil-server
   # Or: python -m nolongerevil.main
   ```

5. **Prepare your thermostat** (same as Docker above). Factory reset it before connecting, or reboot it after the server is running, so it sends its full state.

## Configuration

For **Docker Compose**, edit the `environment:` block in `docker-compose.yml`. For **local Python**, copy `.env.example` to `.env` and edit it. Available settings:

| Variable | Default | Description |
|----------|---------|-------------|
| `API_ORIGIN` | `http://localhost:8000` | Base URL for thermostat connections. Set to your LAN IP, e.g. `http://192.168.1.100:8000` |
| `SERVER_PORT` | `8000` | Port for thermostat connections |
| `CONTROL_PORT` | `8082` | Port for control API |
| `CERT_DIR` | - | Directory containing TLS certificates |
| `ENTRY_KEY_TTL_SECONDS` | `3600` | Pairing code expiration (seconds) |
| `REQUIRE_DEVICE_PAIRING` | `false` | Require entry key pairing before device transport access |
| `WEATHER_CACHE_TTL_MS` | `600000` | Weather cache duration (ms) |
| `MAX_SUBSCRIPTIONS_PER_DEVICE` | `100` | Max concurrent subscriptions |
| `SUSPEND_TIME_MAX` | `300` | Device sleep duration before fallback wake (seconds, max 350) |
| `DEFER_DEVICE_WINDOW` | `15` | Delay before device sends updates after local changes (seconds) |
| `SQLITE3_DB_PATH` | `./data/database.sqlite` | Database file path |
| `DEBUG_LOGGING` | `false` | Enable detailed request/response logging |
| `DEBUG_LOGS_DIR` | `./data/debug-logs` | Directory for debug log files |
| `STORE_DEVICE_LOGS` | `false` | Store uploaded device logs to disk |
| `DEVICE_LOGS_DIR` | `./data/device-logs` | Directory for device log files |


### MQTT Configuration (Optional)

To enable MQTT integration for Home Assistant:

| Variable | Default | Description |
|----------|---------|-------------|
| `MQTT_HOST` | - | MQTT broker hostname (required to enable MQTT) |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_TLS` | `false` | Connect to the broker over TLS (usually with `MQTT_PORT=8883`) |
| `MQTT_USER` | - | MQTT username (optional) |
| `MQTT_PASSWORD` | - | MQTT password (optional) |
| `MQTT_USER_FILE`, `MQTT_PASSWORD_FILE` | - | Read the MQTT username or password from a file instead, e.g. a Docker secret at `/run/secrets/mqtt_password` |
| `MQTT_TOPIC_PREFIX` | `nolongerevil` | Prefix for MQTT topics |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home Assistant discovery prefix |
| `MQTT_OUTDOOR_TEMPERATURE_TOPIC` | - | Topic of a local outdoor temperature sensor (optional, see below) |
| `MQTT_OUTDOOR_TEMPERATURE_UNIT` | `C` | Unit the sensor reports in, `C` or `F` |
| `MQTT_OUTDOOR_HUMIDITY_TOPIC` | - | Topic of a local outdoor relative humidity sensor, in percent (optional) |
| `OUTDOOR_SENSOR_MAX_AGE_SECONDS` | `1800` | How long a sensor reading is used before falling back to the weather service |

#### Local outdoor sensors

By default the outdoor temperature comes from the weather service. If you have your own outdoor sensor, set `MQTT_OUTDOOR_TEMPERATURE_TOPIC` to a topic where it publishes a bare number, e.g. `12.5`. While its latest reading is newer than `OUTDOOR_SENSOR_MAX_AGE_SECONDS`, it replaces the weather service's current temperature, both in the weather sent to the thermostat and in the Home Assistant outdoor temperature sensor. The forecast and other conditions still come from the weather service. If the sensor stops reporting, or publishes something that isn't a number (such as Home Assistant's `unavailable`), the weather service's temperature is used again. MQTT wildcards (`+`, `#`) work in the topic. Messages under the server's own `MQTT_TOPIC_PREFIX` are never taken as sensor readings, so use a topic outside it.

`MQTT_OUTDOOR_HUMIDITY_TOPIC` works the same way for the outdoor relative humidity (a number from 0 to 100), which replaces the weather service's current humidity in the weather sent to the thermostat. Either sensor can be used without the other.

To feed it from a Home Assistant sensor, publish its state from an automation. Publish on every change, and also on a timer shorter than `OUTDOOR_SENSOR_MAX_AGE_SECONDS`: a sensor whose reading stays steady doesn't change state, and without the timer the reading would expire and the weather service would take over again.

```yaml
automation:
  - alias: Outdoor temperature to NoLongerEvil
    triggers:
      - trigger: state
        entity_id: sensor.outdoor_temperature
      - trigger: time_pattern
        minutes: "/10"
    actions:
      - action: mqtt.publish
        data:
          topic: home/outdoor/temperature
          payload: "{{ states('sensor.outdoor_temperature') }}"
          retain: true
  - alias: Outdoor humidity to NoLongerEvil
    triggers:
      - trigger: state
        entity_id: sensor.outdoor_humidity
      - trigger: time_pattern
        minutes: "/10"
    actions:
      - action: mqtt.publish
        data:
          topic: home/outdoor/humidity
          payload: "{{ states('sensor.outdoor_humidity') }}"
          retain: true
```

Set `MQTT_OUTDOOR_TEMPERATURE_UNIT` to match the sensor's unit. With `retain: true` the server gets the last reading as soon as it connects. It can't tell how old a retained reading is, so it counts the max age from when the reading arrives. While a thermostat's Home Assistant outdoor temperature comes from the local sensor, the server also keeps a retained marker at `<prefix>/<serial>/ha/outdoor_temperature_source`. After a restart, even with the sensor removed from the configuration, it uses the marker to replace that reading once it can no longer be renewed: with the weather service's value, or with unknown when there is none.

### Control Panel Login (Optional)

Set `CONTROL_AUTH=true` to require a password for the control panel and control API. The device API is not affected.

On first start the server logs a one-time setup link and QR code (`docker compose logs`). Open it, or scan it with your phone, to choose the password. Afterwards, sign in from any browser; "Remember this device" keeps it signed in for a year. The Account page lists signed-in devices, shows a QR code to sign in another device, and creates API keys for scripts (`Authorization: Bearer <key>`).

| Variable | Default | Description |
|----------|---------|-------------|
| `CONTROL_AUTH` | `false` | Require a login for the control panel and control API |
| `CONTROL_PASSWORD` | - | Set the password at startup instead of using the setup link; also resets a forgotten one |
| `CONTROL_PASSWORD_FILE` | - | Read `CONTROL_PASSWORD` from a file instead, e.g. a Docker secret |
| `CONTROL_TRUSTED_INGRESS_IP` | `172.30.32.2` | Home Assistant ingress proxy; inside the add-on its requests skip the login |

Without HTTPS the password is sent unencrypted when you sign in, so use it on a trusted network or behind an HTTPS reverse proxy.

## API Reference

### Device API (Server Port)

These endpoints emulate Nest cloud services:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/nest/entry` | GET | Service discovery |
| `/nest/ping` | GET | Health check |
| `/nest/passphrase` | GET | Generate pairing code |
| `/nest/transport` | POST | Subscribe to device updates |
| `/nest/transport/put` | POST | Push device state updates |
| `/nest/transport/device/{serial}` | GET | Get device objects |
| `/nest/weather/v1` | GET | Weather data proxy |

### Control API (Control Port)

These endpoints are for dashboards and automation:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/command` | POST | Send commands to thermostat |
| `/status` | GET | Get device status |
| `/api/devices` | GET | List all devices |
| `/api/stats` | GET | Server statistics |
| `/api/scan-network` | POST | Scan local /24 subnet for Nest devices |
| `/api/configure-nest` | POST | Point a discovered Nest device at this server |
| `/notify-device` | POST | Force notification to subscribers |
| `/health` | GET | Health check |

#### Command Examples

**Set Temperature:**
```bash
curl -X POST http://localhost:8082/command \
  -H "Content-Type: application/json" \
  -d '{"serial": "YOUR_SERIAL", "command": "set_temperature", "value": 21.5}'
```

**Set Mode:**
```bash
curl -X POST http://localhost:8082/command \
  -H "Content-Type: application/json" \
  -d '{"serial": "YOUR_SERIAL", "command": "set_mode", "value": "heat"}'
```

**Set Away Mode:**
```bash
curl -X POST http://localhost:8082/command \
  -H "Content-Type: application/json" \
  -d '{"serial": "YOUR_SERIAL", "command": "set_away", "value": true}'
```

**Set Fan:**
```bash
curl -X POST http://localhost:8082/command \
  -H "Content-Type: application/json" \
  -d '{"serial": "YOUR_SERIAL", "command": "set_fan", "value": "on"}'
```

## Home Assistant Integration

### Home Assistant Add-on (Recommended)

The easiest way to run NoLongerEvil with Home Assistant is the official add-on, which handles configuration, MQTT auto-discovery, and ingress automatically.

👉 **[NoLongerEvil Home Assistant Add-on](https://github.com/codykociemba/NoLongerEvil-HomeAssistant)**

### Via MQTT (Manual / Self-Hosted)

If you are running the server standalone (Docker or Python), point it at your MQTT broker and Home Assistant will auto-discover the devices:

1. Set `MQTT_HOST` (and optionally `MQTT_USER` / `MQTT_PASSWORD`) in your environment.
2. The server publishes Home Assistant discovery messages automatically on startup.
3. Devices appear in Home Assistant under the **Climate** integration.

If you prefer fully manual MQTT configuration, add to your `configuration.yaml`:

```yaml
climate:
  - platform: mqtt
    name: "Nest Thermostat"
    current_temperature_topic: "nolongerevil/YOUR_SERIAL/device/current_temperature"
    temperature_command_topic: "nolongerevil/YOUR_SERIAL/device/target_temperature/set"
    temperature_state_topic: "nolongerevil/YOUR_SERIAL/device/target_temperature"
    mode_command_topic: "nolongerevil/YOUR_SERIAL/device/mode/set"
    mode_state_topic: "nolongerevil/YOUR_SERIAL/device/mode"
    modes:
      - "off"
      - "heat"
      - "cool"
      - "heat_cool"
```

## Deployment

### Docker

Pull and run the pre-built image:

```bash
docker run -d \
  -p 8000:8000 \
  -p 8082:8082 \
  -e API_ORIGIN=http://192.168.1.100:8000 \
  -v nolongerevil-data:/app/data \
  ghcr.io/codykociemba/nolongerevil-selfhosted:latest
```

To build locally instead:

```bash
docker build -t nolongerevil-server .
docker run -d \
  -p 8000:8000 \
  -p 8082:8082 \
  -e API_ORIGIN=http://192.168.1.100:8000 \
  -v nolongerevil-data:/app/data \
  nolongerevil-server
```

### TLS/HTTPS

For production deployments with HTTPS:

1. Place your certificates in a directory:
   ```
   certs/
   ├── fullchain.pem
   └── privkey.pem
   ```

2. Configure the server:
   ```bash
   CERT_DIR=/path/to/certs
   SERVER_PORT=443
   ```

3. Mount the certificates in Docker:
   ```yaml
   volumes:
     - ./certs:/app/certs:ro
   environment:
     - CERT_DIR=/app/certs
   ```

## Contributing

See the [CONTRIBUTING](CONTRIBUTING.md) guide for development setup instructions.

## License

MIT License - see [LICENSE](LICENSE) for details.
