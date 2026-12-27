# One place to set the Python version, used by both stages so they can't drift apart.
ARG PYTHON_IMAGE=python:3.12.16-slim

# ---------- Stage 1: builder (installs libraries; thrown away afterwards) ----------
FROM ${PYTHON_IMAGE} AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

# UV_COMPILE_BYTECODE: precompile .pyc files so containers start faster.
# UV_LINK_MODE=copy:   the uv cache is a temporary mount, so copy instead of linking into it.
# UV_PYTHON_DOWNLOADS: use the image's /usr/local/bin/python, which also exists in the
#                      final stage, so the copied .venv still points at a real Python.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first: this slow layer is reused until uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Code last, ordered from least to most often changed.
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
COPY worker ./worker

# ---------- Stage 2: runtime (the image that ships) ----------
FROM ${PYTHON_IMAGE}

# Non-root user: code that escapes a test run doesn't get root.
RUN useradd --create-home --uid 10001 app

WORKDIR /app

# Only the finished .venv and code; uv and its cache stay behind in the builder.
# Owned by root, so the app user can read the code but not change it.
COPY --from=builder /app /app

# The one folder the app writes to. A fresh Docker volume mounted here copies
# this ownership, so the app user can save uploads and patches.
RUN mkdir -p /app/storage && chown app:app /app/storage

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8000

# Exec form (["..."]) makes uvicorn the main process, so it receives SIGTERM directly.
# The worker and migrate containers override this command in docker-compose.yml.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
