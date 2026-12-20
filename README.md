# Nexus AI — Personal Voice Assistant & Autonomous Real-Time Agent

An intelligent, voice-first AI assistant that converses naturally in real time and executes real-world actions across your browser, email, calendar, tasks, optional local Python runner, and web search.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688.svg)](https://fastapi.tiangolo.com)
[![LangGraph](https://img.shields.io/badge/LangGraph-Autonomous_Agent-blueviolet.svg)](https://langchain-ai.github.io/langgraph/)
[![LiveKit WebRTC](https://img.shields.io/badge/LiveKit-WebRTC_Voice-00D2B4.svg)](https://livekit.io/)
[![Deepgram Flux & Aura](https://img.shields.io/badge/Deepgram-Flux_STT_%2B_Aura_TTS-13EF93.svg)](https://deepgram.com/)
[![PostgreSQL & Redis](https://img.shields.io/badge/Storage-PostgreSQL_%2B_Redis-336791.svg)](https://www.postgresql.org/)
[![Tests](https://img.shields.io/badge/tests-Pytest-blue.svg)]()
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## Architecture Overview

Nexus AI combines a **FastAPI** gateway, **LangGraph** autonomous tool orchestration with human-in-the-loop (HITL) interrupts, a **LiveKit WebRTC + Deepgram Flux/Aura** streaming voice pipeline, **Nemotron 3 Ultra / OpenAI** reasoning, and **Cloud PostgreSQL + Redis** persistence.

```mermaid
flowchart TD
    User([User Voice / Text]) <-->|Full-Duplex WebRTC / REST / SSE| WebUI[Executive Web Dashboard]

    subgraph VoiceEngine["Real-Time LiveKit + Deepgram Voice Pipeline"]
        WebUI -->|1. Unique Room Token| TokenEndpoint[GET /api/livekit/token]
        WebUI <-->|2. Bidirectional Audio| LiveKitCloud[LiveKit Cloud SFU]
        LiveKitCloud <-->|3. Audio Stream| LiveKitWorker[agent/livekit_worker.py]
        LiveKitWorker --> VAD[Silero VAD + Deepgram Flux EOT]
        VAD --> STT["STT: Deepgram Flux (flux-general-en) / OpenAI Whisper Fallback"]
        STT --> AgentLoop[Autonomous Agent & Bidirectional Screening]
        AgentLoop --> TTS["TTS: Deepgram Aura (aura-2-andromeda-en) / OpenAI TTS-1 Fallback"]
    end

    subgraph CoreBackend["FastAPI Gateway & Agent Orchestration"]
        WebUI -->|HTTP /api/chat & /api/chat/confirm| FastAPIServer[agent/main.py]
        FastAPIServer --> ScreeningEngine[Bidirectional Screening & Guardrails]
        ScreeningEngine --> LangGraphAgent[LangGraph StateGraph + interrupt HITL]
        LangGraphAgent --> LLMProvider["LLM: Nemotron 3 Ultra (OpenRouter/NIM) / OpenAI API"]
        LangGraphAgent --> TracingEngine[Async PostgreSQL Spans & LangSmith Tracer]
        FastAPIServer --> OAuth[Google OAuth 2.0 Handler]
    end

    subgraph ToolSuite["Integrated Autonomous Tool Matrix"]
        LangGraphAgent --> T1[Universal Web Search & Live News + Memory Recall Guard]
        LangGraphAgent --> T2[Clinical Medicine: Curated Pharmacology DB + OpenFDA]
        LangGraphAgent --> T3[Email Engine: Gmail OAuth REST + SMTP + Bulk CSV]
        LangGraphAgent --> T4[App Launcher & WhatsApp Web Automation]
        LangGraphAgent --> T5[Math & Code: Calculator and Opt-in Python Runner]
        LangGraphAgent --> T6[Calendar & Tasks: Slot Finder + Persistent To-Dos]
        LangGraphAgent --> T7[Memory & RAG: Long-Term Facts + Document Vector Store]
    end

    subgraph PersistenceLayer["Cloud Persistence Layer"]
        LangGraphAgent <--> Checkpoints[(PostgreSQL Checkpoints)]
        FastAPIServer <--> Postgres[(External PostgreSQL - DATABASE_URL)]
        FastAPIServer <--> Redis[(External Redis - REDIS_URL)]
    end
```

---

## Key Capabilities & Features

### 1. Real-Time WebRTC Voice with LiveKit & Deepgram Flux/Aura
- Built on **LiveKit Agents** (`agent/livekit_worker.py`) with unique per-connection room naming and `close_on_disconnect=True` / `delete_room_on_close=True` for reliable reconnects.
- **Streaming STT**: Uses Deepgram Flux (`deepgram.STTv2`, default `flux-general-en`) with native end-of-turn (`TURN_DETECTION=stt`) and Silero Neural VAD. Automatically pairs with OpenAI Whisper via `stt.FallbackAdapter` when an `sk-...` OpenAI key is also configured.
- **Streaming TTS**: Uses Deepgram Aura (`deepgram.TTS`, default `aura-2-andromeda-en`), with automatic `tts.FallbackAdapter` fallback to OpenAI `tts-1` when configured.
- **Turn Telemetry & AEC Guard**: Tracks per-turn EOU/STT/LLM-TTFT/TTS-TTFB latencies (`agent/voice_telemetry.py`), streams room events and transcripts over LiveKit data channels and anonymous timings over `/api/updates/stream` (SSE), and protects against speaker echo with configurable `AEC_WARMUP_DURATION`.

### 2. Unified Multi-Provider LLM Config (`agent/llm_config.py`)
- Single configuration resolver supporting:
  - **OpenRouter** (`https://openrouter.ai/api/v1`, default `nvidia/nemotron-3-ultra-550b-a55b:free` with OpenRouter `reasoning: {"enabled": false}` by default for fast responses; opt in with `NEMOTRON_REASONING=true`).
  - **NVIDIA NIM** (`https://integrate.api.nvidia.com/v1`, `nvidia/nemotron-3-ultra-550b-a55b`).
  - **OpenAI API** (`https://api.openai.com/v1`, `gpt-4o`, `gpt-4o-mini` fallback).
- When running OpenRouter or NVIDIA NIM alongside an OpenAI key (`sk-...`), `OPENAI_FALLBACK_MODEL` provides automatic API failover without altering primary model routing.

### 3. Universal Web Search & Personal Memory Recall Guard (`agent/tools/search.py`)
- Automatically searches the web (`DuckDuckGo`, `Brave` backend, and Google News RSS) for live news, live sports scores, real-time facts, current events, and general knowledge fallback when the LLM lacks live data (`is_llm_refusal_or_no_live_data`).
- **Conversational Memory Guard** (`is_personal_or_conversational_query`): Questions referencing your own identity or earlier turns (such as `"What is my name?"`, `"What did I just say?"`, or `"Remind me what I told you"`) never trigger external web search and answer directly from conversation memory.
- Renders structured live search and news cards in the web dashboard (`web/app.js`).

### 4. Cloud PostgreSQL & Redis Persistence (`db/models.py`, `agent/redis_store.py`, `agent/persistence.py`)
- **PostgreSQL (`DATABASE_URL`)**: Stores users, bearer auth tokens, Google OAuth credentials, chat history, email profiles, tasks, reminders, calendar events, memory facts, RAG document chunks/vectors (`pgvector` / JSON fallback), execution traces, and audit logs across 23 schema tables (`db/schema.sql`).
- **LangGraph checkpointer** writes conversation and approval state directly to PostgreSQL through `PostgresSaver`. This keeps the same state available to the HTTP server and voice worker.
- **Redis (`REDIS_URL`)**: Caches session turn buffers (`agent/session.py`), pending HITL confirmations (`nexus:confirm:{session_id}`), and task summaries with configurable TTLs.
- **Isolated Testing**: During `pytest` runs, `tests/conftest.py` isolates all tests to temporary SQLite databases and in-memory `FakeRedis` with zero cloud mutation.

### 5. Unified User Accounts & 1-Click Google OAuth Email
- Supports username/password authentication (PBKDF2 salted hashing + bearer tokens) alongside **Continue with Google** (`GET /api/auth/google/url`, `/api/auth/google/callback`).
- Authenticated Gmail delivery uses the official Gmail REST API (`https://gmail.googleapis.com/gmail/v1/users/me/messages/send`) with automatic Gmail SMTP fallback (`SENDER_EMAIL`, `SENDER_APP_PASSWORD`), bulk CSV mailing, and phonetic email cleanup (`agent/tools/email.py`).

### 6. LangGraph Autonomous Agent & Human-in-the-Loop Interrupts (`agent/lc_agent.py`, `agent/lc_tools.py`)
- Uses `StateGraph(AgentState)` with compiled `ToolNode` execution across Nexus tools (`search`, `calculator`, `medical_search`, `run_python_code`, `get_current_time`, `open_app`, `send_whatsapp_message`, `send_email`, `search_emails`, `summarize_email`, `draft_reply`, `add_task`, `list_tasks`, `complete_task`, `delete_task`, `list_events`, `find_free_slot`, `create_event`, `remember`, `forget`, `search_my_docs`).
- Irreversible side-effect actions (`send_email`, `delete_task`, `create_event`) gate on `interrupt()` before executing any mutation and resume cleanly through `POST /api/chat/confirm` or conversational `"yes"` / `"no"` turns.

### 7. Bidirectional Screening & Observability (`agent/screening.py`, `agent/tracing.py`)
- **Input Screening**: Blocks prompt injection / jailbreak attempts, refuses toxic or out-of-scope physical commands, and masks accidental API keys or payment card strings before model calls.
- **Output Screening**: Enforces clean spoken text (`clean_spoken_text`) without markdown leakage, appends clinical disclaimers on medical replies, and redacts leaked credentials.
- **Async Tracing**: Logs span trees and latency metrics asynchronously into `execution_traces` in PostgreSQL via a background writer thread (avoiding chat turn stalls), with optional **LangSmith** Cloud integration (`LANGCHAIN_TRACING_V2` / `LANGSMITH_API_KEY`).

### 8. Autonomous Tool Suite
- **Clinical Medicine (`agent/tools/medical.py`)**: Curated pharmacology lookups + OpenFDA Drug Label API + medical search fallback with pediatric dosage safeguards and medical disclaimers.
- **Desktop & Web Launcher (`agent/tools/launcher.py`)**: Opens native Windows programs and websites (`YouTube`, `WhatsApp`, `LinkedIn`, `Spotify`, `GitHub`, `Gmail`) with automatic search query extraction.
- **WhatsApp Automation (`agent/tools/whatsapp.py`)**: Generates pre-filled WhatsApp Web URLs and triggers chat launches without blocking the server.
- **Calculator and Python runner** evaluate arithmetic locally. Set `ENABLE_HOST_PYTHON=true` only in a trusted local environment. Python snippets run in a subprocess with the host account's filesystem permissions.
- **Calendar, Tasks, Memory & Local RAG**: Conflict-aware free slot discovery (`calendar.py`), prioritized tasks (`tasks.py`), semantic long-term memory (`memory.py` / `memory_tools.py`), and cosine-similarity document retrieval (`rag/ingest.py`, `rag/store.py`).

---

## Cloud Stack Summary

| Component | Primary Implementation | Optional Fallback / Test Mode |
|---|---|---|
| Live Voice Transport | LiveKit Cloud WebRTC (`run_livekit.py`) | Direct REST `/api/stt` & `/api/tts` |
| Speech-to-Text (STT) | Deepgram Flux (`flux-general-en` WS) & Nova-3 REST | OpenAI `whisper-1` (`sk-...` key) |
| Text-to-Speech (TTS) | Deepgram Aura (`aura-2-andromeda-en`) | OpenAI `tts-1` (`sk-...` key) / Windows Speech CLI |
| Turn Detection | Deepgram Flux native EOT (`TURN_DETECTION=stt`) + Silero VAD | Silero Neural VAD |
| Primary LLM | Nemotron 3 Ultra via OpenRouter / NVIDIA NIM, or OpenAI API | `OPENAI_FALLBACK_MODEL` (`gpt-4o-mini`) or `FALLBACK_LLM_MODEL` |
| Relational & Vector DB | External PostgreSQL (`DATABASE_URL`, e.g. Neon) | Isolated temp SQLite during `pytest` (`tests/conftest.py`) |
| Session Cache & HITL | External Redis (`REDIS_URL`, e.g. Upstash) | In-memory `FakeRedis` during `pytest` |
| Agent Orchestration | LangGraph `StateGraph` + `PostgresSaver` | Classic tool-calling fallback (`agent/main.py`) |

---

## Directory Structure

```text
voice-assistant/
├── agent/
│   ├── main.py                  # FastAPI REST, SSE, Auth, OAuth & WebSocket gateway
│   ├── llm_config.py            # Unified OpenRouter / NVIDIA NIM / OpenAI / Deepgram resolver
│   ├── lc_tools.py              # LangChain @tool wrappers with pre-mutation interrupt() gates
│   ├── lc_agent.py              # LangGraph StateGraph loop & checkpointer runner
│   ├── persistence.py           # PostgreSQL checkpointer & health checks
│   ├── redis_store.py           # Redis session memory, HITL confirmations & task cache
│   ├── livekit_worker.py        # LiveKit WebRTC + Deepgram Flux/Aura worker
│   ├── voice_telemetry.py       # Per-turn EOU/STT/LLM/TTS latency tracker
│   ├── voice.py                 # Spoken text cleaner & Deepgram / OpenAI / SAPI CLI audio helpers
│   ├── local_voice.py           # Legacy local audio utility retained for fallback compatibility
│   ├── screening.py             # Bidirectional input/output security & safety guardrails
│   ├── tracing.py               # Background-flushed PostgreSQL & optional LangSmith tracer
│   ├── prompts.py               # Master system prompt and voice formatting rules
│   ├── safety.py                # Confirmation gating policy definitions
│   ├── confirm.py               # Natural language yes/no confirmation intent parser
│   ├── session.py               # Redis-backed + in-memory conversation turn buffer
│   ├── memory.py                # Persistent semantic fact storage & recall
│   ├── cli.py                   # Interactive terminal CLI chat runner
│   └── tools/
│       ├── search.py            # Universal web search (DuckDuckGo/Brave/RSS) & recall guard
│       ├── medical.py           # Curated clinical DB + OpenFDA pharmacology search
│       ├── email.py             # Gmail OAuth REST + SMTP + bulk CSV composer/sender
│       ├── launcher.py          # Windows OS program & browser URL launcher
│       ├── whatsapp.py          # Pre-filled WhatsApp Web conversation automation
│       ├── calc.py              # AST-safe calculator (arithmetic, %, GST, discounts)
│       ├── coding.py            # Opt-in host Python runner
│       ├── calendar.py          # PostgreSQL calendar events & free slot detection
│       ├── tasks.py             # Task CRUD backed by PostgreSQL + Redis
│       ├── docs.py              # Indexed document search tool
│       └── memory_tools.py      # Remember / forget tool interfaces
├── db/
│   ├── schema.sql               # Relational schema for PostgreSQL (23 tables) & test SQLite
│   └── models.py                # Connection pool & data access layer (PostgreSQL + test SQLite)
├── evals/
│   ├── run_suite.py             # Master evaluation suite orchestrator
│   ├── harness.py               # Evaluation harness & JSON reporting
│   ├── benchmark.py             # Agent & retriever latency/cost benchmarks
│   ├── benchmark_voice.py       # Hardware profiler & voice WER/CER/latency telemetry runner
│   ├── metric_registry.py       # Metric pass thresholds & promotion rules
│   └── eval_*.py                # Modular retrieval, latency, cost, safety, and toxicity evals
├── rag/
│   ├── ingest.py                # Document chunking & embedding ingestion pipeline
│   └── store.py                 # Vector similarity store (PostgreSQL + cosine reranking)
├── tests/
│   ├── conftest.py              # Automated temp SQLite + FakeRedis isolation fixture
│   ├── test_stack_and_universal_search.py  # Stack config, Redis, memory guard & search routing
│   ├── test_bug_fixes_regression.py        # End-to-end regression suite
│   ├── test_langgraph_safety.py # LangGraph interrupts & HITL resumption
│   ├── test_screening_and_tracing.py       # Guardrails, tracing & persistence checks
│   ├── test_livekit.py          # LiveKit endpoints, Deepgram config & voice tools
│   └── test_*.py                # Unit tests for auth, calc, email, launcher, medical, voice, whatsapp
├── web/
│   ├── index.html               # Executive web dashboard
│   ├── app.js                   # LiveKit WebRTC client, SSE handler & tool cards
│   └── style.css                # Dashboard styles
├── run_server.py                # FastAPI HTTP/WebSocket server entrypoint (port 8000)
├── run_livekit.py               # LiveKit Cloud WebRTC worker entrypoint
├── run_voice.py                 # Standalone terminal microphone/speaker loop
├── run_golden_tests.py          # Golden scenario suite runner
├── docker-compose.yml           # Container deployment definition
├── DEPLOYMENT.md                # Cloud deployment guide (PostgreSQL, Redis, LiveKit, Render/VPS)
├── requirements.txt             # Python dependencies
└── .env.example                 # Template configuration for all services
```

---

## REST & WebSocket API Reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health`, `/api/health` | Storage health and configured providers. |
| `GET /ready` | Production configuration, database, checkpointer, Redis and LiveKit worker readiness. |
| `POST` | `/api/auth/signup`, `/api/auth/login`, `/api/auth/logout`, `GET /api/auth/me` | User account authentication and session bearer tokens. |
| `GET/POST` | `/api/auth/google/url`, `/callback`, `/status`, `/disconnect` | 1-click Google OAuth flow for Gmail access. |
| `POST` | `/api/chat` | Primary conversational turn endpoint (LangGraph + screening + tool dispatch). |
| `POST` | `/api/chat/confirm` | Resumes interrupted HITL tool calls (`send_email`, `delete_task`, `create_event`). |
| `POST` | `/api/langgraph/chat` | Direct LangGraph agent turn execution endpoint. |
| `POST` | `/api/screening/check` | Evaluates input or output strings against screening guardrails. |
| `GET` | `/api/livekit/token`, `/api/livekit/status` | Generates unique-room WebRTC tokens and reports LiveKit worker readiness. |
| `GET` | `/api/updates/stream`, `POST /api/updates/publish` | Server-Sent Events stream for anonymous voice timings. The worker upload requires `X-Nexus-Internal-Key`. |
| `GET` | `/api/metrics/livekit`, `GET /api/news` | Voice latency metrics (P50/P95) and cached live news summaries. |
| `POST` | `/api/stt`, `POST /api/tts` | REST Speech-to-Text (Deepgram Nova-3 / OpenAI Whisper) & Text-to-Speech (Deepgram Aura / OpenAI TTS-1). |
| `GET/DELETE` | `/api/history`, `/api/history/{session_id}`, `/api/sessions/{target_id}` | Conversation session listing, retrieval, and cleanup. |
| `GET/DELETE` | `/api/traces`, `/api/traces/{trace_id}`, `/api/langsmith/status` | Execution traces require `X-Nexus-Internal-Key`. LangSmith has a separate status probe. |
| `GET` | `/api/checkpoints`, `/api/checkpoints/{session_id}`, `/api/persistence/health` | LangGraph thread inspection requires `X-Nexus-Internal-Key`. Persistence has a separate health check. |
| `WS` | `/ws/voice/{session_id}` | Bidirectional WebSocket voice/text event stream. |

---

Set `NEXUS_INTERNAL_API_KEY` to a shared secret on the backend and LiveKit worker to enable protected trace and checkpoint endpoints and uploads of anonymous voice timings. Browser voice and transcripts use their own LiveKit room.

## Run locally on Windows

Use Python 3.11 and PowerShell from the project root. A fresh installation needs the optional speech dependencies.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe run_server.py --local
```

Open [the dashboard](http://127.0.0.1:8000). Click **Record voice**, wait for **Listening**, say “What time is it?” and click again to send. Escape cancels a recording. Each clip stops after 30 seconds. The first request may download the selected Whisper model. Windows Speech produces WAV replies, with browser speech as a fallback.

Local mode runs one server on loopback, keeps chat history and LangGraph checkpoints in `.nexus-local/`, and uses an in-memory Redis substitute. Pending local confirmations expire when the server exits. The server reads local model and timezone settings without loading cloud credentials from `.env`. Web search, news, and externally hosted dashboard assets still use the network.

### Optional local language model

The local launcher checks `OPENAI_BASE_URL` on loopback for the model named by `OPENAI_MODEL`. Start that service first. If the model is missing, the dashboard shows **Built-in tools** and still handles arithmetic, time, tasks and other recognized commands.

For example, with the Transformers serving CLI and Qwen2.5 weights already installed and cached, run this in a separate PowerShell terminal.

```powershell
$env:HF_HUB_OFFLINE = "1"
$env:OMP_NUM_THREADS = "3"
transformers serve --host 127.0.0.1 --port 18094 --model-timeout 90 --device cpu --dtype float32 --no-trust-remote-code
```

Start the assistant in the project terminal with these process-only overrides.

```powershell
$env:OPENAI_BASE_URL = "http://127.0.0.1:18094/v1"
$env:OPENAI_MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
$env:WHISPER_MODEL_SIZE = "tiny.en"
.\.venv\Scripts\python.exe run_server.py --local
```

## Cloud quickstart

### 1. Prerequisites
- Python 3.11+
- External **PostgreSQL** (`DATABASE_URL`, e.g., Neon) and **Redis 6.2+** (`REDIS_URL`, e.g., Upstash)
- **LiveKit Cloud** credentials (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`)
- **Deepgram API key** (`DEEPGRAM_API_KEY`) for Flux STT and Aura TTS
- **LLM API key** (`OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, or `OPENAI_API_KEY`)

### 2. Install Dependencies

```bash
git clone https://github.com/keshav045/voice-assistant.git
cd voice-assistant

python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Configure `.env`

Copy `.env.example` to `.env` and populate your credentials (see [`.env.example`](.env.example) for the complete reference):

```bash
cp .env.example .env
```

```ini
# LLM (OpenRouter Nemotron 3 Ultra, NVIDIA NIM, or OpenAI API)
OPENROUTER_API_KEY=your-openrouter-api-key
OPENAI_BASE_URL=https://openrouter.ai/api/v1
OPENAI_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free
# Optional direct OpenAI key (used as primary when OPENAI_BASE_URL is api.openai.com, or automatic fallback)
OPENAI_API_KEY=your-openai-api-key
OPENAI_FALLBACK_MODEL=gpt-4o-mini

# Deepgram Flux (STT) & Aura (TTS)
DEEPGRAM_API_KEY=your-deepgram-api-key
DEEPGRAM_STT_MODEL=flux-general-en
DEEPGRAM_REST_STT_MODEL=nova-3
DEEPGRAM_TTS_MODEL=aura-2-andromeda-en
TURN_DETECTION=stt

# Cloud PostgreSQL & Redis
DATABASE_URL=postgresql://user:password@ep-example.region.aws.neon.tech/neondb?sslmode=require
REDIS_URL=rediss://default:password@example.upstash.io:6379

# LiveKit Cloud WebRTC
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=your-livekit-api-key
LIVEKIT_API_SECRET=your_secret_here
```

### 4. Start the Server & Voice Worker

**Terminal 1 — FastAPI Backend & Web Dashboard (`http://localhost:8000`):**
```bash
.venv\Scripts\python.exe run_server.py
```

**Terminal 2 — LiveKit WebRTC Voice Worker:**
```bash
.venv\Scripts\python.exe run_livekit.py dev
```

---

## Testing & Evaluation

Run the credential-free evaluation and check a running local server from a second terminal.

```powershell
.\.venv\Scripts\python.exe -m evals.run_suite --offline
.\.venv\Scripts\python.exe scripts/smoke.py --voice --model
```

The offline report goes to `evals/offline_report.json` and skips the production promotion gate. The smoke test uses generated speech encoded as WebM/Opus. It checks transcription, chat, audio replies, LangGraph, task confirmation, duplicate confirmation handling, and history cleanup. Omit `--model` when using only built-in tools. Omit `--voice` on systems without Windows Speech.

GitHub Actions runs the regression and offline checks, builds the Docker image, and runs `scripts/smoke.py --ci` against disposable PostgreSQL and Redis services. The CI option creates a test account. Use it only with a disposable database.

### 1. Pytest Unit & Regression Suite
All tests run isolated in temporary SQLite + in-memory `FakeRedis` (`tests/conftest.py`) with zero changes to production cloud databases:
```bash
.venv\Scripts\python.exe -m pytest -v
```

### 2. Evaluation Harness
Evaluates retrieval accuracy, reranking, latency, cost, leakage defense, safety gating, toxicity blocking, and ops readiness:
```bash
.venv\Scripts\python.exe -m evals.run_suite
```
The suite writes `evals/suite_report.json` and uses temporary SQLite and FakeRedis storage. Provider readiness checks require the corresponding configuration.

---

## Deployment

Follow the [local Docker release guide](DEPLOYMENT.md#option-a--local-docker-release) for the loopback dashboard, PostgreSQL, Redis, Deepgram and either OpenRouter or NVIDIA. Production requires sign-in and a registered LiveKit worker. Run the live smoke test before release.

---

## License

This project is licensed under the [MIT License](LICENSE).
