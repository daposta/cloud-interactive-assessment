FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so code changes do not invalidate the layer.
COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    "fastapi>=0.110" "uvicorn[standard]>=0.27" "sqlalchemy[asyncio]>=2.0" \
    "aiosqlite>=0.19" "httpx>=0.26" "pydantic>=2.5" \
    "python-multipart>=0.0.9"

COPY src ./src

# Run as a non-root user. /app/data is where the ledger lives when a volume is
# mounted there (see docker-compose.yaml); it must exist and be writable by the
# unprivileged user before the volume is bound.
RUN useradd --create-home --uid 10001 vending \
    && mkdir -p /app/data \
    && chown -R vending:vending /app
USER vending

EXPOSE 8000

# One worker by default. The reconciliation sweeper runs in-process, and running
# several would have them competing for the same unresolved vends. To scale out,
# run the API with RECONCILER_ENABLED=false behind a load balancer and one
# separate instance with it enabled.
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
