# syntax=docker/dockerfile:1

FROM python:3.11-slim AS base
WORKDIR /app/services/inh-ingestion-svc
ENV VIRTUAL_ENV=/opt/venv
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

FROM base AS builder
ENV UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv

# Build from the repository root to resolve the sibling path dependency.
COPY services/inh-contracts /app/services/inh-contracts
COPY services/inh-ingestion-svc/pyproject.toml services/inh-ingestion-svc/uv.lock ./

ARG WITH_ASR=""
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv "$VIRTUAL_ENV" \
    && uv export --frozen --no-dev --no-hashes --no-emit-project --extra ocr ${WITH_ASR:+--extra asr} -o /tmp/requirements.txt \
    && uv pip install -r /tmp/requirements.txt

# Keep source edits out of the dependency layer and preserve locked versions.
COPY services/inh-ingestion-svc/Readme.md ./
COPY services/inh-ingestion-svc/src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv pip install --no-deps .

FROM base AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# Load this source, not the copy in the venv, from any working directory.
ENV PYTHONPATH=/app/services/inh-ingestion-svc
ENV HF_HOME=/var/cache/huggingface
RUN useradd -m -u 1000 appuser \
    && install -d -o appuser -g appuser "$HF_HOME"

COPY --from=builder /opt/venv /opt/venv
# Set modes here so a restrictive umask in the checkout cannot lock out appuser.
COPY --chmod=u=rwX,go=rX services/inh-ingestion-svc/src ./src
COPY --chmod=u=rwX,go=rX services/inh-ingestion-svc/scripts/migrations ./scripts/migrations

USER appuser
CMD ["python", "-m", "src.main"]
