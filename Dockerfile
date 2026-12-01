FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DASHFORGE_HOME=/app

WORKDIR /app

COPY pyproject.toml README.md ./
COPY dashforge ./dashforge
COPY config ./config

RUN pip install --no-cache-dir .

COPY scripts ./scripts

VOLUME ["/app/data", "/app/secrets", "/app/exports"]

CMD ["python", "-m", "dashforge", "run"]
