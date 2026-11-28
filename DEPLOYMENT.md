# Nexus AI Voice Assistant — Production Deployment Guide

This document details the production deployment, containerization, environment configuration, and operational best practices for the **Nexus AI Personal Voice Assistant**.

---

## 1. System Architecture & Requirements

The Nexus Voice Assistant is an asynchronous FastAPI + LiveKit + LangGraph service backed by managed cloud services:
- **Real-Time Communication**: LiveKit Cloud WebRTC audio & data channels.
- **Speech-to-Text & Text-to-Speech**: Deepgram Flux (`flux-general-en`) streaming STT + Deepgram Aura (`aura-2-andromeda-en`) streaming TTS.
- **LLM & Agent Orchestration**: NVIDIA Nemotron 3 Ultra (`nvidia/nemotron-3-ultra-550b-a55b:free` via OpenRouter or NVIDIA NIM) orchestrated with Python + LangGraph (`StateGraph`, tool calling, human-in-the-loop interrupts).
- **Data Persistence & Fast Memory/Tasks**: External Cloud PostgreSQL (`DATABASE_URL`, plus `PostgresSaver` LangGraph checkpoints) + External Cloud Redis (`REDIS_URL` for hot session history, pending HITL confirmations, and cached tasks/memory facts).
- **Web Interface**: Lightweight vanilla HTML5/ES6 client served statically by FastAPI.

### System Prerequisites
- **Python**: 3.11+
- **Docker**: 20.10+ (for containerized deployments)
- **External Managed Services**: LiveKit Cloud, Deepgram API, OpenRouter or NVIDIA NIM API, PostgreSQL (`DATABASE_URL`), Redis (`REDIS_URL`)

---

## 2. Environment Configuration

Copy `.env.example` to `.env` in the project root:

```bash
cp .env.example .env
```

### Essential Environment Variables

| Variable | Default / Example | Description |
|---|---|---|
| `DEEPGRAM_API_KEY` | *(optional if OpenAI key set)* | Deepgram API key for Flux STT & Aura TTS |
| `DEEPGRAM_STT_MODEL` | `flux-general-en` | Deepgram streaming STT model |
| `DEEPGRAM_TTS_MODEL` | `aura-2-andromeda-en` | Deepgram streaming Aura TTS voice |
| `OPENAI_API_KEY` / `OPENROUTER_API_KEY` / `NVIDIA_API_KEY` | *(required)* | OpenAI API (`sk-...`), OpenRouter (`sk-or-...`), or NVIDIA NIM (`nvapi-...`) key |
| `OPENAI_BASE_URL` | `https://openrouter.ai/api/v1` | `https://api.openai.com/v1` (OpenAI), `https://openrouter.ai/api/v1` (OpenRouter), or `https://integrate.api.nvidia.com/v1` (NIM) |
| `OPENAI_MODEL` | `nvidia/nemotron-3-ultra-550b-a55b:free` | `gpt-4o` (OpenAI) or Nemotron 3 Ultra (`nvidia/nemotron-3-ultra-550b-a55b:free` / `nvidia/nemotron-3-ultra-550b-a55b`) |
| `USE_LANGGRAPH` | `true` | Enable LangGraph StateGraph orchestration on `/api/chat` and LiveKit voice |
| `DATABASE_URL` | `postgresql://...` | External cloud PostgreSQL connection URI (Neon, Supabase, Render, etc.) |
| `REDIS_URL` | `rediss://...` | External cloud Redis connection URI (Upstash, Redis Cloud, etc.) |
| `LIVEKIT_URL` | `wss://...livekit.cloud` | LiveKit Cloud WebSocket URL |
| `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | *(required)* | LiveKit project credentials |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | HTTP & WebSocket server bind settings |
| `LOG_LEVEL` | `info` | Logging verbosity (`debug`, `info`, `warning`, `error`) |

---

## 3. Production Deployment Options

### Option A: Docker & Docker Compose (Recommended)

The repository provides a multi-stage, non-root `Dockerfile` and `docker-compose.yml` with health checks and persistent volume mounting.

#### 1. Build and Run with Docker Compose
```bash
# Start container in detached mode
docker-compose up -d --build

# Inspect running containers
docker-compose ps

# View live container logs
docker-compose logs -f
```

#### 2. Standalone Docker Run
```bash
# Build production image
docker build -t nexus-voice-assistant:latest .

# Run with persistent data volume and environment variables
docker run -d \
  --name nexus_voice_assistant \
  --restart unless-stopped \
  -p 8000:8000 \
  -e OPENAI_API_KEY="your-api-key-here" \
  -e OPENAI_MODEL="gpt-4o" \
  -v nexus_data:/app/data \
  nexus-voice-assistant:latest
```

#### 3. Verify Health Check
```bash
docker inspect --format='{{json .State.Health}}' nexus_voice_assistant
curl http://localhost:8000/health
```

---

### Option B: Cloud Platform Deployments

Nexus is fully containerized and automatically adheres to dynamic cloud port bindings (`${PORT:-8000}`).

#### 1. Deploy on Render (Blueprint via `render.yaml`)
1. Push your repository to GitHub (`keshav045/voice-assistant`).
2. In the [Render Dashboard](https://dashboard.render.com), click **New +** -> **Blueprint** and select your repository.
3. Render reads `render.yaml` and creates the `nexus-voice-assistant` Docker web service (`plan: free`, with `START_LIVEKIT_WORKER=true` and `/health` check).
4. Enter your secret values when prompted (`OPENROUTER_API_KEY` or `OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, `DATABASE_URL`, `REDIS_URL`, `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, plus optional Gmail/Google OAuth keys) and click **Deploy Blueprint** (or update them anytime under **Environment**).
5. Once live, copy your `https://<your-service>.onrender.com` URL:
   - Leave `GOOGLE_REDIRECT_URI` unset (it auto-resolves to `https://<your-service>.onrender.com/api/auth/google/callback`) and add that exact callback URL to **Google Cloud Console -> Credentials -> Authorized redirect URIs**.
6. *(Optional Paid Scale-Out)*: To run `run_livekit.py start` in a dedicated Render Background Worker (`plan: starter`), uncomment `nexus-voice-worker` in `render.yaml`, set `START_LIVEKIT_WORKER=false` on the web service, share secrets via a Render Environment Group, and add `BACKEND_URL=https://<your-service>.onrender.com`.

#### 2. Deploy on Railway
1. Install Railway CLI or connect via the [Railway Dashboard](https://railway.app).
2. Click **New Project** -> **Deploy from GitHub Repo**.
3. Set the required environment variables (`DEEPGRAM_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`, `DATABASE_URL`, `REDIS_URL`, `LIVEKIT_*`).
4. Railway automatically builds the included `Dockerfile` and exposes the service.

#### 3. Deploy on Fly.io
1. Install `flyctl` and log in:
   ```bash
   fly auth login
   ```
2. Initialize app:
   ```bash
   fly launch --no-deploy
   ```
3. Set secrets and deploy (state is stored in external cloud PostgreSQL + Redis):
   ```bash
   fly secrets set DEEPGRAM_API_KEY="your-deepgram-key" OPENAI_API_KEY="your-llm-key" DATABASE_URL="postgresql://..." REDIS_URL="rediss://..."
   fly deploy
   ```

#### 4. Deploy on Google Cloud Run
```bash
gcloud run deploy nexus-assistant \
  --source . \
  --platform managed \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars DEEPGRAM_API_KEY="your-key",OPENAI_API_KEY="your-llm-key",OPENAI_BASE_URL="https://openrouter.ai/api/v1",OPENAI_MODEL="nvidia/nemotron-3-ultra-550b-a55b:free",DATABASE_URL="postgresql://...",REDIS_URL="rediss://..."
```

---

### Option D: Vercel Serverless Deployment

Nexus AI includes configuration for Vercel Serverless deployment using `@vercel/python`, `api/index.py`, and `vercel.json`.

#### 1. Push Your Code to GitHub
```bash
git push -u origin main
```

#### 2. Import into Vercel
1. Navigate to your [Vercel Dashboard](https://vercel.com/dashboard) and click **"Add New..." > "Project"**.
2. Select your repository.
3. Root Directory: `./` (leave default).

#### 3. Add Environment Variables
In the Vercel Project Settings, expand **Environment Variables** and add:
- `DEEPGRAM_API_KEY`: Your Deepgram API key
- `OPENAI_API_KEY`: Your OpenRouter or NVIDIA NIM API key
- `OPENAI_BASE_URL`: `https://openrouter.ai/api/v1` (or `https://integrate.api.nvidia.com/v1`)
- `OPENAI_MODEL`: `nvidia/nemotron-3-ultra-550b-a55b:free` (or `nvidia/nemotron-3-ultra-550b-a55b`)
- `DATABASE_URL`: Cloud PostgreSQL URI
- `REDIS_URL`: Cloud Redis URI
- `SENDER_EMAIL` / `SENDER_APP_PASSWORD` / `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`: *(Optional)* Gmail integration

#### 4. Deploy
Click **"Deploy"** to build the FastAPI service backed by external PostgreSQL and Redis.

---

### Option C: Bare-Metal / Linux VPS (Ubuntu/Debian)

For deployment on dedicated servers, AWS EC2, or DigitalOcean Droplets using **systemd** and **Nginx**.

#### 1. Setup User and Repository
```bash
sudo useradd -m -s /bin/bash nexusapp
sudo usermod -aG sudo nexusapp
sudo su - nexusapp

git clone <your-repository-url> /home/nexusapp/voice-assistant
cd /home/nexusapp/voice-assistant

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
nano .env
```

#### 2. Configure Systemd Service
Create `/etc/systemd/system/nexus-assistant.service`:
```ini
[Unit]
Description=Nexus AI Voice Assistant Service
After=network.target

[Service]
Type=simple
User=nexusapp
WorkingDirectory=/home/nexusapp/voice-assistant
EnvironmentFile=/home/nexusapp/voice-assistant/.env
ExecStart=/home/nexusapp/voice-assistant/.venv/bin/python run_server.py
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
```

Enable and start the service:
```bash
sudo systemctl daemon-reload
sudo systemctl enable nexus-assistant
sudo systemctl start nexus-assistant
sudo systemctl status nexus-assistant
```

#### 3. Nginx Reverse Proxy with SSL (Certbot)
Create `/etc/nginx/sites-available/nexus-assistant`:
```nginx
server {
    server_name yourdomain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 86400;
    }
}
```

Enable site and acquire free SSL certificate:
```bash
sudo ln -s /etc/nginx/sites-available/nexus-assistant /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl restart nginx
sudo certbot --nginx -d yourdomain.com
```

---

## 4. Production Health Probes & Monitoring

The application includes two dedicated monitoring endpoints:
- `GET /health`: Used by load balancers, container orchestrators (Docker, Kubernetes), and uptime monitors.
- `GET /api/health`: Provides diagnostic status on PostgreSQL connectivity, Redis memory/session store health, Deepgram configuration, and Nemotron 3 Ultra readiness.

Example payload:
```json
{
  "status": "healthy",
  "database": "ok",
  "database_backend": "postgresql",
  "redis": {"connected": true, "backend": "redis"},
  "llm_provider": "openrouter",
  "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
  "llm_ready": true,
  "deepgram_ready": true,
  "stt_model": "flux-general-en",
  "tts_model": "aura-2-andromeda-en",
  "orchestrator": "langgraph",
  "service": "AI Assistant",
  "version": "1.0.0"
}
```

---

## 5. Security & Maintenance Checklist

- [x] **Non-Root Container**: Container runs under dedicated user `appuser` (UID 1000).
- [x] **Database & Memory Store**: External cloud PostgreSQL (`psycopg_pool.ConnectionPool` + `PostgresSaver`) paired with Redis (`REDIS_URL`) for fast session state, task/memory caching, and HITL confirmations.
- [x] **Credential Protection**: Passwords hashed using PBKDF2-HMAC-SHA256 (`db/models.py`). Session tokens are cryptographically random 256-bit hexadecimal strings.
- [x] **Dynamic Port Binding**: Application responds dynamically to `$PORT` passed by cloud container providers.
- [x] **Graceful Fallbacks**: Web-based launcher and clipboard messaging fallback gracefully when desktop applications or GUI displays are unavailable.

