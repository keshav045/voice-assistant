"""Production checks. Configuration validation never opens a database or prints secrets."""

import os
from urllib.parse import urlsplit

import httpx

from agent.llm_config import livekit_credentials, model_name_is_secret, resolve_deepgram_api_key, resolve_llm_config


def production() -> bool:
    return os.getenv("ENVIRONMENT", "").strip().lower() in {"prod", "production"}


def enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _valid_url(raw: str, schemes: set[str]) -> bool:
    try:
        url = urlsplit(raw.strip())
        return bool(url.scheme in schemes and url.hostname and url.port != 0
                    and "your-" not in raw and "example." not in raw)
    except ValueError:
        return False


def worker_url() -> str:
    if enabled("START_LIVEKIT_WORKER"):
        return "http://127.0.0.1:8081/"
    return os.getenv("LIVEKIT_WORKER_HEALTH_URL", "").strip()


def configuration_errors() -> list[str]:
    errors = []
    if not production():
        errors.append("Set ENVIRONMENT=production.")
    if enabled("NEXUS_LOCAL") or enabled("NEXUS_TEST_USE_FAKEREDIS") or any(os.getenv(k) for k in (
        "NEXUS_TEST_DB_PATH", "NEXUS_TEST_CHECKPOINTS_DB_PATH"
    )):
        errors.append("Remove local and test storage overrides.")
    if enabled("ENABLE_HOST_PYTHON") or enabled("RELOAD") or enabled("DEBUG"):
        errors.append("Disable ENABLE_HOST_PYTHON, DEBUG and RELOAD.")
    if not _valid_url(os.getenv("DATABASE_URL", ""), {"postgres", "postgresql"}):
        errors.append("Set DATABASE_URL to a PostgreSQL connection string.")
    if not _valid_url(os.getenv("REDIS_URL", ""), {"redis", "rediss"}):
        errors.append("Set REDIS_URL to a Redis connection string.")
    try:
        cfg = resolve_llm_config()
        if not cfg["configured"] or not _valid_url(cfg["base_url"], {"https"}):
            errors.append("Configure an HTTPS model endpoint and a key for its provider.")
        if not (resolve_deepgram_api_key() or cfg["openai_api_key"]):
            errors.append("Set DEEPGRAM_API_KEY or a direct OPENAI_API_KEY for speech.")
    except ValueError:
        if model_name_is_secret(os.getenv("OPENAI_MODEL", "")):
            errors.append("OPENAI_MODEL must be a model ID or blank. Remove the credential from this field.")
        else:
            errors.append("Check OPENAI_BASE_URL.")
    url, key, secret = livekit_credentials()
    if not (_valid_url(url, {"wss"}) and key and secret):
        errors.append("Set LIVEKIT_URL (wss), LIVEKIT_API_KEY and LIVEKIT_API_SECRET.")
    if not _valid_url(worker_url(), {"http", "https"}):
        errors.append("Enable START_LIVEKIT_WORKER or set LIVEKIT_WORKER_HEALTH_URL.")
    if enabled("START_LIVEKIT_WORKER") and os.getenv("PORT") == "8081":
        errors.append("Use a web PORT other than the embedded worker port 8081.")
    if os.getenv("GOOGLE_CLIENT_ID") or os.getenv("GOOGLE_CLIENT_SECRET"):
        if not (os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET")
                and _valid_url(os.getenv("GOOGLE_REDIRECT_URI", ""), {"https"})):
            errors.append("Configure both Google credentials and an HTTPS GOOGLE_REDIRECT_URI, or omit all three.")
    return errors


def worker_ready() -> bool:
    """LiveKit Agents reports HTTP 200 OK only after the worker registers."""
    try:
        response = httpx.get(worker_url(), timeout=1.5, trust_env=False)
        return response.status_code == 200 and response.text.strip() == "OK"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return False


def readiness() -> dict[str, bool]:
    from agent.persistence import get_checkpointer
    from agent.redis_store import redis_health_check
    from db.models import get_db_connection, is_postgres_active

    checks = {"configuration": not configuration_errors(), "postgres": False,
              "checkpoints": False, "redis": False, "livekit": False}
    if is_postgres_active():
        try:
            with get_db_connection() as conn:
                conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            checks["postgres"] = True
            saver = get_checkpointer()
            saver.get_tuple({"configurable": {"thread_id": "nexus-health-probe"}})
            checks["checkpoints"] = type(saver).__name__ == "PostgresSaver"
        except Exception:
            # Never return storage exceptions or connection strings in the probe.
            pass
    cache = redis_health_check()
    checks["redis"] = cache.get("backend") == "redis" and bool(cache.get("connected"))
    checks["livekit"] = bool(worker_url()) and worker_ready()
    return checks


def take_request_slot(scope: str, identity: str, limit: int) -> bool:
    """Atomically count a minute of traffic across all application workers."""
    import hashlib
    import time
    from agent.redis_store import get_redis_client

    key = f"nexus:limit:{scope}:{hashlib.sha256(identity.encode()).hexdigest()}:{int(time.time()) // 60}"
    with get_redis_client().pipeline(transaction=True) as batch:
        count, _ = batch.incr(key).expire(key, 120).execute()
    return count <= limit


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    failures = configuration_errors()
    for error in failures:
        print(f"[FAIL] {error}")
    if not failures:
        print("Production settings present. Verify connectivity using /ready and the live smoke test.")
    raise SystemExit(bool(failures))
