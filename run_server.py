"""Production Server Launcher for Personal Voice Assistant.

Reads configuration from environment variables (.env):
- HOST (default: 0.0.0.0)
- PORT (default: 8000, dynamic for Render/Railway/Fly.io/Heroku/AWS)
- WORKERS (default: 1)
- RELOAD (default: false in production)
"""

import os
import subprocess
import sys
import threading
from dotenv import load_dotenv

# Ensure current workspace root is in sys.path
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT_DIR)
load_dotenv()


def _should_start_embedded_worker() -> bool:
    """Return True when single-container hosting enables embedded LiveKit worker execution."""
    flag = os.environ.get("START_LIVEKIT_WORKER", "").strip().lower()
    if flag not in {"1", "true", "yes", "on"}:
        return False
    for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        val = os.environ.get(k, "").strip()
        if not val or val.startswith(("your-", "your_")):
            return False
    return True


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
                break
            stop_event.wait(5)

    t = threading.Thread(target=_runner, daemon=True, name="nexus-livekit-supervisor")
    t.start()
    return t


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    reload = os.environ.get("RELOAD", "false").lower() in ("true", "1", "yes")
    workers = int(os.environ.get("WORKERS", "1")) if not reload else 1
    log_level = os.environ.get("LOG_LEVEL", "info").lower()
    embedded_lk = _should_start_embedded_worker()

    print("=" * 65)
    print("   Starting AI Assistant (Production)")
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
        )
    finally:
        stop_event.set()
        if supervisor is not None:
            supervisor.join(timeout=6)
