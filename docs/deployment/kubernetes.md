# Deploy with Kubernetes (Helm)

What to put in the publisher config is documented in
[CONFIGURATION.md](../CONFIGURATION.md). This page is only how the chart
feeds that config into the pod.

Chart: [`chart/`](../../chart/). Published as
`oci://ghcr.io/rainbow-energy/rainbow-energy-publisher` (versions in
[DEVELOPMENT.md](../DEVELOPMENT.md)).

## Install

```bash
helm upgrade --install publisher \
  oci://ghcr.io/rainbow-energy/rainbow-energy-publisher \
  --version 2026.7.28-r142.ga1b2c3d \
  --namespace energy --create-namespace \
  -f my-values.yaml

# or from the local tree
helm upgrade --install publisher ./chart \
  --namespace energy --create-namespace \
  -f my-values.yaml
```

## How config reaches the container

Helm values under `config:` are rendered into a ConfigMap and mounted as
`/app/config.yaml`. Shape that tree like the app config (same keys as
[`config.yaml.example`](../../config.yaml.example)).

MQTT username/password are **not** meant to live in that file. Supply them
via chart `mqtt:`:

- `mqtt.existingSecret` — Secret with `MQTT_USERNAME` / `MQTT_PASSWORD`
- or `mqtt.username` / `mqtt.password` — chart creates the Secret

Those env vars override any credentials in the YAML config.

With `reloader.enabled` (default `true`), ConfigMap/Secret edits trigger a
rolling restart via [Stakater Reloader](https://github.com/stakater/Reloader).
Image tag changes still need a Helm upgrade (`image.tag` / chart
`appVersion`).

## USB Modbus

For `config.modbus.usb`, the chart mounts the host device (`hostPath`
`CharDevice`). Pin the pod with `nodeSelector` so it lands on the node that
has the adapter. `usb.privileged` defaults to `true`.

The container still runs as the image's non-root user. If the host serial device
is restricted to a group, set `usb.supplementalGroups` to that group's numeric ID.
For example, Debian serial devices usually belong to `dialout` (20):

```yaml
usb:
  supplementalGroups:
    - 20
```

## Lint

```bash
helm lint chart
helm template publisher chart -f my-values.yaml --debug
```
