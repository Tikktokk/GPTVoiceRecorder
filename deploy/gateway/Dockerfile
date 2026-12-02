# syntax=docker/dockerfile:1
# Authenticated gateway: login, status/start/stop API, archive, forward-auth for the viewer.
# Build from the repository root:  docker compose build gateway
ARG PYTHON_IMAGE=python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY deploy/gateway/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt \
 && groupadd -g 10001 voicerec \
 && useradd -u 10001 -g 10001 -M -d /nonexistent -s /usr/sbin/nologin voicerec \
 && install -d -m 0700 -o 10001 -g 10001 /srv/voice-recorder/gateway

# Only what the gateway needs: no recorder, supervisor or control code.
COPY app/__init__.py /opt/voicerec/app/__init__.py
COPY app/common/ /opt/voicerec/app/common/
COPY app/archive/ /opt/voicerec/app/archive/
RUN python -m compileall -q /opt/voicerec/app

WORKDIR /opt/voicerec
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"
CMD ["python", "-m", "app.archive"]
