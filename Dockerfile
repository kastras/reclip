FROM denoland/deno:bin-2.8.1@sha256:324e7887040b297299ec097be8dc570f5eca2c808fe3ad9c52c61f9ab588938c AS deno

FROM python:3.12-slim@sha256:ddb0207ae1f0356c2b724d740769b0c5f5f51cc54a0525178f721825f78fe74c AS ffmpeg

RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential pkg-config nasm libmp3lame-dev libssl-dev xz-utils && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY tools/ffmpeg.json tools/build_ffmpeg.py ./
RUN python build_ffmpeg.py

FROM python:3.12-slim@sha256:ddb0207ae1f0356c2b724d740769b0c5f5f51cc54a0525178f721825f78fe74c

COPY --from=deno /deno /usr/local/bin/deno
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/
COPY --from=ffmpeg /opt/ffmpeg/share/reclip/ffmpeg.json /usr/local/share/reclip/ffmpeg.json

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_CONFIG_FILE=/dev/null \
    PIP_INDEX_URL=https://pypi.org/simple \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends libmp3lame0 libssl3t64 && \
    rm -f /usr/bin/infocmp && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt

COPY app.py runtime_health.py docker-entrypoint.sh ./
COPY templates/ templates/
COPY static/ static/
COPY tests/ tests/
COPY tools/ tools/

RUN useradd -m -u 1000 reclip && \
    mkdir -p /app/downloads && \
    chown -R reclip:reclip /app
USER reclip

ENV PATH=/home/reclip/.local/bin:$PATH

EXPOSE 8899

HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 CMD ["python", "/app/tools/runtime.py", "check"]

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["gunicorn", "-b", "0.0.0.0:8899", "-w", "1", "--threads", "4", "--timeout", "600", "--access-logfile", "-", "app:app"]
