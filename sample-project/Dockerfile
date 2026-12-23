# Build context MUST be the repo root so we can install django-q2 from source.
# See sample-project/docker-compose.yml for the wiring.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /lib

RUN pip install --upgrade pip && \
    pip install poetry==2.4.1 && \
    poetry config virtualenvs.create false --local

# --- Install django-q2 (and the dev deps the sample needs) from the workspace source ---
COPY pyproject.toml poetry.lock LICENSE README.md ./
COPY django_q ./django_q

RUN poetry install --no-root --only main && pip install --no-deps -e .

# croniter is an *extras* dep of django-q2 (only needed when Schedule.CRON is used).
# The sample E2E covers cron, so install it explicitly here.
# The library leaves the choice of the PostgreSQL driver to the project too.
RUN pip install "croniter>=2.0.1,<3" "psycopg[binary]>=3.2,<4"

# --- Add the sample project on top ---
WORKDIR /app
COPY sample-project ./

RUN chmod +x ./scripts/*.sh
