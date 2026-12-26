# Laplace's Demon — runtime image (Sprint 8).
# Build:  docker compose build
# Run:    docker compose up -d bot            (Telegram bot)
#         docker compose --profile viewer up -d viewer
# Tests:  docker compose run --rm bot python -m pytest -q

FROM python:3.12-slim AS build
WORKDIR /app
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY pyproject.toml README.md ./
COPY laplace ./laplace
COPY tests ./tests
COPY scripts ./scripts
COPY experiments/context_eval_tasks.py ./experiments/
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -e ".[dev]"

FROM python:3.12-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --create-home laplace && mkdir -p /data/uploads && chown -R laplace /data
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=laplace:laplace /app /app
# The harness writes var/evals under the working directory.
RUN mkdir -p /app/var && chown -R laplace:laplace /app
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    LAPLACE_DATABASE_URL=sqlite:////data/laplace.db \
    LAPLACE_UPLOAD_DIR=/data/uploads \
    LAPLACE_ROUTER9_BASE_URL=http://host.docker.internal:20128/v1
USER laplace
VOLUME ["/data"]
# No ENTRYPOINT so `docker compose run --rm bot python -m pytest` works verbatim.
CMD ["python", "-m", "laplace", "--bot"]
