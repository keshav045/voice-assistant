"""Redis-backed conversation session buffer.

Keeps the last N messages per session_id in Redis with TTL and rolling summaries.
"""

import json
import time
from typing import Any, Dict, List

from agent.redis_store import get_redis_client

# Max messages (user+assistant pairs = MAX_FULL_MESSAGES * 2) to retain verbatim
MAX_FULL_MESSAGES = 10
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


def scoped_session_id(user_id: str, session_id: str) -> str:
    """Keep externally supplied conversation IDs inside the caller's account."""
    return json.dumps([user_id, session_id], separators=(",", ":"))


def _session_key(session_id: str) -> str:
    return f"nexus:session:{session_id}"


def _save_session(session_id: str, sess: Dict[str, Any]) -> None:
    client = get_redis_client()
    client.setex(_session_key(session_id), SESSION_TTL_SECONDS, json.dumps(sess))


def restore_saved_turns(user_id: str, chat_id: str, session_id: str) -> None:
    """Repopulate a user's expired or upgraded conversation cache from saved chat turns."""
    from db.models import db_list_chat_history

    client = get_redis_client()
    key = _session_key(session_id)
    if client.exists(key):
        return
    turns = db_list_chat_history(user_id=user_id, session_id=chat_id, limit=MAX_FULL_MESSAGES)
    messages = []
    for turn in reversed(turns):
        messages.append({"role": "user", "content": turn["user_message"]})
        messages.append({"role": "assistant", "content": turn["spoken_reply"]})
    if messages:
        state = {"messages": messages, "summary": None, "last_access": time.time()}
        client.set(key, json.dumps(state), ex=SESSION_TTL_SECONDS, nx=True)


def get_session(session_id: str) -> Dict[str, Any]:
    """Return or initialize session dict in Redis for session_id."""
    client = get_redis_client()
    raw = client.get(_session_key(session_id))
    if raw:
        try:
            sess = json.loads(raw)
            sess["last_access"] = time.time()
            _save_session(session_id, sess)
            return sess
        except Exception:
            pass

    sess = {
        "messages": [],
        "summary": None,
        "last_access": time.time(),
    }
    _save_session(session_id, sess)
    return sess


def get_messages_for_prompt(session_id: str) -> List[Dict[str, str]]:
    """Return message history list to prepend before the current user turn."""
    sess = get_session(session_id)
    result: List[Dict[str, str]] = []

    if sess.get("summary"):
        result.append({
            "role": "system",
            "content": f"[Conversation so far]\n{sess['summary']}",
        })

    result.extend(sess.get("messages", []))
    return result


def add_turn(session_id: str, user_text: str, assistant_text: str) -> None:
    """Append a completed user->assistant turn to Redis and summarize older turns if over capacity."""
    sess = get_session(session_id)
    messages = list(sess.get("messages", []))
    messages.append({"role": "user", "content": user_text})
    messages.append({"role": "assistant", "content": assistant_text})

    if len(messages) > MAX_FULL_MESSAGES * 2:
        half = MAX_FULL_MESSAGES
        old = messages[:half]
        messages = messages[half:]

        lines = []
        for m in old:
            prefix = "User" if m["role"] == "user" else "Assistant"
            lines.append(f"{prefix}: {m['content'][:200]}")

        new_summary = "\n".join(lines)
        summary = (sess["summary"] + "\n" + new_summary) if sess.get("summary") else new_summary
        if len(summary) > 2000:
            summary = summary[-2000:]
        sess["summary"] = summary

    sess["messages"] = messages
    sess["last_access"] = time.time()
    _save_session(session_id, sess)


def clear_session(session_id: str) -> None:
    """Delete all messages and summary for a session from Redis."""
    get_redis_client().delete(_session_key(session_id))
