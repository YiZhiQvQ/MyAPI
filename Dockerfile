# syntax=docker/dockerfile:1
#
# MyAPI — single-process FastAPI gateway (Python 3.8, 150 MB soft budget /
# 192 MB container hard limit; override MYAPI_MEMORY_BUDGET_MB if needed).
# Multi-stage build:
#   * builder: compiles wheels/sdists (quickjs has a cp38 manylinux wheel on
#     amd64; on arm64 or when a wheel is unavailable it builds from source and
#     needs make/gcc, hence build-essential is installed only in this stage).
#   * runtime: python:3.8-slim + the prebuilt virtualenv, non-root user `app`.
#
# Build:  docker build -t myapi:1.4.0 .
# Run:    docker compose up -d --build      (see docker-compose.yml / README.md)

# ---------------------------------------------------------------------------
# Stage 1 — build the virtualenv
# ---------------------------------------------------------------------------
FROM python:3.8-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# quickjs 1.19.4 ships cp38 manylinux wheels for x86_64; these tools cover
# source builds on arm64/other platforms. They are NOT copied to the runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Keep pip on a Python 3.8-compatible release (pip 25+ dropped Python 3.8).
RUN python -m pip install --upgrade "pip<25" setuptools wheel

COPY requirements.txt /tmp/requirements.txt
# Prefer prebuilt wheels; fall back to compiling quickjs from sdist if needed.
RUN python -m pip install --prefer-binary -r /tmp/requirements.txt

# ---------------------------------------------------------------------------
# Stage 2 — minimal runtime
# ---------------------------------------------------------------------------
FROM python:3.8-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    MALLOC_ARENA_MAX=2 \
    MYAPI_ENV=production \
    MYAPI_DATA_DIR=/data \
    MYAPI_DB_PATH=/data/myapi.db \
    MYAPI_BACKUP_DIR=/data/backups \
    MYAPI_HOST=0.0.0.0 \
    MYAPI_PORT=3001 \
    TZ=Asia/Shanghai

# Non-root runtime user (UID/GID 1000). /data is the only writable location and
# should be bind-mounted (Linux: /opt/myapi/data -> /data).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo "$TZ" > /etc/timezone \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app /data/backups \
    && chown -R app:app /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Application + runtime maintenance scripts (import_legacy / reset_password / backup).
# .dockerignore keeps data/, demo/, backups/, .env, tests and demo-only scripts
# (seed_demo.py / run_demo.py) out of the image; the image starts in production
# mode and refuses a demo DB (see README.md).
COPY --chown=app:app myapi ./myapi
COPY --chown=app:app scripts ./scripts
COPY --chown=app:app docs/USER_GUIDE.md ./docs/USER_GUIDE.md
COPY --chown=app:app run.py ./run.py

USER app

# SQLite DB, WAL/SHM files and backups live here; mount a persistent volume.
VOLUME ["/data"]

EXPOSE 3001

# stdlib-only health check (no curl/wget needed in the slim image).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3001/health', timeout=3).read()"

STOPSIGNAL SIGTERM

# Single process, single worker: the memory budget assumes one uvicorn process.
# Container port is always 3001; to serve on host port 3000, remap the port in
# docker-compose.yml (e.g. "3000:3001") instead of changing this command.
CMD ["uvicorn", "myapi.app:app", "--host", "0.0.0.0", "--port", "3001"]
