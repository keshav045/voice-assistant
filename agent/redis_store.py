"""Redis client and caching layer for session memory, HITL confirmations, and tasks."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional

import redis

logger = logging.getLogger("nexus.redis")

_REDIS_CLIENT: Optional[Any] = None
_REDIS_URL_BOUND: Optional[str] = None
_FAKE_REDIS_CLIENT: Optional[Any] = None


def _allow_memory_cache() -> bool:
    return bool(
        os.environ.get("NEXUS_LOCAL") == "1"
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("NEXUS_TEST_USE_FAKEREDIS") == "1"
        or os.environ.get("NEXUS_TEST_DB_PATH")
    )


def reset_redis_client() -> None:
    """Reset cached Redis client connections (used by tests and reconfiguration)."""
    global _REDIS_CLIENT, _REDIS_URL_BOUND, _FAKE_REDIS_CLIENT
    _REDIS_CLIENT = None
    _REDIS_URL_BOUND = None
    _FAKE_REDIS_CLIENT = None


def _clean_redis_url() -> str:
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        or "pytest" in sys.modules
        or os.environ.get("NEXUS_TEST_USE_FAKEREDIS") == "1"
    ) and os.environ.get("NEXUS_TEST_ALLOW_CLOUD") != "1":
        return ""
    return os.environ.get("REDIS_URL", "").strip().strip('"').strip("'").strip()


def get_redis_client() -> Any:
    """Return an active Redis client backed by REDIS_URL (or FakeRedis in isolated pytest runs)."""
    global _REDIS_CLIENT, _REDIS_URL_BOUND, _FAKE_REDIS_CLIENT

    redis_url = _clean_redis_url()
    if redis_url and not redis_url.startswith("your-"):
        if _REDIS_CLIENT is not None and _REDIS_URL_BOUND == redis_url:
            return _REDIS_CLIENT
        client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=5.0,
            socket_timeout=5.0,
        )
        _REDIS_CLIENT = client
        _REDIS_URL_BOUND = redis_url
        return client

    if _allow_memory_cache():
        if _FAKE_REDIS_CLIENT is None:
            import fakeredis
            _FAKE_REDIS_CLIENT = fakeredis.FakeRedis(decode_responses=True)
        return _FAKE_REDIS_CLIENT

    raise RuntimeError(
        "REDIS_URL is required for Redis session memory, HITL confirmations, and task caching "
        "(e.g. rediss://default:<password>@<host>:<port>)."
    )


def redis_health_check() -> Dict[str, Any]:
    """Probe Redis connectivity without raising exceptions."""
    redis_url = _clean_redis_url()
    if not redis_url or redis_url.startswith("your-"):
        if _allow_memory_cache():
            try:
                client = get_redis_client()
                ok = bool(client.ping())
                return {"connected": ok, "backend": "fakeredis"}
            except Exception as exc:
                return {"connected": False, "backend": "fakeredis", "error": str(exc)}
        return {"connected": False, "backend": "unconfigured", "error": "REDIS_URL is not set."}

    try:
        client = get_redis_client()
        ok = bool(client.ping())
        return {"connected": ok, "backend": "redis"}
    except Exception as exc:
        return {"connected": False, "backend": "redis", "error": str(exc)}


# --- Pending HITL Confirmations ---

def redis_set_confirmation(session_id: str, payload: Dict[str, Any], ttl_seconds: int = 900) -> None:
    """Persist pending human-in-the-loop confirmation state in Redis."""
    client = get_redis_client()
    client.setex(f"nexus:confirm:{session_id}", ttl_seconds, json.dumps(payload))


def redis_get_confirmation(session_id: str) -> Optional[Dict[str, Any]]:
    """Fetch pending HITL confirmation state for session_id if present."""
    client = get_redis_client()
    raw = client.get(f"nexus:confirm:{session_id}")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def redis_pop_confirmation(session_id: str) -> Optional[Dict[str, Any]]:
    """Atomically read and delete pending HITL confirmation state."""
    raw = get_redis_client().getdel(f"nexus:confirm:{session_id}")
    return json.loads(raw) if raw else None


# --- Fast Memory Facts & Task List Cache ---

def redis_get_cached_tasks(user_id: Optional[str], status: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Read cached task list for user/status from Redis if available."""
    try:
        uid_key = (user_id or "_all_").strip() or "_all_"
        st_key = (status or "_all_").strip() or "_all_"
        raw = get_redis_client().get(f"nexus:tasks:{uid_key}:{st_key}")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def redis_cache_tasks(user_id: Optional[str], status: Optional[str], tasks: List[Dict[str, Any]], ttl_seconds: int = 180) -> None:
    """Store task query results in Redis with short TTL."""
    try:
        uid_key = (user_id or "_all_").strip() or "_all_"
        st_key = (status or "_all_").strip() or "_all_"
        get_redis_client().setex(f"nexus:tasks:{uid_key}:{st_key}", ttl_seconds, json.dumps(tasks))
    except Exception:
        pass


def redis_invalidate_tasks(user_id: Optional[str] = None) -> None:
    """Invalidate cached task entries after writes."""
    try:
        client = get_redis_client()
        patterns = [f"nexus:tasks:{(user_id or 'guest').strip() or 'guest'}:*", "nexus:tasks:_all_:*"]
        for pat in patterns:
            keys = list(client.scan_iter(match=pat))
            if keys:
                client.delete(*keys)
    except Exception:
        pass


def redis_get_cached_facts(user_id: Optional[str], category: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Read cached semantic memory facts from Redis."""
    try:
        uid_key = (user_id or "_all_").strip() or "_all_"
        cat_key = (category or "_all_").strip() or "_all_"
        raw = get_redis_client().get(f"nexus:facts:{uid_key}:{cat_key}")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def redis_cache_facts(user_id: Optional[str], category: Optional[str], facts: List[Dict[str, Any]], ttl_seconds: int = 300) -> None:
    """Cache user semantic memory facts in Redis."""
    try:
        uid_key = (user_id or "_all_").strip() or "_all_"
        cat_key = (category or "_all_").strip() or "_all_"
        get_redis_client().setex(f"nexus:facts:{uid_key}:{cat_key}", ttl_seconds, json.dumps(facts))
    except Exception:
        pass


def redis_invalidate_facts(user_id: Optional[str] = None) -> None:
    """Invalidate cached semantic memory facts after additions or deletions."""
    try:
        client = get_redis_client()
        patterns = [f"nexus:facts:{(user_id or 'guest').strip() or 'guest'}:*", "nexus:facts:_all_:*"]
        for pat in patterns:
            keys = list(client.scan_iter(match=pat))
            if keys:
                client.delete(*keys)
    except Exception:
        pass
