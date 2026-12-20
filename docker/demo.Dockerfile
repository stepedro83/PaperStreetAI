FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    poppler-utils \
    tesseract-ocr \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash app && mkdir -p /app /wiki && chown -R app:app /app /wiki
WORKDIR /app

COPY --chown=app:app dashboard/ /app/dashboard/
COPY --chown=app:app scripts/ /app/scripts/
COPY --chown=app:app telegram-bridge/ /app/telegram-bridge/
COPY --chown=app:app config/ /app/config/

USER app
EXPOSE 8088
CMD ["python3", "/app/dashboard/server.py"]
