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

For a local release, skip to Option A. For managed hosting, configure the service environment using the sample keys and set ENVIRONMENT=production.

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

### Option A — Local Docker release

Use a running Linux Docker engine and Docker Compose v2 or later. The local overlay starts PostgreSQL 16 and Redis 7 on an internal network with named volumes. The app listens on loopback. The separate desktop demo uses its own SQLite database.

#### Prepare settings in PowerShell

~~~
.\.venv\Scripts\python.exe scripts/prepare_release.py
$stack = @("--env-file", ".env.production", "-f", "docker-compose.yml", "-f", "compose.local.yml")
docker compose @stack config --quiet
docker compose @stack build
docker compose @stack run --rm --no-deps nexus-voice-assistant python -m agent.production
~~~

The helper creates an ignored .env.production once. It generates a URL-safe PostgreSQL password and an internal API key and copies only the LiveKit, Deepgram, OpenRouter and NVIDIA credentials present in .env. It preserves an existing release file. Keep this file private. Avoid printing expanded Compose configuration. Shell variables override file settings.

Before starting, set LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, DEEPGRAM_API_KEY and either OPENROUTER_API_KEY or NVIDIA_API_KEY in .env.production. Choose a model available to the selected account with OPENAI_MODEL, or leave it blank for the configured Nemotron default. With both keys present OpenRouter takes priority. Leave OPENAI_BASE_URL unset for automatic routing. An optional Google sign-in integration requires both Google client credentials and a fixed HTTPS GOOGLE_REDIRECT_URI. Leave these blank for a local password-only release.

#### Start and check

~~~
docker compose @stack up -d --wait --wait-timeout 180
docker compose @stack ps
Invoke-RestMethod http://127.0.0.1:8000/ready
~~~

A partial stack can serve local tools while readiness fails. The embedded worker is withheld when production settings are incomplete. Inspect the configuration command above for missing variable names. Restart after changes using docker compose @stack up -d --build. The default port can be changed in .env.production.

Create a dedicated smoke account on [the local dashboard](http://127.0.0.1:8000). Supply the existing account via NEXUS_SMOKE_USER and NEXUS_SMOKE_PASSWORD in the shell environment. Run this opt-in check only when provider usage is authorized. It calls the providers and can incur charges.

~~~
.\.venv\Scripts\python.exe scripts/smoke.py --live
~~~

The check uses sign-in, a LiveKit grant, Deepgram audio synthesis and transcription, a LangGraph model response and reply synthesis. It removes the test conversation and logs out. To check WebRTC separately, connect the dashboard microphone and ask for the time. Verify an audible answer and disconnect. The HTTP check does not establish a media room.

#### Test the release without cloud credentials

The GitHub workflow runs this isolated stack after the regression and offline suites. Use a fresh Compose project and a clean shell without provider, tracing or database environment variables. Only use --ci on a disposable database. It creates test users.

~~~
$env:POSTGRES_PASSWORD = "ci-only"
$env:START_LIVEKIT_WORKER = "false"
$env:PORT = "18093"
$ci = @("-p", "nexus-release-check", "--env-file", ".env.production.example", "-f", "docker-compose.yml", "-f", "compose.local.yml")
docker compose @ci up -d --build
curl.exe --fail --retry 35 --retry-all-errors --retry-delay 2 http://127.0.0.1:18093/health
.\.venv\Scripts\python.exe scripts/smoke.py --port 18093 --ci
docker compose @ci down --volumes
Remove-Item Env:POSTGRES_PASSWORD, Env:START_LIVEKIT_WORKER, Env:PORT
~~~

Only this disposable project should use the volume removal option. The missing provider settings intentionally keep /ready at HTTP 503 in this test.

### Option B: Cloud Platform Deployments

Nexus is fully containerized and automatically adheres to dynamic cloud port bindings (`${PORT:-8000}`).

#### 1. Deploy on Render (Blueprint via `render.yaml`)
1. Push your repository to GitHub (`keshav045/voice-assistant`).
2. In the [Render Dashboard](https://dashboard.render.com), click **New +** -> **Blueprint** and select your repository.
3. Render reads `render.yaml` and creates the `nexus-voice-assistant` Docker web service (`plan: free`, with `START_LIVEKIT_WORKER=true` and a /ready check).
4. Enter your secret values when prompted (`OPENROUTER_API_KEY` or `OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, `DATABASE_URL`, `REDIS_URL`, `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, plus optional Gmail/Google OAuth keys) and click **Deploy Blueprint** (or update them anytime under **Environment**).
5. Once live, copy your `https://<your-service>.onrender.com` URL:
   - Leave `GOOGLE_REDIRECT_URI` unset (it auto-resolves to `https://<your-service>.onrender.com/api/auth/google/callback`) and add that exact callback URL to **Google Cloud Console -> Credentials -> Authorized redirect URIs**.
6. *(Optional Paid Scale-Out)*: To run `run_livekit.py start` in a dedicated Render Background Worker (`plan: starter`), uncomment `nexus-voice-worker` in `render.yaml`, set `START_LIVEKIT_WORKER=false` on the web service, share secrets via a Render Environment Group, and configure both BACKEND_URL and a private LIVEKIT_WORKER_HEALTH_URL that the web container can reach.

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

## 4. Monitoring and operations

| Endpoint | Meaning |
| --- | --- |
| GET /health or /api/health | Checks database and Redis connectivity and reports configured capabilities. |
| GET /ready | Returns 200 only with valid production configuration, PostgreSQL, a working LangGraph PostgreSQL checkpointer, Redis and a registered worker. Returns 503 otherwise. Use for Docker and load balancer checks. |
| GET /api/persistence/health | Reports storage backends. Production responses omit record counts. |

Readiness makes no billable model or speech requests. Use the live smoke test before approving a release. Offline evaluations cover deterministic behavior only.

## 5. Release maintenance

- Keep the local stack bound to loopback. Before exposing a deployment, configure HTTPS and trusted proxy headers, control sign-ups, set provider spending limits, and back up the persistent stores. The local overlay is a single-host setup.
- Production requires a signed-in user for chat, LiveKit tokens, speech and news. It limits account requests to 15 per client address and assistant requests to 60 per account per minute. Production voice uses LiveKit. The legacy voice WebSocket is disabled.
- Session tokens are stored as digests and expire after seven days. Users with older sessions must sign in again. Use a separate, private LiveKit project for the release.
- Stop with docker compose @stack down to retain the volumes. Back up PostgreSQL using pg_dump and retain a tested restore before changing schema or storage. Keep the original PostgreSQL password for that volume. Editing the file alone does not change an initialized database password.
- Tag the last verified image before upgrading. For rollback, restore the previous Compose files and image and use up -d --no-build with compatible volumes. Restore from the backup when a schema change prevents rollback.
- Refresh requirements-linux.lock using the uv command in its header. Review the diff and rebuild. Keep web-build/package-lock.json in sync with the dashboard dependencies. The production image builds the CSS and bundles the browser SDK and fonts without a runtime CDN dependency.
