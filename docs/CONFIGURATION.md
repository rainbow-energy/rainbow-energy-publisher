# Configuration

YAML document passed to the publisher (`--config`). A worked example of the
full shape is [`config.yaml.example`](../config.yaml.example). How each
deploy method mounts or injects that file is under
[docs/deployment/](deployment/).

Exactly one of `profile` or `profile_path` is required. Exactly one of
`modbus.tcp` or `modbus.usb` is required. Exactly one of
`modbus.device_id` (single inverter) or `inverters` (multi-drop) is
required.

## Top level

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `interval` | yes | — | Live poll period in seconds |
| `background_interval` | no | `30` | Poll period for profile keys with `poll_group: background` |
| `log_level` | no | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, …) |
| `profile` | XOR | — | Profile stem name; loads `/profiles/<name>.yaml` in the image |
| `profile_path` | XOR | — | Absolute or relative path to a profile YAML file |
| `keys` | yes | — | List of register keys to poll, or `"*"` (quoted) for every readable key |
| `modbus` | yes | — | Shared Modbus transport (see below) |
| `mqtt` | yes | — | MQTT broker and publish options (see below) |
| `inverters` | XOR with `modbus.device_id` | — | Multi-drop units on the shared bus (see below) |
| `otel` | no | off | OTLP metrics export (see below) |

## `modbus`

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `device_id` | yes when `inverters` omitted | `1` | Modbus unit id for the single-inverter form (`1`–`247`). Must be omitted when `inverters` is set |
| `tcp` | XOR | — | TCP gateway |
| `usb` | XOR | — | RTU serial port |

### `modbus.tcp`

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `host` | yes | — | Gateway hostname or IP |
| `port` | no | `502` | TCP port |

### `modbus.usb`

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `port` | yes | — | Serial device path (e.g. `/dev/ttyUSB0`) |

## `inverters`

Non-empty list. Use instead of `modbus.device_id` when several units share
one TCP/USB transport. Each entry:

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `id` | yes | — | Stable id used in MQTT topics (`topic_prefix/<id>/…`) and as the HA device id |
| `device_id` | yes | — | Modbus unit id (`1`–`247`); unique across the list |

Order matters for profile `site_totals` / register `aggregate: first` — the
first inverter in this list is “first”. Put the CT-owning unit first when
using `first`.

When `inverters` is set, `mqtt.device_id` must not be set.

## `mqtt`

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `host` | yes | — | Broker hostname or IP |
| `port` | no | `1883` | Broker port |
| `topic_prefix` | yes | — | Topic root; device topics are `topic_prefix/<device_id\|id>/<key>` |
| `device_id` | yes for single inverter | — | Path segment and HA device id when not using `inverters` |
| `username` | no | — | Broker user; overridden by env `MQTT_USERNAME` if set |
| `password` | no | — | Broker password; overridden by env `MQTT_PASSWORD` if set |
| `retain` | no | `true` | Retain MQTT state (and discovery) messages |
| `ha_discovery` | no | `false` | Publish Home Assistant MQTT discovery at startup / reconnect |
| `discovery_prefix` | no | `homeassistant` | HA discovery topic prefix |
| `accept_writes` | no | `false` | Subscribe to `…/<key>/set`, write Modbus, publish `…/set/response` |

Prefer env vars for credentials over storing them in the YAML file.

### Topics and discovery behaviour

- State: `topic_prefix/<device_id\|id>/<key>` every live (and background) poll.
- Site rollups: `topic_prefix/total/<key>` when the loaded profile declares
  register `aggregate` and/or `site_totals` (modes `sum`, `mean`, `first`).
  See client
  [PROFILES.md](https://github.com/rainbow-energy/rainbow-energy-modbus-client/blob/main/PROFILES.md#site-rollups-aggregate-vs-site_totals).
- With `ha_discovery`, sensors appear under each device id; totals under
  device id `total`. Units drive HA classes (`Wh`/`kWh` energy;
  `W`/`V`/`A`/… measurement; `binary` → `binary_sensor`; `options` → enum;
  string/fault/protocol → diagnostic).
- With `accept_writes` (and discovery), writable keys become HA
  `switch` / `select` / `time` / `text` / `number` as appropriate. Writes are applied
  before each poll; verify failures surface on `…/set/response`.

## `otel`

Optional. When `enabled` is true, each poll also exports numeric
measurements as an OpenTelemetry gauge over OTLP. MQTT publishing is
unchanged. Bool, string, and enum values are skipped.

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `enabled` | no | `false` | Turn OTLP export on |
| `endpoint` | when enabled | — | Collector URL (`http://host:4318`) or gRPC `host:4317` |
| `protocol` | no | `http` | `http` or `grpc` |
| `service_name` | no | `rainbow-energy-publisher` | OTel `service.name` |

HTTP endpoints that omit `/v1/metrics` get that path appended. Attributes
on `rainbow.inverter.measurement`: `key`, `unit`, `inverter_id`
(`total` for site rollups), `manufacturer`, `model`. Point the collector
at Influx, Prometheus, or anything else that accepts OTLP.
