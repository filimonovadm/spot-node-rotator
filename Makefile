IMAGE ?= spot-node-rotator:dev
TRIVY := aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36

.PHONY: setup lint helm-lint test image scan e2e demo

setup:
	uv sync --locked

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .
	uv run --locked mypy

helm-lint:
	helm lint --strict chart

test:
	uv run --locked pytest

image:
	docker build --tag $(IMAGE) .

scan:
	mkdir -p .tmp/scan
	docker save --output .tmp/scan/image.tar $(IMAGE)
	docker run --rm -v "$(CURDIR)/.tmp/scan:/scan" $(TRIVY) --cache-dir /scan/cache --quiet image \
		--scanners vuln --ignore-unfixed --severity HIGH,CRITICAL --input /scan/image.tar --exit-code 1

# Creates a temporary k3d cluster with its own kubeconfig and deletes it at the end.
e2e: image
	IMAGE=$(IMAGE) uv run --locked pytest -s tests/e2e

# The same cluster and the same traffic as in e2e, shown as a picture.
demo: image
	IMAGE=$(IMAGE) uv run --locked python examples/demo.py
