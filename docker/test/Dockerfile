FROM ghcr.io/astral-sh/uv:0.11.28@sha256:0f36cb9361a3346885ca3677e3767016687b5a170c1a6b88465ec14aefec90aa AS uv
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 \
    PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1

# Dockerfile.dockerignore limits the context to code, tracked config and tests.
COPY . .
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=secret,id=proxy_ca,target=/etc/ssl/certs/ca-certificates.crt \
    uv sync --system-certs --locked --extra dev --group build --no-install-project && \
    uv sync --offline --locked --extra dev --group build --no-build-isolation --no-editable
