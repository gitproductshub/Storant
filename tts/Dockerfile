# Tallyko voice service (Piper TTS). Internal only: the API calls it on http://tts:5000; no port is published.
# Voice models come from the super admin console (Voice alerts) via the shared `alert_voices` volume, mounted read-only.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VOICE_DIR=/voices \
    PORT=5000

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY server.py .
RUN useradd --create-home --uid 10001 tallyko && mkdir -p /voices
USER tallyko
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:5000/health', timeout=3)" || exit 1
CMD ["python", "server.py"]
