.PHONY: help sync lint test-unit test build run shell

IMAGE ?= rainbow-energy-publisher
DEV_IMAGE ?= rainbow-energy-publisher-dev
CONFIG ?= config.yaml

help:
	@printf '%s\n' \
		"make sync      Build the development Docker image (locked deps)" \
		"make lint      Run Ruff in the development image" \
		"make test-unit Run pytest in the development image" \
		"make test      Run lint and unit tests" \
		"make build     Build the production Docker image" \
		"make run       Run the service with $(CONFIG)" \
		"make shell     Open a shell in the production image with $(CONFIG)"

sync: build-dev

build-dev:
	docker build --target development -t $(DEV_IMAGE) .

lint: build-dev
	docker run --rm $(DEV_IMAGE) uv run --locked ruff check .

test-unit: build-dev
	docker run --rm $(DEV_IMAGE)

test: lint test-unit

build:
	docker build --target production -t $(IMAGE) .

shell: build
	@test -f "$(CONFIG)" || (echo "Missing $(CONFIG); copy config.yaml.example and edit it" >&2; exit 2)
	docker run --rm -it \
		-v "$(PWD)/$(CONFIG):/app/config.yaml:ro" \
		$(IMAGE) /bin/sh

run: build
	@test -f "$(CONFIG)" || (echo "Missing $(CONFIG); copy config.yaml.example and edit it" >&2; exit 2)
	docker run --rm \
		-v "$(PWD)/$(CONFIG):/app/config.yaml:ro" \
		$(IMAGE)
