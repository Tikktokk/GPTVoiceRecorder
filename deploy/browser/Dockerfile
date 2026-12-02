# syntax=docker/dockerfile:1
# Derived browser image: pinned LinuxServer Chromium (Selkies viewer + PulseAudio) plus the
# recorder supervisor as an extra s6 service. Upstream services are not modified.
# Build from the repository root:  docker compose build browser
ARG CHROMIUM_IMAGE=lscr.io/linuxserver/chromium@sha256:03e51eb010a4c3ff93ae0440c5b5d22ff5ae0a3c2898e292cf4d0bcd1ef9088e
FROM ${CHROMIUM_IMAGE}

# FFmpeg/ffprobe from Debian trixie (the exact version is recorded in every manifest).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/* /var/tmp/* /tmp/* \
 && ffmpeg -hide_banner -version | head -1

# Optional spoken stop phrase (openWakeWord, ONNX). Off by default; the tone detector needs
# nothing extra. Models are verified against pinned SHA-256 sums. Pretrained openWakeWord
# models are CC BY-NC-SA 4.0 (non-commercial): see upstream.lock.
ARG WAKEWORD=0
# ONNX Runtime (wake-word build) ships Microsoft 1DS telemetry on Linux: keep it off.
ENV ORT_DISABLE_TELEMETRY=1
COPY deploy/browser/requirements-wakeword.txt deploy/browser/wakeword-models.sha256 /tmp/ww/
RUN if [ "$WAKEWORD" = "1" ]; then \
      python3 -m venv /opt/voicerec/venv \
   && /opt/voicerec/venv/bin/pip install --no-cache-dir --no-deps -r /tmp/ww/requirements-wakeword.txt \
   && /opt/voicerec/venv/bin/python -c "import openwakeword.utils as u; u.download_models(['hey_jarvis'])" \
   && cd /opt/voicerec/venv/lib/python3.13/site-packages/openwakeword/resources/models \
   && rm -f *.tflite \
   && sha256sum -c /tmp/ww/wakeword-models.sha256; \
    fi \
 && rm -rf /tmp/ww /root/.cache

COPY deploy/browser/root/ /
COPY app/ /opt/voicerec/app/

RUN chmod 0755 /etc/s6-overlay/s6-rc.d/init-voicerec/run \
               /etc/s6-overlay/s6-rc.d/svc-voicerec/run \
               /usr/local/bin/voicerec-notify \
 && find /opt/voicerec/app -type d -exec chmod 0755 {} + \
 && find /opt/voicerec/app -type f -exec chmod 0644 {} + \
 && /usr/bin/python3 -m compileall -q /opt/voicerec/app

LABEL org.opencontainers.image.title="voicerec-browser" \
      org.opencontainers.image.description="LinuxServer Chromium + voice recorder supervisor"

HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 \
  CMD /usr/local/bin/voicerec-notify status > /dev/null || exit 1
