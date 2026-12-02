# Test runner: same Debian release as the pinned browser image (trixie), so the
# FFmpeg and PulseAudio versions under test match production.
FROM python:3.13-slim-trixie

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg pulseaudio pulseaudio-utils \
 && rm -rf /var/lib/apt/lists/*

COPY deploy/gateway/requirements.txt /tmp/gateway/requirements.txt
COPY deploy/test/requirements.txt /tmp/test/requirements.txt
RUN pip install --no-cache-dir -r /tmp/test/requirements.txt

RUN useradd -m -u 1000 tester
USER tester
WORKDIR /src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/src
CMD ["python", "-m", "pytest", "-q", "tests"]
