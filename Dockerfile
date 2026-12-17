# Both stages use the same Python image, so the virtualenv built in the first one runs
# unchanged in the second.
# Pinned by digest (OPS-007); the run stage still applies Debian's security fixes below.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# --- Build: install the app and its dependencies into /app/.venv with uv ---------------
FROM ${PYTHON_IMAGE} AS build

COPY --from=ghcr.io/astral-sh/uv:0.13@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Install dependencies first so code edits don't invalidate this layer. The cache
# mount keeps uv's download cache (over 1 GB with torch) out of the image.
# The client package is a dependency (/mcp serves its MCP tools), installed from the
# repo, so it comes in with the dependency layer.
COPY pyproject.toml uv.lock ./
COPY clients/python ./clients/python
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# The app itself, installed as a package (not editable), so the virtualenv holds the
# code and its migration and inspector files and needs no source tree.
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- Run: the virtualenv on a clean image, without uv or the sources ------------------
FROM ${PYTHON_IMAGE}

# Run as an unprivileged user. The embedding model downloads into its home on first
# use (docker-compose.yml keeps that directory in a volume).
# Debian security fixes newer than the base image (OpenSSL and zstd when this was
# written: trivy found 7 fixable HIGH rows without it). Builds pick up whatever Debian
# has published that day.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /home/app/.cache/huggingface && chown -R app /home/app/.cache

COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH
WORKDIR /app
USER app

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=2)"
# Apply pending migrations (unless MEMORY_LAYER_AUTO_MIGRATE=false: then run
# `python -m memory_layer.migrate` as its own step first), then serve. memory_layer logs
# each request itself (observability.py), naming routes without the user ids in paths.
# On a stop signal, requests in flight get 20 seconds to finish (OPS-006); compose
# waits 30 before killing (stop_grace_period).
CMD ["sh", "-c", "python -m memory_layer.migrate --if-enabled && exec uvicorn memory_layer.main:app --host 0.0.0.0 --port 8000 --no-access-log --timeout-graceful-shutdown 20"]
