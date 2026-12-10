# ==============================================================================
# Production Dockerfile for DaRI AI Picture Mirror Backend
# Optimized for Amazon ECS Fargate and Amazon ECR
# Multi-stage Alpine 3.25 + Python 3.12 (0 Debian OS CVEs, minimal runtime)
# ==============================================================================

FROM python:3.12-alpine AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

RUN apk add --no-cache build-base libffi-dev postgresql-dev

COPY requirements.txt .
RUN python3 -m pip install --no-cache-dir --upgrade pip && \
    python3 -m venv --without-pip /opt/venv && \
    python3 -m pip --python /opt/venv/bin/python install --no-cache-dir -r requirements.txt


FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/opt/venv/bin:$PATH" \
    PORT=8000

WORKDIR /app

# Apply Alpine security patches, install libpq runtime only, and remove build-only pip/setuptools
RUN apk upgrade --no-cache && \
    apk add --no-cache libpq && \
    python3 -m pip uninstall -y setuptools pip >/dev/null 2>&1 || true

# Create non-root system group and user for least-privilege execution
RUN addgroup -S -g 1001 appuser && \
    adduser -S -u 1001 -G appuser -H -s /sbin/nologin appuser

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser . .

# Ensure entrypoint is executable with Unix line endings
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)" || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
