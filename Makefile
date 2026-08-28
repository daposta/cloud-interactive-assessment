.PHONY: install test test-fast run lint docker up down logs trace keys ussd ussd-test

install:
	uv pip install --system -e ".[dev]" 2>/dev/null || pip install -e ".[dev]"

test:
	python3 -m pytest

# Skips the real-server concurrency test, which boots uvicorn.
test-fast:
	python3 -m pytest -m "not slow"

# APP_ENV=development lets the documented defaults apply. Without it the
# service refuses to start unless DATABASE_URL, OPERATOR_BASE_URL and
# GATEWAY_BUDGET_SECONDS are supplied - see "Required variables" in the README.
run:
	APP_ENV=development uvicorn src.main:app --reload --port 8000

# Drive the USSD endpoint through every scenario, against a running service.
#   make ussd                       all scenarios
#   make ussd SCENARIO=double_tap   just one
# Reads the keys from .env, so `make keys >> .env` first.
ussd:
	@set -a; [ -f .env ] && . ./.env; set +a; \
	python3 ussd-gateway/driver.py \
		--scenario "$(or $(SCENARIO),all)" \
		--base "$(or $(BASE),http://localhost:8000)" \
		--api-key "$$API_KEY" --ops-key "$$OPS_API_KEY" \
		--ussd-secret "$$USSD_SHARED_SECRET" $(if $(VERBOSE),--verbose,)

# Just the USSD tests, in-process. No running service needed.
ussd-test:
	python3 -m pytest tests/test_ussd.py tests/test_ussd_security.py -v

# Two fresh keys, ready to paste into .env.
keys:
	@printf 'API_KEY=%s\nOPS_API_KEY=%s\n' \
		"$$(openssl rand -hex 32)" "$$(openssl rand -hex 32)"

lint:
	ruff check src tests && ruff format --check src tests

docker:
	docker build -t airtime-vending .

# `docker compose up` needs the scaffold's operator. This says so clearly
# instead of failing with "path ./operator not found".
up:
	@if [ ! -f .env ] && [ -z "$$API_KEY" ]; then \
		echo "API_KEY and OPS_API_KEY are required and have no defaults."; \
		echo ""; \
		echo "  make keys >> .env      # generates both, then edit as needed"; \
		echo ""; \
		exit 1; \
	fi
	@if [ -z "$$OPERATOR_CONTEXT" ] && [ ! -d ./operator ]; then \
		echo "The operator service from the scaffold is not at ./operator."; \
		echo ""; \
		echo "  Either:  put it there, then   docker compose up"; \
		echo "  Or:      OPERATOR_CONTEXT=/path/to/operator docker compose up"; \
		echo "  Or:      OPERATOR_IMAGE=<image> docker compose up"; \
		echo ""; \
		echo "  To run this service alone against an operator already running"; \
		echo "  on the host:"; \
		echo "    OPERATOR_BASE_URL=http://host.docker.internal:8080 \\"; \
		echo "      docker compose up --no-deps vending"; \
		exit 1; \
	fi
	docker compose up --build

down:
	docker compose down -v

logs:
	docker compose logs -f vending

# Everything that happened to one vend, in order.
#   make trace VEND=vnd_9f3a...
trace:
	@test -n "$(VEND)" || (echo "usage: make trace VEND=vnd_..."; exit 1)
	@docker compose logs --no-log-prefix vending 2>/dev/null \
		| grep -E "\"vend_id\": ?\"$(VEND)\"|vend_id=$(VEND)" || \
		echo "no log lines for $(VEND)"
