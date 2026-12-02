# Contributing

Thanks for helping out.

## Pull requests

Branch off current `main` and open a PR back into it. Use the
[PR template](.github/PULL_REQUEST_TEMPLATE.md) — say what changed and why.
CI needs to be green (`make test` and Helm lint).

## Code

Keep errors readable and chain the underlying exception when you wrap one.
Public modules and APIs get short docstrings. Prefer small, focused diffs
over clever new layers. Don’t widen config validation past the XOR rules
already in `load_config` unless that’s explicitly part of the change.

Be careful with breaking config changes — people run this with real
`config.yaml` / Helm values. Prefer additive keys and sensible defaults; if
you must rename or remove something, call it out in the PR and update
`config.yaml.example` (and the chart values docs) in the same change so
that proper versioning can be applied.

## Tests

Cover new behaviour. We aim for full coverage (`make test-unit` shows the gaps).
Don’t talk to real Modbus gear, inverters, or MQTT brokers in unit tests —
inject fakes.

## Docs

If behaviour changes, update the matching docs in the same PR when you can
([README.md](README.md), [docs/CONFIGURATION.md](docs/CONFIGURATION.md),
[`config.yaml.example`](config.yaml.example),
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), deploy guides under
`docs/deployment/`). Don’t leave docs describing things we removed.

## Commit messages

Short subject (about 50 characters). Optional body after a blank line,
wrapped around 72 characters — focus on *why*, not a play-by-play of the
diff. Call out surprising side effects. Put issue links at the end
(`Resolves: #123`).
