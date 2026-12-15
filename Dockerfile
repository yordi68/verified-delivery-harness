FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    SIMHOURS_WORKDIR=/work

WORKDIR /app

# git is required for product repositories created by the harness.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN mkdir -p /work
VOLUME ["/work"]
EXPOSE 8000

# Serves the front door on $PORT (Settings reads PORT from the environment).
CMD ["python", "-m", "harness.main"]
