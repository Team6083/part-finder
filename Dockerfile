# syntax=docker/dockerfile:1
FROM python:3.15-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.15-slim

ARG APP_VERSION=dev
ARG APP_COMMIT=unknown
ENV APP_VERSION=${APP_VERSION} \
    APP_COMMIT=${APP_COMMIT} \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY *.py ./

# Numeric IDs, so Kubernetes can verify runAsNonRoot. Nothing under /app is written at runtime;
# a SQLite STORE_URL needs a writable volume.
USER 65532:65532
EXPOSE 8080 9090

# python is PID 1: it runs uvicorn in-process and handles SIGTERM itself (see serve.py).
CMD ["python", "main.py", "serve"]
