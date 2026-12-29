FROM python:3.12-slim

ARG PUID=1000
ARG PGID=1000
RUN (getent group "${PGID}" >/dev/null || groupadd -g "${PGID}" agy) \
    && useradd -m -u "${PUID}" -g "${PGID}" -s /bin/bash agy \
    && mkdir -p /app/store/media /app/session /app/logs \
    && chown -R "${PUID}:${PGID}" /app \
    && chmod 700 /app/session

WORKDIR /app

COPY telegram-user-bridge/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=agy:agy telegram-user-bridge/bridge.py /app/bridge.py

USER agy

CMD ["python3", "/app/bridge.py"]
