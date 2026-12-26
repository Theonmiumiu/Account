FROM ghcr.io/astral-sh/uv:0.11.8 AS uv

FROM python:3.12-slim AS builder
COPY --from=uv /uv /uvx /usr/local/bin/
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LEDGER_DB_PATH=/data/ledger.db
RUN groupadd --gid 10001 ledger \
    && useradd --uid 10001 --gid ledger --no-create-home ledger \
    && mkdir -p /data \
    && chown ledger:ledger /data
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY ledger/ ./ledger/
USER ledger
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/state', timeout=2).read()"]
CMD ["uvicorn", "ledger.main:app", "--host", "0.0.0.0", "--port", "8000"]
