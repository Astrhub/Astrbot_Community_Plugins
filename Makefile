PYTHON ?= $(or $(UV_PROJECT_ENVIRONMENT),$(VIRTUAL_ENV),$(CURDIR)/apps/api/.venv)/bin/python
API_PYTHON := $(abspath $(PYTHON))
API_REPORTS ?= $(CURDIR)/.pytest_cache/market
API_DIST ?= loadfile
SANDBOX_PREFIX ?=

.PHONY: test-api test-api-unit test-api-integration test-web check-web build-web typecheck-api check-api setup-hooks

test-api: lanes := unit integration
test-api-unit: lanes := unit
test-api-integration: lanes := integration

test-api test-api-unit test-api-integration:
	@set -eu; \
	test -x "$(API_PYTHON)" || { echo "请先指定已安装项目依赖的 PYTHON" >&2; exit 1; }; \
	mkdir -p "$(abspath $(API_REPORTS))"; \
	reports=$$(mktemp -d "$(abspath $(API_REPORTS))/run.XXXXXXXX"); \
	echo "pytest reports: $$reports"; \
	cd apps/api; \
	for lane in $(lanes); do \
		services=; \
		if [ "$$lane" = integration ]; then services=--services; fi; \
		$(SANDBOX_PREFIX) "$(API_PYTHON)" -I ../../scripts/market_sandbox.py $$services -- \
			"$(API_PYTHON)" -m pytest -c pyproject.toml tests -m "$$lane" \
			-n 2 --dist "$(API_DIST)" --max-worker-restart 0 --durations 10 --tb=short -r fEs \
			--market-report "$$reports/$$lane.json" --junitxml="$$reports/$$lane.xml"; \
	done; \
	if [ "$@" = test-api ]; then \
		"$(API_PYTHON)" ../../scripts/check_test_selection.py \
			--unit "$$reports/unit.json" --integration "$$reports/integration.json"; \
	fi

typecheck-api:
	@set -eu; \
	test -x "$(API_PYTHON)" || { echo "请先指定已安装项目依赖的 PYTHON" >&2; exit 1; }; \
	cd apps/api; \
	"$(API_PYTHON)" -m basedpyright --project pyrightconfig.json --pythonpath "$(API_PYTHON)" --baselinemode=lock

check-api:
	@set -eu; \
	test -x "$(API_PYTHON)" || { echo "请先指定已安装项目依赖的 PYTHON" >&2; exit 1; }; \
	cd apps/api; \
	"$(API_PYTHON)" -m ruff check .; \
	"$(API_PYTHON)" -m basedpyright --project pyrightconfig.json --pythonpath "$(API_PYTHON)" --baselinemode=lock

test-web:
	cd apps/market-web && ./node_modules/.bin/vp test --run

check-web:
	cd apps/market-web && ./node_modules/.bin/vp check

build-web:
	cd apps/market-web && ./node_modules/.bin/vp build

setup-hooks:
	@set -eu; \
	root=$$(git rev-parse --show-toplevel); \
	path=$$(git -C "$$root" config --get core.hooksPath || true); \
	test "$$path" = ".vite-hooks" || { echo "请先把 core.hooksPath 设为 .vite-hooks" >&2; exit 1; }; \
	for hook in pre-commit pre-push; do test -x "$$root/scripts/git-hooks/$$hook"; done; \
	echo "hooks ready: $$path"
