# syntax=docker/dockerfile:1

FROM python:3.14-slim AS builder
# The environment is built where it will run, on the image's own Python.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1
WORKDIR /build
COPY requirements-uv.txt ./
RUN python -m pip install --no-cache-dir -r requirements-uv.txt
# Dependencies first, so a code change reuses this layer. --locked fails on a stale uv.lock.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project
COPY app ./app
RUN uv sync --locked --no-editable

FROM python:3.14-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
RUN addgroup --system --gid 10001 appgroup && adduser --system --uid 10001 --ingroup appgroup appuser

COPY --from=builder /opt/venv /opt/venv

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

RUN mkdir -p /var/tmp/stock-metadata-transit && chown -R appuser:appgroup /app /var/tmp/stock-metadata-transit
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers"]
