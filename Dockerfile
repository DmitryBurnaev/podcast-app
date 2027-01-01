# copy source code
FROM alpine:3.25 AS code-layer
WORKDIR /usr/src

COPY src ./src
COPY alembic.ini .
COPY etc/docker-entrypoint .

# copy source code
FROM python:3.14-alpine3.25@sha256:7007885d2bc011d23525c64a6215967566b740c187a0a4e40acbee8d988ad624 AS requirements-layer
WORKDIR /usr/src
ARG DEV_DEPS="false"
ARG UV_VERSION=0.11.7

COPY pyproject.toml .
COPY uv.lock .

RUN pip install uv==${UV_VERSION} && \
	  if [ "${DEV_DEPS}" = "true" ]; then \
      uv export --quiet --format requirements-txt --frozen --no-editable --no-emit-project --output-file requirements.txt; \
    else \
      uv export --quiet --format requirements-txt --frozen --no-dev --no-editable --no-emit-project --output-file requirements.txt; \
    fi

FROM python:3.14-alpine3.25@sha256:7007885d2bc011d23525c64a6215967566b740c187a0a4e40acbee8d988ad624 AS base
ARG PIP_DEFAULT_TIMEOUT=300
ARG PIP_VERSION=26.3
WORKDIR /app

COPY --from=requirements-layer /usr/src/requirements.txt .

RUN apk add --no-cache ffmpeg tzdata ca-certificates \
    'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
    'libcrypto3>=3.5.9-r1' 'libssl3>=3.5.9-r1' 'zlib>=1.4-r0' \
    'sqlite-libs>=3.54.1-r1' && \
    pip install --upgrade pip==${PIP_VERSION} && \
    pip install --timeout "${PIP_DEFAULT_TIMEOUT}" --no-cache-dir --require-hashes -r requirements.txt

RUN addgroup -S podcast-app -g 1008 && \
    adduser -S -G podcast-app -u 1008 -H podcast-app && \
    mkdir -p /app/.local/media_cache/episodes_cover && \
    chown -R podcast-app:podcast-app /app/.local

USER podcast-app

COPY --from=code-layer --chown=podcast-app:podcast-app /usr/src .

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ENV APP_PORT=8000
ENV MEDIA_CACHE_DIR=/app/.local/media_cache/episodes_cover

FROM base AS service

EXPOSE 8000

ENV RQ_HEARTBEAT_FILE=/tmp/podcast-app-rq-heartbeat

# An idle RQ worker can wait 405 seconds between heartbeats.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
  CMD case "$APP_SERVICE" in \
    web) exec wget -q -Y off -T 3 -O /dev/null "http://127.0.0.1:${APP_PORT:-8000}/api/system/live/" ;; \
    background) test -n "$(find "${RQ_HEARTBEAT_FILE:?}" -maxdepth 0 -type f -mmin -8 -print 2>/dev/null)" ;; \
    *) exit 1 ;; \
  esac

ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint"]

FROM base AS tests

COPY pyproject.toml .

ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint"]
