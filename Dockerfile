ARG PYTHON_IMAGE=python:3.11.14-slim@sha256:c8271b1f627d0068857dce5b53e14a9558603b527e46f1f901722f935b786a39
FROM ${PYTHON_IMAGE} AS builder
WORKDIR /build
COPY requirements-dev.lock requirements.lock requirements-dev.in requirements.in pyproject.toml ./
RUN python -m pip install --no-cache-dir -r requirements-dev.lock
COPY src ./src
RUN python -m pip wheel --no-deps --no-build-isolation --wheel-dir /wheels .

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock ./requirements.lock
RUN python -m pip install --no-cache-dir -r requirements.lock
COPY --from=builder /wheels /wheels
RUN python -m pip install --no-index --no-deps /wheels/*.whl \
    && useradd --system --uid 10001 --create-home app
COPY tests/fixtures ./fixtures
USER app

FROM runtime AS telegram-reader
ENTRYPOINT ["python", "-m", "job_watcher", "telegram-reader"]
CMD ["run"]

FROM runtime AS web-reader
ENTRYPOINT ["python", "-m", "job_watcher", "web-reader"]
CMD ["run"]

FROM runtime AS matcher
ENTRYPOINT ["python", "-m", "job_watcher", "matcher"]
CMD ["run"]

FROM runtime AS telegram-bot
ENTRYPOINT ["python", "-m", "job_watcher", "telegram-bot"]
CMD ["run"]

FROM runtime AS application-writer
ENTRYPOINT ["python", "-m", "job_watcher", "application-writer"]
CMD ["run"]

FROM runtime AS migration
COPY scripts/bootstrap_database.py ./scripts/bootstrap_database.py
CMD ["python", "scripts/bootstrap_database.py"]

FROM runtime AS test
USER root
COPY requirements-dev.lock ./requirements-dev.lock
RUN python -m pip install --no-cache-dir -r requirements-dev.lock
COPY tests ./tests
COPY scripts ./scripts
COPY jobmagnique ./jobmagnique
USER app
CMD ["python", "-W", "error", "-m", "unittest", "discover", "-s", "tests/integration", "-v"]
