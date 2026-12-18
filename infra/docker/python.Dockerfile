# One image for every Python service (FastAPI backend and the three MCP servers);
# docker-compose.yml picks the command.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY backend backend
COPY mcp_servers mcp_servers
# A uv workspace member (the evaluation suite, a dev-only dependency) must exist for `uv sync` to read the workspace.
COPY evals/pyproject.toml evals/pyproject.toml
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 app
USER app
