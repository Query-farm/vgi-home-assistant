# Common tasks. `make help` lists them. Requires uv (https://docs.astral.sh/uv/).
# managed-by: vgi-starters (language section below is python-specific)

HAYBARN_VERSION ?= 2.0.1rc3
# vgi-lint is deliberately not pinned: the gate tracks the current quality bar.
VGI_LINT        := uvx --prerelease=allow --from 'vgi-lint-check>=2,<3' vgi-lint lint
LINT_ARGS       ?=
WORKER          := $(CURDIR)/.venv/bin/vgi-home-assistant-worker
TOOLS           := $(CURDIR)/.tools
HAYBARN_UNITTEST := $(TOOLS)/bin/haybarn-unittest
TRANSPORT       ?= stdio

.DEFAULT_GOAL := help
.PHONY: help build test test-unit test-sql test-sql-all test-live mock-ha demo-dev demo-deploy lint lint-explain lint-ai fmt check run run-http debug tools template-diff clean

help: ## List the targets
	@awk 'BEGIN{FS=":.*## "} /^[a-zA-Z_-]+:.*## /{printf "  %-14s %s\n",$$1,$$2}' $(MAKEFILE_LIST)


build: ## Install the worker and dev tools into .venv
	uv sync --locked

tools: ## Install the pinned SQL test runner into .tools
	@test -x $(HAYBARN_UNITTEST) || { uv venv -q $(TOOLS) && uv pip install -q -p $(TOOLS) haybarn-unittest==$(HAYBARN_VERSION); }

fmt: ## Format the code
	uv run ruff format src tests test examples examples
	uv run ruff check --fix src tests test examples examples

lint: build ## Static checks: ruff, mypy, pydoclint
	uv run ruff format --check src tests test examples examples
	uv run ruff check src tests test examples examples
	uv run mypy
	uvx --python 3.14 pydoclint --config=pyproject.toml src

test-unit: build ## Unit tests (pytest)
	uv run pytest -q

test-sql: build tools ## SQL tests through DuckDB: make test-sql TRANSPORT=stdio|launch|http
	EXPECTED_SKIP_REASONS="require-env HOME_ASSISTANT_LIVE_URL" WORKER=$(WORKER) RECIPES_WORKER="$(CURDIR)/.venv/bin/python $(CURDIR)/examples/run.py" HAYBARN_UNITTEST=$(HAYBARN_UNITTEST) TRANSPORT=$(TRANSPORT) PYTHON="$(CURDIR)/.venv/bin/python" ci/run-integration.sh

test-sql-all: ## SQL tests over every transport
	$(MAKE) test-sql TRANSPORT=stdio
	$(MAKE) test-sql TRANSPORT=launch
	$(MAKE) test-sql TRANSPORT=http

test: test-unit test-sql ## Unit + SQL tests

lint-explain: build ## Metadata quality report (vgi-lint, settings in vgi-lint.toml). LINT_ARGS="--format agent" for agents
	ci/with-mock-ha.sh $(VGI_LINT) "$(WORKER)" $(LINT_ARGS)

lint-ai: ## Opt-in L3 check: an agent runs vgi-agent-tests.yaml and docs are reviewed (needs the claude CLI)
	@$(MAKE) --no-print-directory lint-explain LINT_ARGS="--ai $(LINT_ARGS)"

check: lint test-unit test-sql-all lint-explain ## Everything CI runs. Done = this passes.

run: build ## Serve over stdio (what DuckDB launches)
	$(WORKER)

run-http: build ## Serve over HTTP on port 8000
	$(WORKER) --http --host 127.0.0.1 --port 8000

debug: build tools ## Run one query against the worker (and the mock Home Assistant) with debug logging on stderr
	@printf "LOAD vgi;\nATTACH 'home_assistant' (TYPE vgi, LOCATION '$(WORKER) --debug');\nSELECT domain, count(*) FROM home_assistant.main.states GROUP BY ALL;\n" \
	  | ci/with-mock-ha.sh uvx --from haybarn-cli==$(HAYBARN_VERSION) haybarn -no-agent

test-live: build tools ## SQL smoke test against a real Home Assistant: make test-live HA_URL=... HA_TOKEN=...
	@test -n "$(HA_URL)" && test -n "$(HA_TOKEN)" || { echo "usage: make test-live HA_URL=http://homeassistant.local:8123 HA_TOKEN=..."; exit 2; }
	HOME_ASSISTANT_LIVE_URL="$(HA_URL)" HOME_ASSISTANT_LIVE_TOKEN="$(HA_TOKEN)" EXPECTED_SKIP_REASONS= \
	  WORKER=$(WORKER) HAYBARN_UNITTEST=$(HAYBARN_UNITTEST) TRANSPORT=stdio PYTHON="$(CURDIR)/.venv/bin/python" \
	  ci/run-integration.sh

mock-ha: build ## Run the mock Home Assistant (prints PORT:<n>; token test-token)
	$(CURDIR)/.venv/bin/python test/mock_ha/server.py

WRANGLER ?= npx --yes wrangler@4.170.0

demo-dev: ## Run the read-only demo (mock Home Assistant on the Cloudflare Workers runtime) on :8787; token demo
	cd test/mock_ha && $(WRANGLER) dev

demo-deploy: ## Deploy the read-only demo to https://home-assistant-demo.vgi.query.farm (needs wrangler login)
	cd test/mock_ha && $(WRANGLER) deploy

template-diff: ## Show upstream template changes since this project was created
	uv run --no-project python scripts/vgi_template.py template-diff --stat

clean: ## Remove build outputs and tool caches
	rm -rf .venv .tools dist build .mypy_cache .ruff_cache .pytest_cache
