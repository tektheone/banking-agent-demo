.PHONY: install lint format test test-live eval eval-live seed-sql up down reset logs up-observability down-observability smoke ui-install ui-check ui-dev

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

eval:  ## Run the offline Agent Evaluation Suite (scripted fake models, no API keys); writes evals/reports/
	uv run pytest evals

eval-live:  ## Evaluate the real Claude and OpenAI models (needs ANTHROPIC_API_KEY and OPENAI_API_KEY; never run in CI)
	@test -n "$$ANTHROPIC_API_KEY" -a -n "$$OPENAI_API_KEY" || { echo "eval-live needs ANTHROPIC_API_KEY and OPENAI_API_KEY set in the environment" >&2; exit 2; }
	uv run pytest evals/tests/test_scenarios.py --live

seed-sql:  ## Regenerate infra/db/init/02_seed.sql from infra/db/generate_seed.py
	uv run python infra/db/generate_seed.py

up:  ## Build and start the local stack, waiting until every service is healthy
	docker compose up -d --build --wait

up-observability:  ## `make up` plus Langfuse, Prometheus, cAdvisor, node-exporter and Grafana; the backend exports traces
	TELEMETRY_ENABLED=true docker compose --profile observability up -d --build --wait

down-observability:  ## Stop everything including the observability stack (keeps all volumes)
	docker compose --profile observability down

down:  ## Stop the stack, including the observability services if they are running (keeps all volumes)
	docker compose --profile observability down --remove-orphans

reset:  ## Stop the stack and delete the database volumes so the seed reloads on next `make up`
	docker compose --profile observability down -v --remove-orphans

logs:
	docker compose logs -f

smoke:  ## Start the stack with a fake Claude and run the edge smoke test (WAF, rate limit, login + chat)
	docker compose -f docker-compose.yml -f docker-compose.smoke.yml up -d --build --wait
	python3 infra/smoke/smoke_test.py

ui-install:  ## Install the frontend's npm packages
	npm --prefix frontend ci

ui-check:  ## Frontend lint, typecheck, tests and production build
	npm --prefix frontend run lint
	npm --prefix frontend run typecheck
	npm --prefix frontend run test
	npm --prefix frontend run build

ui-dev:  ## Vite dev server with hot reload on http://127.0.0.1:5173 (proxies /api to the gateway on :8080)
	npm --prefix frontend run dev
