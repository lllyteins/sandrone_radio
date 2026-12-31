# Multi-stage build for Sandrone Radio CH0713 (tested on Linux x86_64; compatible with arm64 buildx)
# Stage 1: Build Vite + React + TypeScript frontend
FROM node:24.15.0-slim AS frontend-builder
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY index.html tsconfig.json vite.config.ts ./
COPY public ./public
COPY src ./src
RUN npm run build

# Stage 2: Python 3.12 + FFmpeg non-root runtime (shared image for web & worker)
FROM python:3.12-slim AS runtime

ARG UID=1000
ARG GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    RADIO_CHANNEL_ID=CH0713 \
    RADIO_TIMEZONE=Asia/Shanghai \
    RADIO_MUSIC_DIR=/music \
    RADIO_STATE_DIR=/state \
    RADIO_WORK_DIR=/work \
    RADIO_BROADCAST_DIR=/broadcast \
    RADIO_EXCHANGE_DIR=/exchange \
    RADIO_STATIC_DIST_DIR=/app/dist

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      tzdata \
      curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -f -g ${GID} radio \
    && (id -u ${UID} >/dev/null 2>&1 || useradd -m -u ${UID} -g ${GID} -s /bin/sh radio)

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server ./server
COPY --from=frontend-builder /app/dist ./dist

RUN mkdir -p /music /state /work /broadcast /exchange \
    && chown -R ${UID}:${GID} /app /state /work /broadcast /exchange

USER ${UID}:${GID}

EXPOSE 8713

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8713/healthz || exit 1

CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8713"]

# Stage 3: Isolated owner-side TTS runner (Colab CLI + Drive OAuth + rclone + private_batch.py)
# Never inherits the Web :8713 healthcheck; credentials stay strictly on NAS volume.
FROM runtime AS tts-runner
ARG APT_MIRROR=""
ARG PIP_INDEX_URL=""
USER root
RUN if [ -n "${APT_MIRROR}" ]; then \
      sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
      rclone \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} \
      "google-colab-cli==0.8.1" \
      "google-auth>=2.29.0" \
      "scipy>=1.13.0" \
      "soundfile>=0.12.1" \
      "keyrings.alt>=5.0.0"
COPY tools/tts ./tools/tts
ENV PYTHONPATH=/app \
    HOME=/tts-home \
    PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring
RUN mkdir -p /tts-home /private-tts \
    && chown -R ${UID}:${GID} /tts-home /app/tools/tts
USER ${UID}:${GID}
HEALTHCHECK NONE
CMD ["sleep", "infinity"]

# Stage 4: Isolated non-root Node sidecar for @music163/ncm-cli@0.1.7 metadata sync
FROM node:24.15.0-slim AS ncm-cli
ARG UID=1000
ARG GID=1000
RUN npm install -g @music163/ncm-cli@0.1.7 \
    && groupadd -f -g ${GID} ncm \
    && id -u ${UID} >/dev/null 2>&1 || useradd -m -u ${UID} -g ${GID} -s /bin/sh ncm \
    && mkdir -p /ncm-home /exchange \
    && chown -R ${UID}:${GID} /ncm-home /exchange
ENV HOME=/ncm-home
WORKDIR /exchange
USER ${UID}:${GID}
HEALTHCHECK NONE
CMD ["sleep", "infinity"]
