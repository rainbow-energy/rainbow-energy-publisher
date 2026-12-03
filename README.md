# Rainbow Energy Publisher

A long-running service that reads an inverter over Modbus and publishes
live measurements to MQTT — for Home Assistant and anything else that
subscribes — and can also export numeric readings as OpenTelemetry
metrics over OTLP.

Each poll cycle talks to the device, decodes named registers, and writes
state topics (optionally with Home Assistant discovery and write-back
controls). With more than one inverter on the same bus it can roll up
site totals as well.

## Docs

- [Configuration](docs/CONFIGURATION.md) — config file keys
- [Deploy: Kubernetes (Helm)](docs/deployment/kubernetes.md)
- [Deploy: Docker Compose](docs/deployment/docker-compose.md)
- [Development](docs/DEVELOPMENT.md) — local Make / Docker workflow
- [Contributing](CONTRIBUTING.md)

## How it fits with the other Rainbow repos

- **[`rainbow-energy-modbus-client`](https://github.com/rainbow-energy/rainbow-energy-modbus-client)**
  — Modbus transport and decoding. The publisher does not reimplement
  framing or register math; it depends on this library.
- **[`rainbow-energy-modbus-profiles`](https://github.com/rainbow-energy/rainbow-energy-modbus-profiles)**
  — YAML register maps per device model. The publisher image bakes those
  maps into `/profiles`. Set `profile: <name>` to load
  `/profiles/<name>.yaml`, or `profile_path` for a custom file.
