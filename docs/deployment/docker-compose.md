# Deploy with Docker Compose

What to put in the publisher config is documented in
[CONFIGURATION.md](../CONFIGURATION.md). This page is only how Compose
supplies that file (and related mounts) to the container.

Starter file: [`compose.yaml`](../../compose.yaml).

## Quick start

```bash
cp config.yaml.example config.yaml
# edit — see CONFIGURATION.md

docker compose up -d
```

Stop with `docker compose down`. Default image:
`ghcr.io/rainbow-energy/rainbow-energy-publisher:latest`. Build from this
tree with `docker compose up -d --build`, or use `make build` / `make run`
without Compose.

## How config reaches the container

Compose mounts `./config.yaml` read-only at `/app/config.yaml` (the process
default). Put your full app config in that host file.

Prefer MQTT credentials as environment variables (or a Compose `env_file`)
— `MQTT_USERNAME` / `MQTT_PASSWORD` — instead of storing them in YAML.

To use a custom profile map, add another volume and set `profile_path` in
config to the path inside the container. Baked maps under `/profiles` need
no extra mount; use `profile: <name>` only.

## USB Modbus

Uncomment the `devices:` entry in `compose.yaml` so the host adapter is
visible in the container, and set `modbus.usb` in config. The host user /
cgroup rules must allow access to that device.
