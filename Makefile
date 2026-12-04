# Convenience targets (Linux/macOS/CI). On Windows without `make`, run the commands shown in
# README.md directly — every target is a thin wrapper.

COMPOSE := docker compose -f deploy/compose/docker-compose.yml --env-file .env
UV      := uv run --directory backend

.PHONY: help env env-upgrade infra up down clean logs ps migrate api worker \
        lint fmt typecheck imports test test-unit test-integration check precommit

help:  ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-18s %s\n", $$1, $$2}'

env:  ## Create .env with random local secrets and a JWT signing key
	uv run --project backend python scripts/generate_env.py

env-upgrade:  ## Add variables introduced since .env was created (keeps existing secrets)
	uv run --project backend python scripts/generate_env.py --add-missing

infra:  ## Start infra profile (postgres, redis, rabbitmq, seaweedfs)
	$(COMPOSE) --profile infra up -d --wait

up:  ## Build and start the full app profile (infra + migrate + api + worker + beat)
	$(COMPOSE) --profile app up -d --build --wait

down:  ## Stop all services (keeps volumes)
	$(COMPOSE) --profile app down

clean:  ## Stop all services and DELETE volumes (local data loss)
	$(COMPOSE) --profile app down -v

logs:  ## Tail logs
	$(COMPOSE) --profile app logs -f --tail=100

ps:  ## Service status
	$(COMPOSE) --profile app ps -a

migrate:  ## Run migrations from the host against the infra profile
	$(UV) nexus migrate

api:  ## Run the API on the host (hot reload not enabled)
	$(UV) nexus api

worker:  ## Run a worker on the host (solo pool; prefork is unsupported on Windows)
	$(UV) nexus worker --pool=solo

lint:  ## Ruff lint + format check
	$(UV) ruff check . && $(UV) ruff format --check .

fmt:  ## Auto-format and fix lint
	$(UV) ruff format . && $(UV) ruff check --fix .

typecheck:  ## mypy (strict)
	$(UV) mypy

imports:  ## Module boundary contracts
	$(UV) lint-imports

test-unit:  ## Unit tests (no Docker)
	$(UV) pytest tests/unit

test-integration:  ## Integration tests (Docker required; Testcontainers)
	$(UV) pytest tests/integration -m integration

test: test-unit test-integration  ## All tests

check: lint typecheck imports test  ## Everything CI runs (except image build/scan)

precommit:  ## Run all pre-commit hooks
	uv run --project backend pre-commit run --all-files
