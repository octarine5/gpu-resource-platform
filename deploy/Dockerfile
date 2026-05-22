FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# system deps (bake in only what the service truly needs)
RUN apt-get update && apt-get install -y --no-install-recommends \
      curl \
    && rm -rf /var/lib/apt/lists/*

# install python deps first for layer caching
COPY pyproject.toml ./
RUN pip install --upgrade pip && pip install -e . \
    && pip install prometheus-client opentelemetry-api opentelemetry-sdk \
                   opentelemetry-exporter-otlp-proto-grpc

# copy the rest
COPY src ./src
COPY monitoring ./monitoring

# non-root
RUN useradd --create-home --uid 10001 svc && chown -R svc:svc /app
USER svc

# expose monitoring/ on sys.path so `from monitoring.observability import install_observability` works
ENV PYTHONPATH=/app

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=2s --start-period=10s --retries=3 \
  CMD curl -fsS http://localhost:8000/health || exit 1

# Module path: src/gpu_platform/app.py exposes `app` (FastAPI instance)
CMD ["uvicorn", "gpu_platform.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
