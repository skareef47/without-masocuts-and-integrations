# Backend image for a free always-on host (e.g. Hugging Face Spaces, port 7860).
# Build from the backend folder:  docker build -t agentarena-backend backend
# Run:  docker run -p 7860:7860 --env-file backend/.env agentarena-backend
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=7860

# Keep the working dir owned by a non-root user (some hosts require it).
RUN useradd --create-home --uid 1000 app
WORKDIR /app

COPY pyproject.toml ./
COPY app ./app

RUN pip install --no-cache-dir . \
    && pip install --no-cache-dir "uvicorn[standard]>=0.30"

# Migrations + code that only exist at runtime start are copied after deps.
COPY alembic.ini ./
COPY migrations ./migrations
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh \
    && mkdir -p /app/storage_files \
    && chown -R app:app /app
USER app

EXPOSE 7860

# Applies pending migrations, then serves the API on the host's port.
ENTRYPOINT ["./docker-entrypoint.sh"]
