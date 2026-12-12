FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

# ffmpeg merges separate video and audio streams into one MP4.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
# Changes on every scheduled build so the newest yt-dlp is always installed
# (YouTube changes often and old yt-dlp versions stop working).
ARG YTDLP_REFRESH=0
RUN pip install --no-cache-dir --upgrade -r requirements.txt
COPY app ./app

VOLUME /data
STOPSIGNAL SIGTERM
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-graceful-shutdown", "5"]
