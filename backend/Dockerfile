# syntax=docker/dockerfile:1

# Runtime image for the FastAPI backend.
# Migrations are not run automatically; run `alembic upgrade head` as a release step.
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install Python dependencies before copying app code so dependency layers cache well.
# requirements.lock pins every package with its hash, so a tampered or swapped
# package fails the build.
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
