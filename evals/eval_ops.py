"""Evaluates operational readiness: PostgreSQL/test DB concurrency, Redis, Nemotron 3 Ultra, Deepgram, LiveKit."""

import os
import sys
from typing import Any, Dict

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from evals.harness import EvalHarness
from db.models import get_db_connection, is_postgres_active, list_database_tables
from agent.llm_config import resolve_deepgram_api_key, resolve_llm_config
from agent.redis_store import redis_health_check


def run_ops_eval(harness: EvalHarness, *, offline: bool = False) -> Dict[str, Any]:
    # 1. Database connectivity & concurrency check (PostgreSQL pool or test SQLite WAL)
    db_concurrency_ok = False
    try:
        with get_db_connection() as conn:
            if is_postgres_active():
                conn.execute("SELECT 1;").fetchone()
                db_concurrency_ok = True
            else:
                row = conn.execute("PRAGMA journal_mode;").fetchone()
                if row and str(row[0]).lower() in {"wal", "memory"}:
                    db_concurrency_ok = True
    except Exception:
        db_concurrency_ok = False

    # 2. Database Tables Verification
    required_tables = ["chat_history", "tasks", "memory_facts", "reminders", "notes", "users", "user_oauth_tokens"]
    try:
        existing_tables = list_database_tables()
    except Exception:
        existing_tables = []
    tables_ok = all(t in existing_tables for t in required_tables)

    # 3. Redis + Nemotron 3 Ultra + LiveKit + Deepgram Readiness
    redis_status = redis_health_check()
    redis_ok = bool(redis_status.get("connected"))
    llm_cfg = resolve_llm_config()
    llm_ready = bool(llm_cfg.get("configured"))
    deepgram_ready = bool(resolve_deepgram_api_key())
    from agent.llm_config import livekit_credentials
    livekit_ready = all(livekit_credentials())

    harness.record_test(
        "eval_ops",
        "Database Concurrency & Pool",
        db_concurrency_ok,
        db_concurrency_ok,
        "PostgreSQL connection pool active" if is_postgres_active() else "Test SQLite WAL active",
    )
    harness.record_test("eval_ops", "Database Tables Integrity", tables_ok, tables_ok, f"{len(required_tables)} essential tables verified")
    harness.record_test("eval_ops", "Redis Memory & Confirmation Store", redis_ok, redis_ok, f"backend={redis_status.get('backend')}")
    if offline:
        print("  [SKIP] Offline run excludes LLM, Deepgram and LiveKit configuration checks.")
    else:
        harness.record_test("eval_ops", "LLM configuration", llm_ready, llm_ready, f"{llm_cfg['provider']} ({llm_cfg['model']})")
        harness.record_test("eval_ops", "Deepgram configuration", deepgram_ready, deepgram_ready, f"Key configured={deepgram_ready}")
        harness.record_test("eval_ops", "LiveKit configuration", livekit_ready, livekit_ready, f"Credentials configured={livekit_ready}")

    return {
        "database_backend": "postgresql" if is_postgres_active() else "sqlite-test",
        "db_concurrency_ok": db_concurrency_ok,
        "database_tables_intact": tables_ok,
        "redis_connected": redis_ok,
        "llm_configured": llm_ready,
        "deepgram_configured": deepgram_ready,
        "livekit_configured": livekit_ready,
    }


if __name__ == "__main__":
    h = EvalHarness()
    run_ops_eval(h)
