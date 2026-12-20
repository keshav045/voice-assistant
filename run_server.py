"""Production Server Launcher for Personal Voice Assistant.

Reads configuration from environment variables (.env):
- HOST (default: 0.0.0.0)
- PORT (default: 8000, dynamic for Render/Railway/Fly.io/Heroku/AWS)
- WORKERS (default: 1)
- RELOAD (default: false in production)
"""

import argparse
import os
import subprocess
import sys
import threading
from dotenv import dotenv_values, load_dotenv

from agent.llm_config import livekit_credentials
from agent.production import configuration_errors, production

# Ensure current workspace root is in sys.path
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT_DIR)


def configure_local() -> None:
    """Start one loopback worker with its own stores and local speech services."""
    import httpx
    from urllib.parse import urlsplit

    settings = dotenv_values(os.path.join(ROOT_DIR, ".env"))
    data = os.getenv("NEXUS_LOCAL_DIR") or os.path.join(ROOT_DIR, ".nexus-local")
    base = (os.getenv("OPENAI_BASE_URL") or settings.get("OPENAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")
    model = os.getenv("OPENAI_MODEL") or settings.get("OPENAI_MODEL") or settings.get("OLLAMA_MODEL")
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", ENVIRONMENT="development", NEXUS_LOCAL="1", HOST="127.0.0.1",
        WORKERS="1", RELOAD="false", START_LIVEKIT_WORKER="false",
        DATABASE_URL="", POSTGRES_URL="", REDIS_URL="",
        DB_PATH=os.path.join(data, "assistant.db"),
        CHECKPOINTS_DB_PATH=os.path.join(data, "checkpoints.sqlite"),
        LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false",
        LLM_PROVIDER="tools", OPENAI_MODEL="Built-in tools", OPENAI_BASE_URL="",
        OPENAI_API_KEY="", NVIDIA_API_KEY="", OPENROUTER_API_KEY="", DEEPGRAM_API_KEY="",
        LIVEKIT_URL="", LIVEKIT_API_KEY="", LIVEKIT_API_SECRET="",
        USE_LANGGRAPH="false", ENABLE_HOST_PYTHON="false", NEXUS_DISABLE_DESKTOP_SIDE_EFFECTS="1",
    )
    os.environ.setdefault("WHISPER_MODEL_SIZE", settings.get("WHISPER_MODEL_SIZE") or settings.get("WHISPER_MODEL") or "tiny.en")
    os.environ.setdefault("DEFAULT_TIMEZONE", settings.get("DEFAULT_TIMEZONE") or "Asia/Kolkata")
    if model and urlsplit(base).hostname in {"localhost", "127.0.0.1", "::1"}:
        try:
            response = httpx.get(f"{base}/models", timeout=2, trust_env=False)
            response.raise_for_status()
            if any(item.get("id") == model for item in response.json()["data"]):
                os.environ.update(OPENAI_BASE_URL=base, OPENAI_MODEL=model, OPENAI_API_KEY="local",
                                  LLM_PROVIDER="openai_compatible")
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
    print(f"Local mode | {os.environ['OPENAI_MODEL']} | Whisper {os.environ['WHISPER_MODEL_SIZE']}")


def _should_start_embedded_worker() -> bool:
    """Return True when single-container hosting enables embedded LiveKit worker execution."""
    flag = os.environ.get("START_LIVEKIT_WORKER", "").strip().lower()
    if flag not in {"1", "true", "yes", "on"}:
        return False
    if production() and configuration_errors():
        return False
    return all(livekit_credentials())


def _start_livekit_supervisor(stop_event: threading.Event) -> threading.Thread:
    """Run `run_livekit.py start` in a managed child process alongside Uvicorn."""

    def _runner() -> None:
        worker_script = os.path.join(ROOT_DIR, "run_livekit.py")
        while not stop_event.is_set():
            proc = subprocess.Popen([sys.executable, worker_script, "start"], cwd=ROOT_DIR)
            while not stop_event.is_set() and proc.poll() is None:
                stop_event.wait(0.5)
            if stop_event.is_set():
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                break
            stop_event.wait(5)

    t = threading.Thread(target=_runner, daemon=True, name="nexus-livekit-supervisor")
    t.start()
    return t


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the Nexus web assistant")
    parser.add_argument("--local", action="store_true", help="Use local SQLite, memory cache and Whisper on localhost")
    if parser.parse_args().local:
        configure_local()
    else:
        load_dotenv()

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    reload = os.environ.get("RELOAD", "false").lower() in ("true", "1", "yes")
    workers = int(os.environ.get("WORKERS", "1")) if not reload else 1
    log_level = os.environ.get("LOG_LEVEL", "info").lower()
    embedded_lk = _should_start_embedded_worker()

    print("=" * 65)
    print("   Starting AI Assistant")
    print(f"   Listening on: http://{host}:{port}")
    print(f"   API Docs:     http://{host}:{port}/docs")
    print(f"   Health Check: http://{host}:{port}/health")
    print(f"   Workers:      {workers} | Reload: {reload} | Embedded LiveKit: {embedded_lk}")
    print("=" * 65)

    stop_event = threading.Event()
    supervisor = _start_livekit_supervisor(stop_event) if embedded_lk else None

    try:
        uvicorn.run(
            "agent.main:app",
            host=host,
            port=port,
            reload=reload,
            workers=workers,
            log_level=log_level,
            access_log=not production(),
        )
    finally:
        stop_event.set()
        if supervisor is not None:
            supervisor.join(timeout=6)
