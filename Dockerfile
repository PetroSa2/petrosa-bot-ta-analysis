FROM python:3.11-slim

# Build arguments for versioning
ARG VERSION=1.0.0
ARG COMMIT_SHA=unknown
ARG BUILD_DATE=unknown

# Set environment variables
ENV VERSION=${VERSION}
ENV COMMIT_SHA=${COMMIT_SHA}
ENV BUILD_DATE=${BUILD_DATE}

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    git \
    && rm -rf /var/lib/apt/lists/*

# uv installs the locked runtime dependencies (petrosa_k8s#1646)
COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /bin/uv
COPY pyproject.toml uv.lock ./
ENV UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH
# Install exactly what uv.lock pins; the OpenTelemetry instrumentations that
# opentelemetry-bootstrap used to add here are part of the lock.
RUN uv sync --locked --no-dev --no-install-project

# Copy application code
COPY ta_bot/ ./ta_bot/
COPY tests/ ./tests/
COPY scripts/ ./scripts/

# Force rebuild timestamp
RUN echo "Build timestamp: $(date)" > /app/build_timestamp.txt

# Create non-root user
RUN useradd --create-home --shell /bin/bash app && \
    chown -R app:app /app
USER app

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import requests; requests.get('http://localhost:8000/health')" || exit 1

# Expose port
EXPOSE 8000

# Run the application
CMD ["python", "-m", "ta_bot.main"]
