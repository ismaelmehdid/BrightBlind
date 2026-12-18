FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libsndfile1 libglib2.0-0 ca-certificates \
    && rm -rf /var/lib/apt/lists/* && useradd --uid 10001 --create-home app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=app:app server.py coordinator.py providers.py voice.py transit_speech.py memory.py obstacles.py ./
COPY --chown=app:app static/ static/
RUN mkdir /data && chown app:app /data
ARG BUILD_SHA=dev
ENV BUILD_SHA=$BUILD_SHA HOST=0.0.0.0 PORT=8765 BACKEND_DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 XDG_CACHE_HOME=/tmp/cache
USER app
EXPOSE 8765
# Liveness for plain `docker run` and orchestrators that read the image's health check (compose sets its own).
HEALTHCHECK --interval=20s --timeout=5s --start-period=45s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8765') + '/healthz', timeout=2)"]
CMD ["python", "server.py"]
