FROM python:3.12-slim

ARG PUID=1000
ARG PGID=1000
RUN (getent group "${PGID}" >/dev/null || groupadd -g "${PGID}" paperstreet) \
    && useradd -m -u "${PUID}" -g "${PGID}" -s /bin/bash paperstreet \
    && mkdir -p /app/store/media /app/session /app/logs \
    && chown -R "${PUID}:${PGID}" /app \
    && chmod 700 /app/session

WORKDIR /app

COPY telegram-user-bridge/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=paperstreet:paperstreet telegram-user-bridge/bridge.py /app/bridge.py

USER paperstreet

CMD ["python3", "/app/bridge.py"]
