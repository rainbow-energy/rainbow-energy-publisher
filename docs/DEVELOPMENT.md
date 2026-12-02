# Development

All Make targets run through Docker. See [CONTRIBUTING.md](../CONTRIBUTING.md)
for process and PR expectations. Config keys:
[CONFIGURATION.md](CONFIGURATION.md).

## Run locally

```bash
cp config.yaml.example config.yaml   # gitignored; for local / Compose only
# edit config.yaml

make build   # production image
make run     # run with ./config.yaml mounted
make shell   # shell in the production image with config mounted
```

Stop `make run` with Ctrl-C. For Compose instead, see
[deployment/docker-compose.md](deployment/docker-compose.md).

## Checks

```bash
make sync       # development image (locked deps)
make lint       # Ruff
make test-unit  # pytest (+ coverage; fail under 100%)
make test       # lint + unit tests
make help       # all targets
```

## CI and releases

GitHub Actions (`.github/workflows/ci.yml`):

1. **test** — `make test` and `helm lint chart`
2. **build** — production image (push to GHCR on `main` only)
3. **publish-helm-chart** — package/push chart to GHCR (`main` only)

Pull requests run **test** and **build** (no push); chart publish is skipped.

On `main`, image tags are `latest`, short SHA, and CalVer SemVer
(e.g. `2026.7.28-r142.ga1b2c3d`). Chart `version` matches that CalVer string;
`appVersion` is the short SHA (default deploy tag when `image.tag` is empty).

Published install paths:
[deployment/kubernetes.md](deployment/kubernetes.md),
[deployment/docker-compose.md](deployment/docker-compose.md).
