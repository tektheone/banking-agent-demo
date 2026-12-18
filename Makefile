.PHONY: install lint format test test-live seed-sql up down reset logs

install:  ## Install all Python packages and dev tools into .venv
	uv sync

lint:  ## Ruff lint + format check, and fail if the seed SQL is stale
	uv run ruff check .
	uv run ruff format --check .
	uv run python infra/db/generate_seed.py --check

format:  ## Apply ruff fixes and formatting
	uv run ruff check --fix .
	uv run ruff format .

test:  ## Run the test suite (embedded Postgres unless TEST_DATABASE_URL is set)
	uv run pytest

test-live:  ## Optional live smoke test against the real APIs (needs ANTHROPIC_API_KEY and OPENAI_API_KEY)
	uv run pytest backend/tests/test_live_smoke.py -rs

seed-sql:  ## Regenerate infra/db/init/02_seed.sql from infra/db/generate_seed.py
	uv run python infra/db/generate_seed.py

up:  ## Build and start the local stack, waiting until every service is healthy
	docker compose up -d --build --wait

down:  ## Stop the stack (keeps the database volume)
	docker compose down

reset:  ## Stop the stack and delete the database volume so the seed reloads on next `make up`
	docker compose down -v

logs:
	docker compose logs -f
