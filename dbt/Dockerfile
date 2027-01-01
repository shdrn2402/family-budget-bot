# dbt image. Build context is the repository root:
#   docker build -f dbt/Dockerfile -t family-budget-dbt:local .

# Stage 1: install dbt into a virtual environment
FROM python:3.12-slim AS builder

# Pinned, so that a new uv release doesn't change the build on its own
COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /bin/

WORKDIR /app

# Use the image's Python: the virtual environment is copied to the same base image
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./

# Only the dbt group from uv.lock, without the bot's dependencies
RUN uv sync --frozen --only-group dbt --no-install-project --no-cache

# Stage 2: the virtual environment and the dbt project only
FROM python:3.12-slim

# Create a non-privileged user for security
RUN groupadd -r dbt_group && useradd -r -g dbt_group --no-create-home --shell /bin/false dbt_user

WORKDIR /app/dbt

COPY --from=builder /app/.venv /app/.venv

# Copied by name, so that target/, logs/ and .env never get into the image
COPY dbt/dbt_project.yml dbt/profiles.yml ./
COPY dbt/macros/ ./macros/
COPY dbt/models/ ./models/
COPY dbt/tests/ ./tests/

# The only directories dbt writes to
RUN mkdir target logs && chown dbt_user:dbt_group target logs

# The connection comes from DB_* variables at run time (see profiles.yml)
ENV PATH="/app/.venv/bin:$PATH" \
    DBT_PROFILES_DIR=/app/dbt \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER dbt_user

# Without arguments builds into the dev target; production passes `build --target prod`
ENTRYPOINT ["dbt"]
CMD ["build"]
