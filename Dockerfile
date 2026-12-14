# Anki MCP server: one process, collection and login state in /data.
FROM python:3.13.5-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
RUN useradd --uid 10001 --create-home app && mkdir -p /data && chown app:app /data
ENV PATH=/app/.venv/bin:$PATH DATA_DIR=/data HOST=127.0.0.1 PORT=8840
USER app
EXPOSE 8840
CMD ["anki-mcp"]
