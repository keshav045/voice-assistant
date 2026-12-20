FROM node:22-alpine AS dashboard
WORKDIR /build/web-build
COPY web-build/package*.json ./
RUN npm ci --ignore-scripts --no-fund --no-audit
COPY web-build/build.cjs ./
COPY web/ ../web/
RUN npm run build

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHON_DOTENV_DISABLED=1 \
    ENVIRONMENT=production \
    NEXUS_DISABLE_DESKTOP_SIDE_EFFECTS=1 \
    ENABLE_HOST_PYTHON=false \
    PORT=8000 HOST=0.0.0.0

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl libportaudio2 libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 appuser

COPY requirements-linux.lock ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-linux.lock \
    && python -m pip check

COPY agent/ ./agent/
COPY db/ ./db/
COPY --from=dashboard /build/web-build/dist/ ./web/
COPY rag/ ./rag/
COPY run_server.py run_livekit.py ./
USER appuser
RUN python -c "from agent.livekit_worker import server_options; from agent.persistence import get_checkpointer"
EXPOSE 8000
HEALTHCHECK --interval=20s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -fsS --max-time 8 "http://127.0.0.1:${PORT}/ready" || exit 1
CMD ["python", "run_server.py"]
