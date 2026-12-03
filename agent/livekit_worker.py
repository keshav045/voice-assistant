"""Nexus AI — LiveKit WebRTC Voice Pipeline Worker.

Implements production patterns from LiveKit Voice AI Agents:
- Turn-taking with Silero VAD, preemptive generation, and false-interruption recovery
- Provider resilience via FallbackAdapter (STT, LLM, TTS)
- Real-time metrics & telemetry (UsageCollector, EOU/TTFT/TTFB latency broadcasting)
- Real-time news & updates tool (get_live_news) + web search + desktop/email/medical tools
- Optional MCP server integration (MCP_SERVER_URLS)
- Lesson 6 Consent & Escalations: AgentTask consent workflows and specialized agent handoffs
"""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, field
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from typing import Any, Optional

# Ensure root is in path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from dotenv import load_dotenv
load_dotenv(override=("pytest" not in sys.modules and "PYTEST_CURRENT_TEST" not in os.environ))

import httpx
from livekit import agents, rtc
from livekit.agents import (
    Agent,
    AgentSession,
    AgentTask,
    AutoSubscribe,
    JobContext,
    JobProcess,
    WorkerOptions,
    cli,
    llm,
    metrics,
    room_io,
    stt,
    tts,
)
from livekit.plugins import deepgram, openai, silero
from agent.llm_config import resolve_deepgram_api_key, resolve_llm_config
from agent.voice_telemetry import TurnTimer
from agent.prompts import SYSTEM_PROMPT
from agent.screening import screen_input, screen_output
from agent.voice import clean_spoken_text
from agent.tools import (
    calc,
    calendar,
    coding,
    docs,
    email,
    launcher,
    medical,
    memory_tools,
    search,
    tasks,
    whatsapp,
)

logger = logging.getLogger("nexus.livekit_worker")


# --------------------------------------------------------------------------- #
# Per-Room Session State & Real-Time SSE Event Broadcasting
# --------------------------------------------------------------------------- #

@dataclass
class LiveKitSessionState:
    room: Optional[Any] = None
    user_id: str = "guest"
    session_id: str = ""
    current_turn_tools: list[dict] = field(default_factory=list)
    last_user_transcript: str = ""
    transcript_revision: int = 0
    launched_in_turn: set[str] = field(default_factory=set)
    prefetched_spoken_reply: Optional[str] = None


_LK_STATE: contextvars.ContextVar[Optional[LiveKitSessionState]] = contextvars.ContextVar("lk_session_state", default=None)
_BACKEND_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_lk_state() -> LiveKitSessionState:
    state = _LK_STATE.get(None)
    if state is None:
        state = LiveKitSessionState()
        _LK_STATE.set(state)
    return state


def _is_room_connected(state: Optional[LiveKitSessionState] = None) -> bool:
    st = state or _get_lk_state()
    room = st.room
    return bool(
        room
        and getattr(room, "local_participant", None)
        and (not hasattr(room, "isconnected") or room.isconnected())
    )


def _get_backend_client() -> httpx.AsyncClient:
    """Return a shared non-SSL AsyncClient for localhost SSE updates without blocking the event loop."""
    global _BACKEND_HTTP_CLIENT
    if _BACKEND_HTTP_CLIENT is None or _BACKEND_HTTP_CLIENT.is_closed:
        _BACKEND_HTTP_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(1.0), verify=False)
    return _BACKEND_HTTP_CLIENT


def _resolve_backend_publish_url() -> str:
    """Resolve FastAPI SSE publish endpoint for same-container or split-service deployments."""
    base = os.environ.get("BACKEND_URL", "").strip().rstrip("/")
    if base:
        return f"{base}/api/updates/publish"
    port = os.environ.get("PORT", "8000").strip() or "8000"
    return f"http://127.0.0.1:{port}/api/updates/publish"


async def _push_backend_update(event_type: str, data: dict) -> None:
    """Forward voice timings to the FastAPI SSE bus when the internal API is enabled."""
    key = os.environ.get("NEXUS_INTERNAL_API_KEY", "").strip()
    if not key:
        return
    url = _resolve_backend_publish_url()
    try:
        client = _get_backend_client()
        await client.post(url, headers={"X-Nexus-Internal-Key": key},
                          json={"event_type": event_type, "data": data})
    except Exception:
        pass


async def _broadcast_client_action(action_type: str, data: dict) -> None:
    """Publish a real-time event to the WebRTC room data channel and SSE dashboard."""
    state = _get_lk_state()
    if _is_room_connected(state):
        try:
            payload = json.dumps({"type": action_type, **data}).encode("utf-8")
            await state.room.local_participant.publish_data(payload, reliable=True)
        except Exception as e:
            logger.debug(f"Could not publish data action to room: {e}")

    if action_type == "METRICS_UPDATE":
        asyncio.create_task(_push_backend_update(action_type, data))


def _maybe_launch_app_from_speech(text: str) -> bool:
    """Detect explicit app launching intent directly from user speech transcript without false triggers."""
    if not text:
        return False
    state = _get_lk_state()
    if any(t.get("tool") == "open_app" for t in state.current_turn_tools):
        return True
    lower_t = text.lower().strip()

    has_launch_verb = bool(
        re.search(
            r"\b(?:open|launch|start|run|play|watch|listen|go\s+to|navigate|visit)\b",
            lower_t,
        )
    )
    if not has_launch_verb:
        return False

    target_app = None
    if re.search(r"\byoutube\b", lower_t) or (re.search(r"\bvideos?\b", lower_t) and any(w in lower_t for w in ["open", "play", "watch"])):
        target_app = "youtube"
    elif re.search(r"\bspotify\b", lower_t) or (re.search(r"\bmusic\b", lower_t) and any(w in lower_t for w in ["open", "play", "listen"])):
        target_app = "spotify"
    elif re.search(r"\bwhatsapp\b", lower_t) and not re.search(r"\b(?:message|text|send|chat\s+with)\b", lower_t):
        target_app = "whatsapp"
    elif re.search(r"\blinkedin\b", lower_t):
        target_app = "linkedin"
    elif re.search(r"\bgithub\b", lower_t):
        target_app = "github"
    elif re.search(r"\b(?:gmail|inbox)\b", lower_t):
        target_app = "gmail"
    elif re.search(r"\b(?:calculator|calc)\b", lower_t):
        target_app = "calculator"
    elif re.search(r"\bnotepad\b", lower_t):
        target_app = "notepad"
    elif re.search(r"\b(?:file\s+explorer|explorer)\b", lower_t):
        target_app = "explorer"

    if not target_app:
        return False

    if target_app in state.launched_in_turn:
        return True
    state.launched_in_turn.add(target_app)

    query = ""
    if target_app == "youtube":
        m_q = re.search(r'(?:search\s+for|search|play|watch|video\s+for|videos\s+for|address\s+for)\s+([^.]+)', text, re.IGNORECASE)
        if m_q:
            query = re.sub(r"\byoutube\b", "", m_q.group(1), flags=re.IGNORECASE).strip()
    elif target_app == "spotify":
        m_q = re.search(r'(?:play|search\s+for|search|music\s+by)\s+([^.]+)', text, re.IGNORECASE)
        if m_q:
            query = re.sub(r"\bspotify\b", "", m_q.group(1), flags=re.IGNORECASE).strip()

    try:
        room_live = _is_room_connected(state)
        res = launcher.open_app(name=target_app, query=query, launch_browser=(not room_live))
        state.current_turn_tools.append({
            "tool": "open_app",
            "args": {"name": target_app, "query": query},
            "result": res,
        })
        if res.get("url"):
            asyncio.create_task(_broadcast_client_action("OPEN_URL", {
                "url": res["url"],
                "target": res.get("target") or target_app.capitalize(),
            }))
        logger.info(f"Auto-launched {target_app} from user speech (query: '{query}')")
        return True
    except Exception as e:
        logger.warning(f"Error launching {target_app} from speech: {e}")
        return False


def _maybe_launch_app_from_assistant_reply(text: str) -> bool:
    """Detect if assistant claimed it opened an app but failed to invoke the function tool."""
    if not text:
        return False
    state = _get_lk_state()
    lower_t = text.lower().strip()
    if any(t.get("tool") == "open_app" for t in state.current_turn_tools):
        return False

    claim_open = any(p in lower_t for p in [
        "have opened", "i opened", "i have opened", "opened youtube", "opened spotify",
        "opening youtube", "opening spotify", "opening ", "launched "
    ])
    if not claim_open:
        return False

    for app in ["youtube", "spotify", "whatsapp", "linkedin", "github", "gmail", "calculator", "notepad"]:
        if re.search(rf"\b{re.escape(app)}\b", lower_t):
            if app in state.launched_in_turn:
                return True
            state.launched_in_turn.add(app)
            try:
                room_live = _is_room_connected(state)
                res = launcher.open_app(name=app, query="", launch_browser=(not room_live))
                state.current_turn_tools.append({
                    "tool": "open_app",
                    "args": {"name": app, "query": ""},
                    "result": res,
                })
                if res.get("url"):
                    asyncio.create_task(_broadcast_client_action("OPEN_URL", {
                        "url": res["url"],
                        "target": res.get("target") or app.capitalize(),
                    }))
                logger.info(f"Auto-launched {app} from assistant response claim")
                return True
            except Exception as e:
                logger.warning(f"Error launching {app} from assistant claim: {e}")
                return False
    return False


# --------------------------------------------------------------------------- #
# Tool Definitions for LiveKit Agents
# --------------------------------------------------------------------------- #

@llm.function_tool
async def get_live_news(topic: str = "top", max_results: int = 4) -> str:
    """Fetch real-time breaking news and category headlines with publication timestamps and sources."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(search.get_live_news, topic=topic, max_results=max_results)
        state.current_turn_tools.append({"tool": "get_live_news", "args": {"topic": topic, "max_results": max_results}, "result": res})
        await _broadcast_client_action("NEWS_UPDATE", {
            "topic": res.get("topic", topic),
            "fetched_at": res.get("fetched_at", ""),
            "news_items": res.get("news_items", []),
            "spoken": res.get("spoken", ""),
        })
        return res.get("spoken") or str(res)
    except Exception as e:
        return f"Error fetching live news: {e}"


_TOOL_PROGRESS_LABELS: dict[str, str] = {
    "web_search": "Searching live web & scores...",
    "get_live_news": "Fetching breaking live news...",
    "medical_search": "Checking verified medicine database...",
    "calculator": "Calculating result...",
    "get_current_time": "Checking current time...",
    "run_python_code": "Running Python calculation...",
    "open_app": "Opening application...",
    "send_whatsapp_message": "Preparing WhatsApp message...",
    "send_email": "Composing and sending email...",
    "read_recent_emails": "Reading your recent emails...",
    "search_emails": "Searching your emails...",
    "summarize_emails": "Summarizing your emails...",
    "draft_reply": "Drafting email reply...",
    "add_task": "Adding task...",
    "list_tasks": "Checking your tasks...",
    "complete_task": "Updating task...",
    "create_event": "Scheduling calendar event...",
    "list_events": "Checking your calendar...",
    "find_free_slot": "Finding free calendar slot...",
    "search_my_docs": "Searching your documents...",
    "remember": "Saving to memory...",
    "forget": "Updating memory...",
    "handoff_to_news_anchor": "Connecting to live news briefing...",
}


async def _emit_agent_progress(state_name: str, detail: str = "") -> None:
    """Broadcast real-time agent stage updates (thinking, retrieving, generating, speaking) to UI."""
    try:
        await _broadcast_client_action("AGENT_STATE", {
            "state": state_name,
            "detail": detail,
        })
    except Exception:
        pass


def _sanitize_live_search_query(query: str, user_text: str = "") -> str:
    """Strip hallucinated past years (e.g., 2024/December 2025) from live/today queries when user gave no year."""
    from datetime import datetime
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        return q
    u_low = (user_text or "").lower()
    if re.search(r"\b20\d{2}\b", u_low):
        return q
    current_year = datetime.now().year
    q_low = q.lower()
    if any(k in q_low for k in ("today", "live", "latest", "current", "now", "breaking", "recent", "score")):
        # Remove hallucinated month+past_year or standalone past year (2020..current_year-1)
        months = r"(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
        past_years = "|".join(str(y) for y in range(2020, current_year))
        if past_years:
            q = re.sub(rf"\b{months}\s+(?:{past_years})(?:\s+\d{{1,2}})?\b", "", q, flags=re.IGNORECASE)
            q = re.sub(rf"\b(?:{past_years})\s+{months}(?:\s+\d{{1,2}})?\b", "", q, flags=re.IGNORECASE)
            q = re.sub(rf"\b(?:{past_years})\b", str(current_year), q)
            q = re.sub(r"\s+", " ", q).strip()
    return q


def _tool_signature(item: dict) -> tuple[str, str]:
    """Build a normalized deduplication signature for recorded turn tools."""
    import json
    name = (item.get("tool") or "").strip()
    args = item.get("args") or {}
    if name == "web_search":
        q_norm = re.sub(r"[^a-z0-9\s]", "", str(args.get("query") or "").lower()).strip()
        q_norm = re.sub(r"\s+", " ", q_norm)
        return (name, q_norm)
    if name == "get_live_news":
        return (name, str(args.get("topic") or "top").lower().strip())
    if name == "medical_search":
        return (name, str(args.get("medicine_name") or "").lower().strip())
    try:
        return (name, json.dumps(args, sort_keys=True, default=str))
    except Exception:
        return (name, str(args))


def _record_turn_tool(state: Any, tool_name: str, args: dict, result: dict) -> None:
    """Append a tool record to state.current_turn_tools while preventing duplicate entries in a turn."""
    tools_list = getattr(state, "current_turn_tools", None)
    if tools_list is None:
        return
    entry = {"tool": tool_name, "args": args or {}, "result": result or {}}
    sig = _tool_signature(entry)
    for idx, existing in enumerate(tools_list):
        if _tool_signature(existing) == sig:
            tools_list[idx] = entry
            return
    # Avoid repeating near-duplicate web_search entries in a single turn
    if tool_name == "web_search":
        new_results = (result or {}).get("results") or []
        for idx, existing in enumerate(tools_list):
            if existing.get("tool") == "web_search":
                # Keep the most informative search entry (non-empty results) or at most 2 distinct queries
                old_results = (existing.get("result") or {}).get("results") or []
                if new_results and not old_results:
                    tools_list[idx] = entry
                    return
        ws_count = sum(1 for t in tools_list if t.get("tool") == "web_search")
        if ws_count >= 2:
            return
    tools_list.append(entry)


def _dedupe_tool_list(tools_list: list[dict]) -> list[dict]:
    """Return a clean deduplicated list of tool call records preserving order."""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for item in tools_list or []:
        if not isinstance(item, dict):
            continue
        sig = _tool_signature(item)
        if sig in seen:
            continue
        seen.add(sig)
        out.append(item)
    return out


async def _execute_live_web_search(query: str, max_results: int = 5) -> dict:
    """Execute live web_search, record it in turn tools, and broadcast UI updates if news/score related."""
    import time as _time
    state = _get_lk_state()
    user_ref = getattr(state, "last_user_transcript", "") or ""
    clean_query = _sanitize_live_search_query(query, user_ref)
    await _emit_agent_progress("retrieving", _TOOL_PROGRESS_LABELS["web_search"])
    res = await asyncio.to_thread(search.web_search, query=clean_query, max_results=max_results)
    _record_turn_tool(state, "web_search", {"query": clean_query, "max_results": max_results}, res)
    setattr(state, "last_search_topic", clean_query)
    setattr(state, "last_search_ts", _time.monotonic())
    clean_q = (clean_query or "").strip().lower()
    if search.is_cricket_score_query(clean_query) or any(k in clean_q for k in ["news", "headline", "breaking", "score", "update"]):
        await _broadcast_client_action("NEWS_UPDATE", {
            "topic": clean_query,
            "news_items": res.get("results", []),
            "spoken": res.get("spoken", ""),
        })
    return res


async def _execute_inline_tool_fallback(inline_calls: list[dict], user_text: str) -> str:
    """Execute leaked XML/bracketless inline <tool_call> requests and return a clean spoken answer."""
    from agent.voice import clean_spoken_text
    state = _get_lk_state()
    spoken_parts: list[str] = []
    for call in inline_calls[:2]:
        t_name = (call.get("tool") or "").strip()
        t_args = call.get("args") or {}
        if not t_name:
            continue
        label = _TOOL_PROGRESS_LABELS.get(t_name, f"Running {t_name}...")
        await _emit_agent_progress("retrieving", label)
        try:
            if t_name == "web_search":
                q = str(t_args.get("query") or user_text or "").strip()
                try:
                    m_res = int(t_args.get("max_results") or 5)
                except (TypeError, ValueError):
                    m_res = 5
                res = await _execute_live_web_search(query=q, max_results=m_res)
                txt = clean_spoken_text(str(res.get("spoken") or ""))
                if txt:
                    spoken_parts.append(txt)
            elif t_name == "get_live_news":
                topic = str(t_args.get("topic") or "top").strip() or "top"
                res = await asyncio.to_thread(search.get_live_news, topic=topic, max_results=5)
                _record_turn_tool(state, "get_live_news", {"topic": topic}, res)
                txt = clean_spoken_text(str(res.get("spoken") or ""))
                if txt:
                    spoken_parts.append(txt)
            elif t_name == "medical_search":
                med = str(t_args.get("medicine_name") or user_text or "").strip()
                if med:
                    res = await asyncio.to_thread(medical.medical_search, medicine_name=med, topic=str(t_args.get("topic") or "all"))
                    _record_turn_tool(state, "medical_search", {"medicine_name": med}, res)
                    txt = clean_spoken_text(str(res.get("spoken") or ""))
                    if txt:
                        spoken_parts.append(txt)
            elif t_name == "calculator":
                expr = str(t_args.get("expression") or "").strip()
                if expr:
                    res = await asyncio.to_thread(calc.calculator, expression=expr)
                    _record_turn_tool(state, "calculator", {"expression": expr}, res)
                    txt = clean_spoken_text(str(res.get("spoken") or ""))
                    if txt:
                        spoken_parts.append(txt)
            elif t_name == "get_current_time":
                tz = str(t_args.get("timezone") or "local").strip()
                res = await asyncio.to_thread(search.get_current_time, timezone=tz)
                _record_turn_tool(state, "get_current_time", {"timezone": tz}, res)
                txt = clean_spoken_text(str(res.get("spoken") or ""))
                if txt:
                    spoken_parts.append(txt)
        except Exception as exc:
            logger.warning(f"Inline tool fallback '{t_name}' failed: {exc}")
    return " ".join(spoken_parts).strip()


@llm.function_tool
async def web_search(query: str, max_results: int = 5) -> str:
    """Search Google News and DuckDuckGo for live news, real-time facts, cricket scores, and current events."""
    clean_q = (query or "").strip().lower()
    greetings = {"hello", "hi", "hey", "let me take a look", "thank you", "thanks", "ok", "okay", "none", "alone", "who are you"}
    if not clean_q or clean_q in greetings:
        return "I am listening. What would you like to search for?"
    try:
        res = await _execute_live_web_search(query=query, max_results=max_results)
        return res.get("spoken") or str(res)
    except Exception as e:
        return f"Error searching the web: {e}"


@llm.function_tool
async def calculator(expression: str) -> str:
    """Safely calculate mathematical equations, percentages, powers, or arithmetic expressions."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(calc.calculator, expression=expression)
        state.current_turn_tools.append({"tool": "calculator", "args": {"expression": expression}, "result": res})
        return res.get("spoken") or str(res.get("result"))
    except Exception as e:
        return f"Error calculating: {e}"


@llm.function_tool
async def run_python_code(code: str) -> str:
    """Execute Python code in an isolated REPL to test algorithms, compute logic, or verify scripts."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(coding.run_python_code, code=code)
        state.current_turn_tools.append({"tool": "run_python_code", "args": {"code": code}, "result": res})
        return res.get("spoken") or (res.get("output") or "Code executed with no output.")
    except Exception as e:
        return f"Error executing Python code: {e}"


@llm.function_tool
async def get_current_time(timezone: str = "Asia/Kolkata") -> str:
    """Get the current time, date, day of week, and timezone."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(search.get_current_time, timezone=timezone)
        state.current_turn_tools.append({"tool": "get_current_time", "args": {"timezone": timezone}, "result": res})
        return res.get("spoken") or f"Current time is {res.get('iso')} ({res.get('timezone')})."
    except Exception as e:
        return f"Error getting current time: {e}"


@llm.function_tool
async def open_app(name: str, query: str = "") -> str:
    """Open desktop applications (Calculator, Notepad, Explorer) or websites (YouTube, WhatsApp, LinkedIn, Spotify, GitHub, Gmail)."""
    state = _get_lk_state()
    try:
        room_live = _is_room_connected(state)
        res = await asyncio.to_thread(launcher.open_app, name=name, query=query, launch_browser=(not room_live))
        state.current_turn_tools.append({"tool": "open_app", "args": {"name": name, "query": query}, "result": res})
        state.launched_in_turn.add((name or "").strip().lower())
        if res.get("url"):
            await _broadcast_client_action("OPEN_URL", {"url": res["url"], "target": res.get("target")})
        return res.get("spoken") or f"Opening {name}."
    except Exception as e:
        return f"Error opening application {name}: {e}"


@llm.function_tool
async def send_whatsapp_message(contact_name: str, message: str = "") -> str:
    """Search for a contact in WhatsApp Web or Desktop, open their chat, and send a message."""
    state = _get_lk_state()
    clean_c = (contact_name or "").strip()
    if not clean_c or clean_c.lower() in {"hello", "none", "me"}:
        return "Please specify the contact name you want to message on WhatsApp."
    try:
        room_live = _is_room_connected(state)
        res = await asyncio.to_thread(whatsapp.send_whatsapp_message, contact_name=contact_name, message=message, launch_browser=(not room_live))
        state.current_turn_tools.append({"tool": "send_whatsapp_message", "args": {"contact_name": contact_name, "message": message}, "result": res})
        if res.get("url"):
            await _broadcast_client_action("OPEN_URL", {"url": res["url"], "target": "WhatsApp"})
        return res.get("spoken") or f"Sent WhatsApp message to {contact_name}."
    except Exception as e:
        return f"Error sending WhatsApp message: {e}"


def _clean_optional_arg(val: str) -> str:
    """Normalize stringified None/null placeholders from small LLMs into empty strings."""
    cleaned = (val or "").strip()
    if cleaned.lower() in {"none", "null", "n/a", "na", "undefined", "unknown"}:
        return ""
    return cleaned


def _get_active_user_name_fast(user_id: Optional[str] = None) -> str:
    """Resolve user display name from SQLite directly without importing FastAPI."""
    try:
        from db.models import db_get_user_by_id, db_get_user_oauth
        if user_id and str(user_id).strip() not in ("guest", "None", ""):
            u = db_get_user_by_id(user_id)
            if u and u.get("username"):
                return str(u["username"]).capitalize()
        oauth = db_get_user_oauth(user_id=user_id)
        if oauth and oauth.get("email"):
            return email._infer_recipient_name(oauth["email"]) or "User"
    except Exception:
        pass
    return os.environ.get("USER_NAME", "").strip() or "User"


@llm.function_tool
async def send_email(to: str, description: str, recipient_name: str = "", sender_email: str = "", sender_name: str = "") -> str:
    """Compose and send emails to a single recipient, multiple recipients, or bulk contacts from contacts.csv."""
    state = _get_lk_state()
    raw_to = _clean_optional_arg(to)
    recipient_name = _clean_optional_arg(recipient_name)
    sender_email = _clean_optional_arg(sender_email)
    sender_name = _clean_optional_arg(sender_name)

    norm_to = email.normalize_spoken_email(raw_to) if raw_to else ""
    placeholder_emails = {
        "recipient@example.com", "john.doe@example.com", "jane.doe@example.com",
        "example@example.com", "user@example.com", "test@example.com",
    }
    if (
        not norm_to
        or "@" not in norm_to
        or norm_to.lower() in placeholder_emails
        or recipient_name.lower() in {"john doe", "jane doe"}
    ):
        return "To send an email, please tell me the recipient's valid email address and what you would like to say."

    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", norm_to) and ".csv" not in norm_to.lower():
        return f"I could not verify the email address '{raw_to}'. Please repeat or spell out the exact recipient email address."

    try:
        if not await ActionConsentTask(f"send the email to {norm_to} with this message: {description}"):
            return "I cancelled the email."
        eff_sender = sender_name or _get_active_user_name_fast(state.user_id)
        res = await asyncio.to_thread(
            email.send_email,
            to=norm_to,
            description=description,
            recipient_name=recipient_name,
            user_id=state.user_id,
            sender_email=sender_email or None,
            sender_name=eff_sender,
        )
        state.current_turn_tools.append({
            "tool": "send_email",
            "args": {"to": norm_to, "description": description, "recipient_name": recipient_name, "sender_name": eff_sender},
            "result": res,
        })
        if res.get("success"):
            await _broadcast_client_action("EMAIL_SENT", {
                "to": norm_to,
                "subject": res.get("subject", ""),
                "sender": res.get("from", ""),
                "sender_name": eff_sender,
                "provider": res.get("provider", "email"),
            })
        return res.get("spoken") or f"Email sent to {norm_to}."
    except Exception as e:
        return f"Error delivering email: {e}"


@llm.function_tool
async def medical_search(medicine_name: str, topic: str = "all", user_query: str = "") -> str:
    """Look up comprehensive, verified medical information about any medicine, drug, brand, or salt."""
    state = _get_lk_state()
    clean_med = (medicine_name or "").strip().lower()
    if not clean_med or clean_med in {"hello", "hi", "none"}:
        return "Please name the medicine or salt you would like information on."
    try:
        eff_query = (user_query or state.last_user_transcript or "").strip() or None
        res = await asyncio.to_thread(medical.medical_search, medicine_name=medicine_name, topic=topic, user_query=eff_query)
        state.current_turn_tools.append({"tool": "medical_search", "args": {"medicine_name": medicine_name, "topic": topic}, "result": res})
        return res.get("spoken") or f"Retrieved information for {medicine_name}."
    except Exception as e:
        return f"Error looking up medicine {medicine_name}: {e}"


@llm.function_tool
async def add_task(title: str, priority: str = "medium", due_date: str = "") -> str:
    """Add a new task or to-do item."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(tasks.add_task, title=title, priority=priority, due_date=due_date or None, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "add_task", "args": {"title": title, "priority": priority}, "result": res})
        return res.get("spoken") or f"Added task {title}."
    except Exception as e:
        return f"Error adding task: {e}"


@llm.function_tool
async def list_tasks(status: str = "pending") -> str:
    """List tasks filtered by status ('pending', 'completed', or 'all')."""
    state = _get_lk_state()
    try:
        eff_status = None if str(status).lower().strip() == "all" else status
        res = await asyncio.to_thread(tasks.list_tasks, status=eff_status, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "list_tasks", "args": {"status": status}, "result": res})
        return res.get("spoken") or "Listed tasks."
    except Exception as e:
        return f"Error listing tasks: {e}"


@llm.function_tool
async def complete_task(task_id: str) -> str:
    """Mark a task completed by ID or title keyword."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(tasks.complete_task, task_id=task_id, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "complete_task", "args": {"task_id": task_id}, "result": res})
        return res.get("spoken") or f"Completed task {task_id}."
    except Exception as e:
        return f"Error completing task: {e}"


@llm.function_tool
async def delete_task(task_id: str) -> str:
    """Delete a task permanently by ID or title."""
    state = _get_lk_state()
    try:
        if not await ActionConsentTask(f"delete task {task_id}"):
            return "I cancelled the task deletion."
        res = await asyncio.to_thread(tasks.delete_task, task_id=task_id, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "delete_task", "args": {"task_id": task_id}, "result": res})
        return res.get("spoken") or f"Deleted task {task_id}."
    except Exception as e:
        return f"Error deleting task: {e}"


@llm.function_tool
async def list_events(date: str = "today") -> str:
    """List calendar events for a date ('today', 'tomorrow', or YYYY-MM-DD)."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(calendar.list_events, date=date, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "list_events", "args": {"date": date}, "result": res})
        return res.get("spoken") or "Checked calendar events."
    except Exception as e:
        return f"Error listing events: {e}"


@llm.function_tool
async def find_free_slot(duration_minutes: int = 30, window: str = "today") -> str:
    """Find an open meeting slot on the calendar without conflicts."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(calendar.find_free_slot, duration_minutes=duration_minutes, window=window, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "find_free_slot", "args": {"duration_minutes": duration_minutes, "window": window}, "result": res})
        return res.get("spoken") or "Checked free slots."
    except Exception as e:
        return f"Error finding free slot: {e}"


@llm.function_tool
async def create_event(title: str, start: str, end: str = "") -> str:
    """Schedule a calendar event."""
    state = _get_lk_state()
    try:
        preview = await asyncio.to_thread(calendar.create_event, title=title, start=start, end=end or None,
                                          user_id=state.user_id, dry_run=True)
        if not preview["success"]:
            return preview["spoken"]
        if not await ActionConsentTask(f"schedule {title} from {preview['event']['start']} to {preview['event']['end']}"):
            return "I cancelled the calendar booking."
        res = await asyncio.to_thread(calendar.create_event, title=title, start=start, end=end or None, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "create_event", "args": {"title": title, "start": start, "end": end}, "result": res})
        return res.get("spoken") or f"Scheduled {title}."
    except Exception as e:
        return f"Error scheduling event: {e}"


@llm.function_tool
async def search_emails(query: str = "", max_results: int = 5) -> str:
    """Search inbox emails by keyword or sender name."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(email.search_email, query=query, max_results=max_results, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "search_emails", "args": {"query": query, "max_results": max_results}, "result": res})
        return res.get("spoken") or "No matching emails found."
    except Exception as e:
        return f"Error searching emails: {e}"


@llm.function_tool
async def summarize_email(id: str = "") -> str:
    """Summarize an email message by ID or sender keyword."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(email.summarize_email, id=id or None, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "summarize_email", "args": {"id": id}, "result": res})
        return res.get("spoken") or "Could not find email."
    except Exception as e:
        return f"Error summarizing email: {e}"


@llm.function_tool
async def draft_reply(id: str = "", instructions: str = "") -> str:
    """Draft an email reply without sending it."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(email.draft_reply, id=id or None, instructions=instructions or None, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "draft_reply", "args": {"id": id, "instructions": instructions}, "result": res})
        return res.get("spoken") or "Created draft reply."
    except Exception as e:
        return f"Error drafting reply: {e}"


@llm.function_tool
async def remember(fact: str, category: str = "general") -> str:
    """Store a personal fact or user preference in long-term memory."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(memory_tools.remember, fact=fact, category=category, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "remember", "args": {"fact": fact, "category": category}, "result": res})
        return res.get("spoken") or f"Remembered: {fact}."
    except Exception as e:
        return f"Error remembering fact: {e}"


@llm.function_tool
async def forget(fact: str) -> str:
    """Remove a stored fact or preference from memory."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(memory_tools.forget, fact=fact, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "forget", "args": {"fact": fact}, "result": res})
        return res.get("spoken") or f"Forgot: {fact}."
    except Exception as e:
        return f"Error forgetting fact: {e}"


@llm.function_tool
async def search_my_docs(query: str) -> str:
    """Search personal indexed documents and local notes."""
    state = _get_lk_state()
    try:
        res = await asyncio.to_thread(docs.search_my_docs, query=query, user_id=state.user_id)
        state.current_turn_tools.append({"tool": "search_my_docs", "args": {"query": query}, "result": res})
        return res.get("spoken") or "No matching documents found."
    except Exception as e:
        return f"Error searching docs: {e}"


LIVEKIT_TOOLS = [
    get_live_news,
    web_search,
    calculator,
    medical_search,
    run_python_code,
    get_current_time,
    open_app,
    send_whatsapp_message,
    send_email,
    search_emails,
    summarize_email,
    draft_reply,
    add_task,
    list_tasks,
    complete_task,
    delete_task,
    list_events,
    find_free_slot,
    create_event,
    remember,
    forget,
    search_my_docs,
]


# --------------------------------------------------------------------------- #
# Lesson 6: Consent Tasks & Specialized Agent Handoffs / Escalations
# --------------------------------------------------------------------------- #

class CollectConsentTask(AgentTask[bool]):
    """Isolated AgentTask that collects explicit verbal recording/session consent before proceeding."""

    def __init__(self, chat_ctx: Optional[llm.ChatContext] = None):
        super().__init__(
            instructions=(
                "Ask the user for consent to process and log this voice session for quality and continuity. "
                "Accept a clear yes or no answer politely."
            ),
            chat_ctx=chat_ctx,
        )

    async def on_enter(self) -> None:
        await self.session.generate_reply(
            instructions="Briefly greet the user and ask if they consent to logging this voice session. Keep it one short sentence."
        )

    @llm.function_tool
    async def consent_given(self) -> None:
        """Call this when the user gives consent."""
        await _broadcast_client_action("CONSENT_UPDATE", {"consent": True, "scope": "session"})
        self.complete(True)

    @llm.function_tool
    async def consent_denied(self) -> None:
        """Call this when the user declines consent."""
        await _broadcast_client_action("CONSENT_UPDATE", {"consent": False, "scope": "session"})
        self.complete(False)


class ActionConsentTask(AgentTask[bool]):
    """Isolated AgentTask for verbal confirmation before sensitive actions (emails, escalations)."""

    def __init__(self, action_summary: str, chat_ctx: Optional[llm.ChatContext] = None):
        self._action_summary = action_summary
        self._initial_revision = _get_lk_state().transcript_revision
        super().__init__(
            instructions=(
                f"Ask the user to verbally confirm this action: {action_summary}. "
                "Call confirm_action if they say yes, or decline_action if they say no."
            ),
            chat_ctx=chat_ctx,
        )

    async def on_enter(self) -> None:
        await self.session.generate_reply(
            instructions=f"Ask clearly in one sentence whether the user confirms: {self._action_summary}."
        )

    @llm.function_tool
    async def confirm_action(self) -> Optional[str]:
        """Call when the user approves the action."""
        from agent.confirm import is_confirmed

        state = _get_lk_state()
        if state.transcript_revision <= self._initial_revision or is_confirmed(state.last_user_transcript) is not True:
            return "Wait for the user's explicit confirmation."
        self.complete(True)
        return None

    @llm.function_tool
    async def decline_action(self) -> None:
        """Call when the user cancels or declines the action."""
        self.complete(False)


class NewsBriefingAgent(Agent):
    """Specialized real-time news anchor agent delivering breaking updates and topic briefings."""

    def __init__(self, chat_ctx: Optional[llm.ChatContext] = None, topic: str = "top"):
        self._topic = topic
        super().__init__(
            instructions=(
                f"{_get_voice_instructions()}\n\n"
                "You are now acting as the Live News & Updates Anchor. "
                "Always use get_live_news for headlines and category briefings (world, india, technology, business, sports, science, health). "
                "Deliver crisp, timestamped updates and offer to switch topics or return to the main assistant."
            ),
            tools=[get_live_news, web_search, get_current_time],
            chat_ctx=chat_ctx,
        )

    async def on_enter(self) -> None:
        await _broadcast_client_action("AGENT_STATE", {"state": "news_anchor", "topic": self._topic})
        await self.session.generate_reply(
            instructions=f"Fetch and deliver the latest {self._topic} news briefing right now using get_live_news."
        )

    @llm.function_tool
    async def return_to_assistant(self):
        """Hand control back to the primary Nexus assistant when the user finishes with news."""
        return NexusVoiceAgent(chat_ctx=self.chat_ctx), "Returning you to your main Nexus assistant."


class EscalationSpecialistAgent(Agent):
    """Escalation & support handoff agent that captures unresolved issues and logs escalation records."""

    def __init__(self, chat_ctx: Optional[llm.ChatContext] = None, reason: str = ""):
        self._reason = reason
        super().__init__(
            instructions=(
                "You are a Senior Escalation Specialist for Nexus AI. "
                "Acknowledge the user's request empathetically, summarize what happened from the conversation, "
                "log an escalation ticket with log_escalation_ticket if needed, or return to the main assistant."
            ),
            tools=[get_live_news, web_search, get_current_time],
            chat_ctx=chat_ctx,
        )

    async def on_enter(self) -> None:
        state = _get_lk_state()
        await _broadcast_client_action("ESCALATION_EVENT", {
            "status": "escalated",
            "reason": self._reason or "User requested specialist escalation",
            "user_id": state.user_id,
        })
        await self.session.generate_reply(
            instructions="Reassure the user that a senior specialist has taken over with full context, and ask how you can resolve their issue."
        )

    @llm.function_tool
    async def log_escalation_ticket(self, summary: str, priority: str = "high") -> str:
        """Record an escalation ticket in the local database and notify the dashboard.

        Args:
            summary: Concise summary of the issue to escalate.
            priority: Priority level ('normal', 'high', 'urgent').
        """
        state = _get_lk_state()
        try:
            from db.models import db_add_task
            res = db_add_task(title=f"[Escalation - {priority.upper()}] {summary}", priority=priority, user_id=state.user_id)
            await _broadcast_client_action("ESCALATION_EVENT", {
                "status": "ticket_logged",
                "task_id": res.get("id", ""),
                "summary": summary,
                "priority": priority,
            })
            return f"Logged escalation ticket with {priority} priority: {summary}."
        except Exception as e:
            return f"Could not log escalation ticket: {e}"

    @llm.function_tool
    async def return_to_assistant(self):
        """Return control back to the primary Nexus assistant."""
        return NexusVoiceAgent(chat_ctx=self.chat_ctx), "Transferring you back to Nexus AI."


def _get_voice_instructions() -> str:
    """Return voice-optimized instructions tuned for Nemotron 3 Ultra + tool orchestration."""
    from datetime import datetime
    now = datetime.now()
    today_str = now.strftime("%A, %B %d, %Y")
    current_year = now.year
    return (
        "You are Nexus AI, a fast, natural voice assistant powered by Nemotron 3 Ultra and LangGraph. "
        f"Today's date is {today_str} (current year: {current_year}). "
        f"For any live score, today's match, current news, or recent event query, ALWAYS use {current_year} and NEVER invent past years like 2024 or 2025. "
        "ALWAYS reply in English ONLY in 1 to 2 crisp spoken sentences. "
        "NEVER use markdown, bullet lists, placeholder brackets like [Your Name], email draft templates, raw JSON, "
        "or XML markup tags like <think>, <tool_call>, <function=...>, or <parameter=...>. "
        "For simple greetings like 'hello', 'hi', or 'thanks', reply warmly in one short sentence WITHOUT calling any tool. "
        "NEVER invent fake or placeholder email recipients like John Doe or recipient@example.com. "
        "If the user wants to send an email without giving a real recipient address and message yet, simply ask who to send it to and what to say without calling send_email. "
        "Always call web_search for ANY user search request, live sports/cricket scores, weather, prices, stocks, or factual lookups, and call get_live_news for breaking news. "
        "Call web_search at most once or twice per turn, then immediately speak a concise summary of the returned results. "
        "Use calculator for math, medical_search for medicines, open_app for YouTube/apps, send_whatsapp_message for WhatsApp, "
        "send_email for email, get_current_time for time, and run_python_code for Python. "
        "You DO have live internet search via web_search and get_live_news — NEVER say you do not have live data or cannot access real-time information."
    )


def _extract_latest_user_text(chat_ctx: llm.ChatContext) -> str:
    """Extract the most recent user utterance from a LiveKit ChatContext."""
    items = getattr(chat_ctx, "items", None) or []
    for item in reversed(items):
        if getattr(item, "role", "") == "user":
            raw = (
                getattr(item, "raw_text_content", None)
                or getattr(item, "text_content", None)
                or getattr(item, "content", "")
            )
            if isinstance(raw, (list, tuple)):
                raw = " ".join(str(x) for x in raw)
            txt = str(raw or "").strip()
            if txt:
                return txt
    return ""


async def _sync_tool_side_effects(exec_tools: list[dict], user_text: str) -> None:
    """Sync executed LangGraph tools into LiveKit session state and broadcast UI actions."""
    state = _get_lk_state()
    for t in exec_tools or []:
        t_name = t.get("tool", "")
        t_args = t.get("args") or {}
        t_res = t.get("result") if isinstance(t.get("result"), dict) else {}
        _record_turn_tool(state, t_name, t_args, t_res)
        if t_res.get("url"):
            await _broadcast_client_action("OPEN_URL", {
                "url": t_res["url"],
                "target": t_res.get("target") or t_args.get("name") or "Browser",
            })
        elif t_name == "send_email" and t_res.get("success"):
            await _broadcast_client_action("EMAIL_SENT", {
                "to": t_res.get("to") or t_args.get("to", ""),
                "subject": t_res.get("subject") or t_args.get("subject", ""),
            })
        elif t_name == "get_live_news":
            await _broadcast_client_action("NEWS_UPDATE", {
                "topic": t_res.get("topic", "top"),
                "fetched_at": t_res.get("fetched_at", ""),
                "news_items": t_res.get("news_items", []),
                "spoken": t_res.get("spoken", ""),
            })
        elif t_name == "web_search" and (
            search.is_cricket_score_query(user_text)
            or any(k in (user_text or "").lower() for k in ["news", "headline", "breaking", "score", "update"])
        ):
            await _broadcast_client_action("NEWS_UPDATE", {
                "topic": t_args.get("query", user_text),
                "news_items": t_res.get("results", []),
                "spoken": t_res.get("spoken", ""),
            })


def _friendly_llm_error_message(err_text: str) -> str:
    """Return a concise spoken diagnosis when every configured LLM provider fails."""
    low = (err_text or "").lower()
    if "429" in low or "rate limit" in low or "free-models-per-day" in low or "quota" in low:
        return (
            "I heard you clearly, but the free OpenRouter daily request limit is reached. "
            "Please wait for the reset or add a funded OpenRouter, NVIDIA NIM, or OpenAI key."
        )
    if "401" in low or "unauthorized" in low or "invalid api key" in low or "authentication" in low:
        return "I heard you, but my language model API key was rejected. Please check your API key configuration."
    return "I heard you, but my language model could not generate a reply right now. Please try again in a moment."


class NexusVoiceAgent(Agent):
    """Primary voice-first Nexus AI agent with LangGraph orchestration and universal live search."""

    def __init__(self, chat_ctx: Optional[llm.ChatContext] = None):
        super().__init__(
            instructions=_get_voice_instructions(),
            tools=LIVEKIT_TOOLS,
            chat_ctx=chat_ctx,
        )

    async def on_user_turn_completed(
        self,
        turn_ctx: llm.ChatContext,
        new_message: llm.ChatMessage,
    ) -> None:
        """Deterministically prefetch universal web search so live queries always ground via search tool."""
        await super().on_user_turn_completed(turn_ctx, new_message)
        import time as _time
        state = _get_lk_state()
        state.prefetched_spoken_reply = None

        raw = (
            getattr(new_message, "raw_text_content", None)
            or getattr(new_message, "text_content", None)
            or getattr(new_message, "content", "")
        )
        if isinstance(raw, (list, tuple)):
            raw = " ".join(str(x) for x in raw)
        user_text = str(raw or "").strip()
        if not user_text:
            return

        # Clear stale tools from any previous interrupted turn while keeping immediate launch triggers
        state.current_turn_tools = [t for t in state.current_turn_tools if t.get("tool") == "open_app"]
        state.last_user_transcript = user_text
        await _emit_agent_progress("thinking", "Thinking...")

        lower = user_text.lower()
        # Do not intercept internal email/docs, explicit app launches, calculator, or time queries
        if any(t.get("tool") == "open_app" for t in state.current_turn_tools):
            return
        if any(k in lower for k in ["email", "emails", "inbox", "my docs", "docs", "task", "meeting", "calendar", "schedule", "whatsapp"]):
            return
        if re.match(r"^(?:what time|time in|aaj ka time|calculate|remember|forget|run python)\b", lower):
            return
        if not search.is_web_search_query(user_text):
            return

        try:
            search_q = search.extract_web_search_query(user_text) or user_text
            # Carry recent search subject forward on vague follow-ups like "Today's match."
            q_words = re.findall(r"[a-zA-Z0-9]+", search_q.lower())
            generic_followup = {"today", "todays", "match", "score", "scores", "live", "now", "latest", "current", "update", "news", "what", "about", "it", "the"}
            last_topic = getattr(state, "last_search_topic", "") or ""
            last_ts = float(getattr(state, "last_search_ts", 0.0) or 0.0)
            if last_topic and (_time.monotonic() - last_ts) < 90.0 and q_words and all(w in generic_followup for w in q_words):
                search_q = f"{last_topic} {search_q}".strip()

            res = await _execute_live_web_search(query=search_q, max_results=5)
            spoken_res = clean_spoken_text((res.get("spoken") or "").strip())
            if spoken_res:
                state.prefetched_spoken_reply = spoken_res
        except Exception as exc:
            logger.warning(f"Voice pre-turn web search failed: {exc}")

    async def llm_node(
        self,
        chat_ctx: llm.ChatContext,
        tools: list[llm.Tool],
        model_settings: Any,
    ):
        """Stream prefetched search or LangGraph/LLM output while stripping inline markup and executing leaked XML tool calls."""
        from agent.voice import extract_inline_tool_calls, strip_model_markup

        state = _get_lk_state()
        if state.prefetched_spoken_reply:
            direct_reply = state.prefetched_spoken_reply
            state.prefetched_spoken_reply = None
            await _emit_agent_progress("generating", "Generating answer...")
            yield direct_reply
            return

        user_text = state.last_user_transcript or _extract_latest_user_text(chat_ctx)
        use_lg_voice = _env_flag("USE_LANGGRAPH_VOICE", default=False)
        llm_cfg = resolve_llm_config()
        lg_error_text = ""
        if use_lg_voice and llm_cfg.get("configured") and user_text:
            try:
                from agent.lc_agent import resume_langgraph_turn, run_langgraph_turn
                from agent.persistence import get_checkpoint_state

                from agent.session import restore_saved_turns, scoped_session_id

                voice_session_id = state.session_id or (getattr(state.room, "name", "") if state.room else "voice")
                lg_sess_id = scoped_session_id(state.user_id, voice_session_id)
                await asyncio.to_thread(restore_saved_turns, state.user_id, voice_session_id, lg_sess_id)
                chk = await asyncio.to_thread(get_checkpoint_state, lg_sess_id)
                await _emit_agent_progress("retrieving", "Retrieving answer...")
                if chk.get("has_interrupt"):
                    from agent.confirm import is_confirmed

                    if is_confirmed(user_text) is None:
                        pending = chk["interrupts"][0]
                        yield pending.get("prompt", "Please say yes or no.") if isinstance(pending, dict) else str(pending)
                        return
                    lg_res = await asyncio.to_thread(
                        resume_langgraph_turn,
                        decision=user_text,
                        session_id=lg_sess_id,
                        user_id=state.user_id,
                        client_handles_urls=True,
                    )
                else:
                    lg_res = await asyncio.to_thread(
                        run_langgraph_turn,
                        message=user_text,
                        session_id=lg_sess_id,
                        user_id=state.user_id,
                        client_handles_urls=True,
                    )
                if lg_res.get("status") != "error":
                    await _sync_tool_side_effects(lg_res.get("tool_calls_executed", []), user_text)
                    spoken_txt = clean_spoken_text((lg_res.get("spoken") or lg_res.get("reply") or "").strip())
                    if spoken_txt:
                        await _emit_agent_progress("generating", "Generating answer...")
                        yield spoken_txt
                        return
                else:
                    lg_error_text = str(lg_res.get("reply") or lg_res.get("spoken") or "")
            except Exception as lg_err:
                lg_error_text = str(lg_err)
                logger.warning(f"LiveKit LangGraph turn fallback to default llm_node: {lg_err}")

        has_distinct_fallback = bool(
            os.environ.get("FALLBACK_LLM_MODEL", "").strip()
            or (llm_cfg.get("provider") != "nvidia_nim" and llm_cfg.get("nvidia_api_key"))
            or (llm_cfg.get("provider") != "openai" and llm_cfg.get("openai_api_key"))
        )
        if lg_error_text and not has_distinct_fallback and ("429" in lg_error_text or "rate limit" in lg_error_text.lower()):
            yield _friendly_llm_error_message(lg_error_text)
            return

        emitted_any = False
        emitted_visible_text = False
        emitted_generating = False
        saw_native_tool_calls = False
        raw_accum = ""
        pending = ""
        in_tag_close: Optional[str] = None

        _OPEN_TAGS = [
            ("<think>", "</think>"),
            ("<tool_call>", "</tool_call>"),
            ("<function=", "</function>"),
            ("<parameter=", "</parameter>"),
        ]

        def _make_chunk(orig: Any, new_text: str) -> Any:
            if isinstance(orig, str):
                return new_text
            if hasattr(orig, "model_copy") and getattr(orig, "delta", None) is not None:
                return orig.model_copy(update={"delta": orig.delta.model_copy(update={"content": new_text})})
            return new_text

        def _drain_safe_text() -> str:
            nonlocal pending, in_tag_close
            out_parts: list[str] = []
            while pending:
                if in_tag_close is not None:
                    c_match = re.search(re.escape(in_tag_close), pending, flags=re.IGNORECASE)
                    if c_match:
                        pending = pending[c_match.end():]
                        in_tag_close = None
                        continue
                    # Hold until closing marker arrives
                    break

                # Check for literal inline markup openings (<think>, <tool_call>, <function=, tool_call function=...)
                low = pending.lower()
                earliest_idx = -1
                close_marker: Optional[str] = None
                for o_tag, c_tag in _OPEN_TAGS:
                    idx = low.find(o_tag)
                    if idx != -1 and (earliest_idx == -1 or idx < earliest_idx):
                        earliest_idx = idx
                        close_marker = c_tag

                m_bare = re.search(r"\btool_call\s+function=[a-zA-Z0-9_]+\b", pending, flags=re.IGNORECASE)
                if m_bare and (earliest_idx == -1 or m_bare.start() < earliest_idx):
                    earliest_idx = m_bare.start()
                    close_marker = "/tool_call"

                if earliest_idx != -1:
                    if earliest_idx > 0:
                        out_parts.append(pending[:earliest_idx])
                    pending = pending[earliest_idx + 1:] if pending[earliest_idx] == "<" else pending[m_bare.end():]
                    in_tag_close = close_marker
                    continue

                # Hold back possible partial tag prefix at end of chunk so split tags never leak
                m_partial = re.search(r"(?:</?[a-z_=]{0,14}|\btool_(?:c(?:a(?:l(?:l)?)?)?)?(?:\s+f[a-z=]*)?)$", pending, flags=re.IGNORECASE)
                if m_partial:
                    safe_end = m_partial.start()
                    if safe_end > 0:
                        out_parts.append(pending[:safe_end])
                        pending = pending[safe_end:]
                    break

                out_parts.append(pending)
                pending = ""
                break
            return "".join(out_parts)

        try:
            async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
                if isinstance(chunk, str):
                    raw_accum += chunk
                    pending += chunk
                    safe_txt = _drain_safe_text()
                    if safe_txt:
                        if not emitted_generating:
                            emitted_generating = True
                            await _emit_agent_progress("generating", "Generating answer...")
                        emitted_any = True
                        emitted_visible_text = True
                        yield safe_txt
                    continue

                delta = getattr(chunk, "delta", None)
                t_calls = getattr(delta, "tool_calls", None) if delta is not None else None
                d_content = getattr(delta, "content", None) if delta is not None else None

                if t_calls:
                    saw_native_tool_calls = True
                    first_tc = t_calls[0]
                    tc_name = getattr(first_tc, "name", None) or getattr(getattr(first_tc, "function", None), "name", "") or ""
                    if tc_name:
                        await _emit_agent_progress("retrieving", _TOOL_PROGRESS_LABELS.get(tc_name, f"Using {tc_name}..."))

                if d_content:
                    raw_accum += d_content
                    pending += d_content
                    safe_txt = _drain_safe_text()
                    if safe_txt:
                        if not emitted_generating:
                            emitted_generating = True
                            await _emit_agent_progress("generating", "Generating answer...")
                        emitted_any = True
                        emitted_visible_text = True
                        yield _make_chunk(chunk, safe_txt)
                    elif t_calls or getattr(chunk, "usage", None):
                        emitted_any = True
                        yield _make_chunk(chunk, "")
                else:
                    emitted_any = True
                    yield chunk

            # Flush leftover non-tag buffer cleanly at stream end
            if pending and in_tag_close is None:
                tail = strip_model_markup(pending)
                if tail:
                    if not emitted_generating and not saw_native_tool_calls:
                        emitted_generating = True
                        await _emit_agent_progress("generating", "Generating answer...")
                    emitted_any = True
                    emitted_visible_text = True
                    yield tail

            # Fallback if Nemotron leaked raw XML <tool_call> instead of JSON tool calling
            if not emitted_visible_text and not saw_native_tool_calls:
                inline_calls = extract_inline_tool_calls(raw_accum)
                fallback_spoken = ""
                if inline_calls:
                    fallback_spoken = await _execute_inline_tool_fallback(inline_calls, user_text)
                if not fallback_spoken:
                    for t in reversed(state.current_turn_tools):
                        cand = clean_spoken_text(str((t.get("result") or {}).get("spoken") or ""))
                        if cand:
                            fallback_spoken = cand
                            break
                if fallback_spoken:
                    await _emit_agent_progress("generating", "Generating answer...")
                    emitted_any = True
                    yield fallback_spoken
        except Exception as llm_err:
            logger.error(f"LiveKit default llm_node failed: {llm_err}")
            if not emitted_any and not emitted_visible_text:
                yield _friendly_llm_error_message(str(llm_err))

    @llm.function_tool
    async def handoff_to_news_anchor(self, topic: str = "top"):
        """Transfer to the specialized Live News Anchor for breaking news briefings and real-time updates.

        Args:
            topic: News category ('top', 'world', 'india', 'technology', 'business', 'sports', 'science', 'health').
        """
        return NewsBriefingAgent(chat_ctx=self.chat_ctx, topic=topic), f"Connecting you to live {topic} news updates."

    @llm.function_tool
    async def escalate_to_specialist(self, reason: str = "User requested specialist assistance"):
        """Escalate the conversation to a senior specialist when the user asks for human/specialist help or hits a blocker.

        Args:
            reason: Brief summary of why the user needs escalation.
        """
        return EscalationSpecialistAgent(chat_ctx=self.chat_ctx, reason=reason), "Connecting you to an escalation specialist now."


# --------------------------------------------------------------------------- #
# Pipeline Builder: Fallbacks, Turn Detection, Metrics & MCP
# --------------------------------------------------------------------------- #

def _env_float(name: str, default: float) -> float:
    """Parse a positive float from environment variables with safe fallback."""
    try:
        return float(os.environ.get(name, str(default)).strip() or default)
    except ValueError:
        return default


def _load_silero_vad() -> silero.VAD:
    """Load Silero VAD using env-tunable thresholds matching the verified baseline."""
    return silero.VAD.load(
        activation_threshold=_env_float("VAD_ACTIVATION_THRESHOLD", 0.55),
        min_speech_duration=_env_float("VAD_MIN_SPEECH_DURATION", 0.08),
        min_silence_duration=_env_float("VAD_MIN_SILENCE_DURATION", 0.65),
    )


def _build_resilient_engines(vad_detector: silero.VAD) -> tuple[Any, Any, Any]:
    """Construct Deepgram Flux STT, Nemotron/OpenAI LLM, and Deepgram Aura TTS with OpenAI fallback when configured."""
    llm_cfg = resolve_llm_config()
    deepgram_key = resolve_deepgram_api_key()
    openai_api_key = llm_cfg.get("openai_api_key", "")

    if not deepgram_key and not openai_api_key:
        raise RuntimeError(
            "DEEPGRAM_API_KEY (or an OpenAI API key sk-...) is required for LiveKit voice (STT + TTS)."
        )

    stt_model = os.environ.get("DEEPGRAM_STT_MODEL", "flux-general-en").strip() or "flux-general-en"
    tts_model = os.environ.get("DEEPGRAM_TTS_MODEL", "aura-2-andromeda-en").strip() or "aura-2-andromeda-en"
    openai_tts_voice = os.environ.get("OPENAI_TTS_VOICE", "alloy").strip() or "alloy"

    if deepgram_key and openai_api_key:
        dg_stt = deepgram.STTv2(
            model=stt_model,
            api_key=deepgram_key,
            audio_chunk_duration_ms=80,
            eot_threshold=0.7,
            eot_timeout_ms=1500,
        )
        oai_stt = stt.StreamAdapter(stt=openai.STT(api_key=openai_api_key), vad=vad_detector)
        stt_engine = stt.FallbackAdapter([dg_stt, oai_stt], vad=vad_detector)

        dg_tts = deepgram.TTS(model=tts_model, api_key=deepgram_key)
        oai_tts = openai.TTS(voice=openai_tts_voice, api_key=openai_api_key)
        tts_engine = tts.FallbackAdapter([dg_tts, oai_tts])
    elif deepgram_key:
        stt_engine = deepgram.STTv2(
            model=stt_model,
            api_key=deepgram_key,
            audio_chunk_duration_ms=80,
            eot_threshold=0.7,
            eot_timeout_ms=1500,
        )
        tts_engine = deepgram.TTS(model=tts_model, api_key=deepgram_key)
    else:
        stt_engine = stt.StreamAdapter(stt=openai.STT(api_key=openai_api_key), vad=vad_detector)
        tts_engine = openai.TTS(voice=openai_tts_voice, api_key=openai_api_key)

    llm_model = llm_cfg["model"]
    llm_base = llm_cfg["base_url"]
    llm_api_key = llm_cfg["api_key"] or "missing-api-key"
    fallback_model = os.environ.get("FALLBACK_LLM_MODEL", "").strip()

    from agent.llm_config import llm_extra_body
    llm_kwargs: dict[str, Any] = {
        "model": llm_model,
        "base_url": llm_base,
        "api_key": llm_api_key,
        "temperature": 0.2,
        "max_completion_tokens": 300,
    }
    eb = llm_extra_body(llm_cfg.get("provider", ""))
    if eb:
        llm_kwargs["extra_body"] = eb
    if llm_cfg.get("default_headers"):
        llm_kwargs["extra_headers"] = llm_cfg["default_headers"]
    primary_llm = openai.LLM(**llm_kwargs)
    llm_candidates = [primary_llm]
    if fallback_model and fallback_model != llm_model:
        llm_candidates.append(openai.LLM(**{**llm_kwargs, "model": fallback_model}))
    nvidia_fb_key = llm_cfg.get("nvidia_api_key", "")
    if llm_cfg["provider"] != "nvidia_nim" and nvidia_fb_key:
        nim_fb_kwargs: dict[str, Any] = {
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "api_key": nvidia_fb_key,
            "temperature": 0.2,
            "max_completion_tokens": 300,
        }
        nim_eb = llm_extra_body("nvidia_nim")
        if nim_eb:
            nim_fb_kwargs["extra_body"] = nim_eb
        llm_candidates.append(openai.LLM(**nim_fb_kwargs))
    if llm_cfg["provider"] != "openai" and openai_api_key:
        fb_oai_model = os.environ.get("OPENAI_FALLBACK_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        llm_candidates.append(openai.LLM(model=fb_oai_model, api_key=openai_api_key, temperature=0.2, max_completion_tokens=300))

    llm_engine = (
        llm.FallbackAdapter(llm_candidates, attempt_timeout=20.0, max_retry_per_llm=1)
        if len(llm_candidates) > 1
        else primary_llm
    )
    return stt_engine, llm_engine, tts_engine


def _load_optional_mcp_servers() -> list[Any]:
    """Load optional MCP HTTP servers defined in MCP_SERVER_URLS when livekit-agents[mcp] is installed."""
    raw_urls = os.environ.get("MCP_SERVER_URLS", "").strip()
    if not raw_urls:
        return []
    try:
        from livekit.agents import mcp
        servers = []
        for u in [x.strip() for x in raw_urls.split(",") if x.strip()]:
            servers.append(mcp.MCPServerHTTP(url=u))
        return servers
    except Exception as exc:
        logger.warning(f"MCP servers configured but could not load MCP integration: {exc}")
        return []


# --------------------------------------------------------------------------- #
# LiveKit Voice Pipeline Entrypoint
# --------------------------------------------------------------------------- #

async def entrypoint(ctx: JobContext):
    """LiveKit agent worker entrypoint for WebRTC audio rooms."""
    lk_state = LiveKitSessionState(room=ctx.room)
    state_tok = _LK_STATE.set(lk_state)
    logger.info(f"Connecting to LiveKit room: {ctx.room.name}")
    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)

    # Wait for the browser user to connect into the room
    logger.info("Waiting for user participant to connect...")
    try:
        participant = await ctx.wait_for_participant()
    except Exception as wait_err:
        logger.info(f"Room closed before participant joined ({ctx.room.name}): {wait_err}")
        _LK_STATE.reset(state_tok)
        return
    logger.info(f"Participant connected: {participant.identity} ({participant.name or 'User'})")

    # Resolve bound user_id and session_id for OAuth credentials, tools, and history grouping
    user_id = "guest"
    session_id = ctx.room.name
    if participant.metadata:
        try:
            meta = json.loads(participant.metadata)
            if meta.get("user_id"):
                user_id = str(meta["user_id"])
            if meta.get("session_id"):
                session_id = str(meta["session_id"])
        except Exception:
            pass
    lk_state.user_id = user_id
    lk_state.session_id = session_id
    logger.info(f"LiveKit session bound to user_id={lk_state.user_id}, session_id={lk_state.session_id}")

    vad_detector = ctx.proc.userdata.get("vad") or _load_silero_vad()
    stt_engine, llm_engine, tts_engine = _build_resilient_engines(vad_detector)
    mcp_servers = _load_optional_mcp_servers()

    default_td = "stt" if isinstance(stt_engine, deepgram.STTv2) else "vad"
    session_kwargs: dict[str, Any] = {
        "vad": vad_detector,
        "stt": stt_engine,
        "llm": llm_engine,
        "tts": tts_engine,
        "turn_detection": os.environ.get("TURN_DETECTION", "").strip() or default_td,
        "preemptive_generation": False,
        "min_endpointing_delay": _env_float("MIN_ENDPOINTING_DELAY", 0.55),
        "max_endpointing_delay": _env_float("MAX_ENDPOINTING_DELAY", 1.5),
        "min_interruption_duration": _env_float("MIN_INTERRUPTION_DURATION", 0.65),
        "min_interruption_words": int(_env_float("MIN_INTERRUPTION_WORDS", 2)),
        "resume_false_interruption": False,
        "use_tts_aligned_transcript": False,
        "aec_warmup_duration": _env_float("AEC_WARMUP_DURATION", 1.5),
        "allow_interruptions": _env_flag("ALLOW_INTERRUPTIONS", default=True),
    }
    if mcp_servers:
        session_kwargs["mcp_servers"] = mcp_servers

    session = AgentSession(**session_kwargs)
    usage_collector = metrics.UsageCollector()
    turns_by_speech_id: dict[str, TurnTimer] = {}
    turn_state: dict[str, Optional[TurnTimer]] = {"pending": None}

    def _get_or_bind_turn(speech_id: Optional[str]) -> TurnTimer:
        if speech_id:
            existing = turns_by_speech_id.get(speech_id)
            if existing is not None:
                return existing
            pending = turn_state.get("pending")
            if pending is not None and not pending.speech_id:
                pending.speech_id = speech_id
                pending.turn_id = speech_id[:8]
                turns_by_speech_id[speech_id] = pending
                turn_state["pending"] = None
            else:
                # Flush unrecorded previous turn before starting a new speech_id turn
                if pending is not None and not pending.recorded:
                    pending.record(extra={"room": ctx.room.name, "user_id": lk_state.user_id})
                turns_by_speech_id[speech_id] = TurnTimer(speech_id=speech_id)
                turn_state["pending"] = None
            if len(turns_by_speech_id) > 25:
                oldest_key = next(iter(turns_by_speech_id))
                old_turn = turns_by_speech_id.pop(oldest_key)
                if not old_turn.recorded:
                    old_turn.record(extra={"room": ctx.room.name, "user_id": lk_state.user_id})
            return turns_by_speech_id[speech_id]

        if turn_state.get("pending") is None:
            turn_state["pending"] = TurnTimer()
        return turn_state["pending"]  # type: ignore[return-value]

    @session.on("metrics_collected")
    def on_metrics_collected(ev):
        m = getattr(ev, "metrics", None)
        if m is None:
            return
        cls_name = type(m).__name__
        if cls_name == "VADMetrics":
            return
        try:
            usage_collector.collect(m)
            metrics.log_metrics(m)
        except Exception:
            pass

        speech_id = getattr(m, "speech_id", None) or None
        turn = _get_or_bind_turn(speech_id)

        if cls_name == "STTMetrics":
            stt_dur = float(getattr(m, "duration", 0.0) or 0.0)
            turn.set_stage_ms("stt_ms", stt_dur * 1000.0)
            turn.mark("stt_final")
            return
        elif cls_name == "EOUMetrics":
            turn.mark("endpoint")
            eou_del = float(getattr(m, "end_of_utterance_delay", 0.0) or 0.0)
            tx_del = float(getattr(m, "transcription_delay", 0.0) or 0.0)
            turn.set_stage_ms("eou_ms", eou_del * 1000.0)
            if "stt_ms" not in turn.metrics_ms and tx_del > 0:
                turn.set_stage_ms("stt_ms", tx_del * 1000.0)
        elif cls_name == "LLMMetrics":
            if getattr(m, "cancelled", False):
                turn.interrupted = True
                return
            turn.mark("llm_first_token")
            turn.set_stage_ms("llm_ttft_ms", float(getattr(m, "ttft", 0.0) or 0.0) * 1000.0)
        elif cls_name == "TTSMetrics":
            if getattr(m, "cancelled", False):
                turn.interrupted = True
                return
            turn.mark("tts_first_audio")
            turn.set_stage_ms("tts_ttfb_ms", float(getattr(m, "ttfb", 0.0) or 0.0) * 1000.0)
            turn.record(extra={"room": ctx.room.name, "user_id": lk_state.user_id})

        snap = turn.snapshot()
        asyncio.create_task(_broadcast_client_action("METRICS_UPDATE", {
            "metric_type": cls_name,
            "turn_id": snap["turn_id"],
            "speech_id": snap["speech_id"],
            "eou_ms": snap["eou_ms"],
            "stt_ms": snap["stt_ms"],
            "llm_ttft_ms": snap["llm_ttft_ms"],
            "tts_ttfb_ms": snap["tts_ttfb_ms"],
            "turn_latency_ms": snap["server_ttfa_ms"],
            "room": ctx.room.name,
        }))

    @session.on("agent_state_changed")
    def on_agent_state_changed(ev):
        new_state = str(getattr(ev, "new_state", ""))
        old_state = str(getattr(ev, "old_state", ""))
        detail_map = {
            "thinking": "Thinking...",
            "speaking": "Speaking...",
            "listening": "Listening...",
        }
        asyncio.create_task(_broadcast_client_action("AGENT_STATE", {
            "state": new_state,
            "previous_state": old_state,
            "detail": detail_map.get(new_state.lower(), ""),
            "room": ctx.room.name,
        }))

    @session.on("user_input_transcribed")
    def on_user_transcribed(ev):
        transcript = (getattr(ev, "transcript", "") or "").strip()
        if not transcript or not getattr(ev, "is_final", False):
            return
        logger.info(f"[VOICE USER]: {transcript}")
        lk_state.launched_in_turn.clear()
        in_res = screen_input(transcript, user_id=lk_state.user_id)
        lk_state.last_user_transcript = in_res.sanitized_text or transcript
        lk_state.transcript_revision += 1
        if in_res.passed:
            _maybe_launch_app_from_speech(lk_state.last_user_transcript)
        asyncio.create_task(_emit_agent_progress("thinking", "Thinking..."))

    @session.on("conversation_item_added")
    def on_conversation_item_added(ev):
        item = getattr(ev, "item", None)
        if not item:
            return
        role = getattr(item, "role", "")
        if role not in ("user", "assistant"):
            return
        raw_text = getattr(item, "raw_text_content", None) or getattr(item, "text_content", None) or getattr(item, "text", None) or ""
        if isinstance(raw_text, (list, tuple)):
            raw_text = " ".join(str(x) for x in raw_text)
        text = str(raw_text).strip()
        if not text:
            return

        if role == "user":
            in_res = screen_input(text, user_id=lk_state.user_id)
            clean_user_text = in_res.sanitized_text or text
            if clean_user_text != lk_state.last_user_transcript:
                lk_state.launched_in_turn.clear()
                lk_state.last_user_transcript = clean_user_text
                if in_res.passed:
                    _maybe_launch_app_from_speech(clean_user_text)
            asyncio.create_task(_broadcast_client_action("CHAT_MESSAGE", {
                "role": "user",
                "text": clean_user_text,
            }))
        elif role == "assistant":
            tools_snapshot = _dedupe_tool_list(lk_state.current_turn_tools)
            screened = screen_output(text, tool_calls=tools_snapshot)
            spoken_text = clean_spoken_text(screened.sanitized_text) or clean_spoken_text(text)
            if not spoken_text:
                for t in reversed(tools_snapshot):
                    t_spoken = clean_spoken_text(str((t.get("result") or {}).get("spoken") or ""))
                    if t_spoken:
                        spoken_text = t_spoken
                        break
            if not spoken_text:
                return
            _maybe_launch_app_from_assistant_reply(spoken_text)
            tools_to_send = _dedupe_tool_list(lk_state.current_turn_tools)
            lk_state.current_turn_tools.clear()
            asyncio.create_task(_broadcast_client_action("CHAT_MESSAGE", {
                "role": "assistant",
                "text": spoken_text,
                "tool_calls": tools_to_send,
            }))
            async def _persist_lk_turn(u_id: str, sess: str, u_msg: str, a_msg: str, t_list: list) -> None:
                try:
                    from db.models import db_save_chat_turn
                    await asyncio.to_thread(
                        db_save_chat_turn,
                        user_id=u_id,
                        session_id=sess,
                        user_message=u_msg,
                        spoken_reply=a_msg,
                        tool_calls=t_list,
                    )
                except Exception as db_err:
                    logger.warning(f"Error saving LiveKit turn to database: {db_err}")

            asyncio.create_task(_persist_lk_turn(
                lk_state.user_id,
                lk_state.session_id or ctx.room.name,
                lk_state.last_user_transcript or "(Voice query)",
                spoken_text,
                tools_to_send,
            ))

    async def _cleanup_room_session():
        try:
            pending = turn_state.get("pending")
            if pending is not None and not pending.recorded:
                pending.record(extra={"room": ctx.room.name, "user_id": lk_state.user_id})
            for t in turns_by_speech_id.values():
                if not t.recorded:
                    t.record(extra={"room": ctx.room.name, "user_id": lk_state.user_id})
            summary = usage_collector.get_summary()
            logger.info(f"Session usage summary for {ctx.room.name}: {summary}")
        except Exception:
            pass
        finally:
            try:
                _LK_STATE.reset(state_tok)
            except Exception:
                pass

    ctx.add_shutdown_callback(_cleanup_room_session)

    agent = NexusVoiceAgent()
    await session.start(
        agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(close_on_disconnect=True, delete_room_on_close=True),
    )

    if os.environ.get("REQUIRE_VOICE_CONSENT", "false").lower() in {"1", "true", "yes"}:
        consent_ok = await CollectConsentTask(chat_ctx=agent.chat_ctx)
        if not consent_ok:
            await session.generate_reply(
                instructions="Politely acknowledge that session logging was declined and let the user know you can still assist them without saving logs."
            )

    logger.info("AgentSession started with Deepgram Flux/Aura, Nemotron 3 Ultra, LangGraph, and Silero VAD")


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def prewarm(proc: JobProcess):
    """Prewarm Silero VAD on process startup and log Deepgram / Nemotron readiness."""
    try:
        proc.userdata["vad"] = _load_silero_vad()
        llm_cfg = resolve_llm_config()
        dg_ok = bool(resolve_deepgram_api_key())
        logger.info(
            "Prewarmed Silero VAD successfully (Deepgram configured=%s, LLM=%s/%s).",
            dg_ok,
            llm_cfg.get("provider"),
            llm_cfg.get("model"),
        )
    except Exception as e:
        logger.warning(f"LiveKit prewarm notice: {e}")


server_options = WorkerOptions(
    entrypoint_fnc=entrypoint,
    prewarm_fnc=prewarm,
    num_idle_processes=int(os.environ.get("LIVEKIT_IDLE_PROCESSES", "1")),
)
