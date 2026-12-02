"""Regression tests for strict voice stack (Deepgram Flux/Aura + Nemotron 3 Ultra + LangGraph + Postgres/Redis)
and universal live web search routing."""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ---------------------------------------------------------------------------
# 1. Nemotron 3 Ultra Configuration (OpenRouter + NVIDIA NIM)
# ---------------------------------------------------------------------------

def test_llm_config_supports_openrouter_and_nvidia_nim(monkeypatch):
    from agent.llm_config import require_llm_config, resolve_llm_config

    for k in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
        monkeypatch.delenv(k, raising=False)

    unconf = resolve_llm_config()
    assert unconf["configured"] is False
    assert "openrouter.ai" in unconf["base_url"]
    assert "nemotron-3-ultra" in unconf["model"]
    with pytest.raises(RuntimeError):
        require_llm_config()

    # OpenRouter free tier
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENAI_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
    or_cfg = require_llm_config()
    assert or_cfg["provider"] == "openrouter"
    assert or_cfg["configured"] is True
    assert "HTTP-Referer" in or_cfg["default_headers"]

    # NVIDIA NIM
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "nvapi-test-key-456")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://integrate.api.nvidia.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    nim_cfg = require_llm_config()
    assert nim_cfg["provider"] == "nvidia_nim"
    assert nim_cfg["configured"] is True
    assert nim_cfg["default_headers"] == {}

    # Standard OpenAI API
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-live-test-key-789")
    oai_cfg = require_llm_config()
    assert oai_cfg["provider"] == "openai"
    assert oai_cfg["base_url"] == "https://api.openai.com/v1"
    assert oai_cfg["model"] == "gpt-4o"
    assert oai_cfg["openai_api_key"] == "sk-openai-live-test-key-789"
    assert oai_cfg["default_headers"] == {}


# ---------------------------------------------------------------------------
# 2. Strict Deepgram Flux STT + Deepgram Aura TTS Engine & REST Endpoints
# ---------------------------------------------------------------------------

def test_livekit_engines_require_deepgram_and_build_flux_aura_nemotron(monkeypatch):
    from livekit.agents import llm as lk_llm, stt as lk_stt, tts as lk_tts
    from livekit.plugins import deepgram, openai as lk_openai
    from agent.livekit_worker import _build_resilient_engines

    for k in ("DEEPGRAM_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "FALLBACK_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)

    with pytest.raises(RuntimeError, match="DEEPGRAM_API_KEY"):
        _build_resilient_engines(vad_detector=MagicMock())

    # Deepgram Flux + Aura + OpenRouter Nemotron 3 Ultra (no OpenAI key)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key-xyz")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENAI_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")

    stt_eng, llm_eng, tts_eng = _build_resilient_engines(vad_detector=MagicMock())
    assert isinstance(stt_eng, deepgram.STTv2)
    assert isinstance(tts_eng, deepgram.TTS)
    assert isinstance(llm_eng, lk_openai.LLM)
    assert llm_eng.model == "nvidia/nemotron-3-ultra-550b-a55b:free"

    # Deepgram + OpenAI API combined builds FallbackAdapter redundancy
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test-key-999")
    stt_fb, llm_fb, tts_fb = _build_resilient_engines(vad_detector=MagicMock())
    assert isinstance(stt_fb, lk_stt.FallbackAdapter)
    assert isinstance(tts_fb, lk_tts.FallbackAdapter)
    assert isinstance(llm_fb, lk_llm.FallbackAdapter)

    # OpenAI API alone (without Deepgram) uses OpenAI Whisper + OpenAI TTS + OpenAI LLM
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    stt_oai, llm_oai, tts_oai = _build_resilient_engines(vad_detector=MagicMock())
    assert isinstance(stt_oai, lk_stt.StreamAdapter)
    assert isinstance(tts_oai, lk_openai.TTS)
    assert isinstance(llm_oai, lk_openai.LLM)
    assert llm_oai.model == "gpt-4o"


def test_rest_stt_and_tts_use_deepgram_strictly(monkeypatch):
    from agent.main import app

    client = TestClient(app)

    # Missing DEEPGRAM_API_KEY fails strictly without local fallback
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    stt_no_key = client.post("/api/stt", files={"file": ("clip.wav", b"RIFF0000WAVE", "audio/wav")})
    assert stt_no_key.status_code == 200
    assert stt_no_key.json()["success"] is False
    assert "DEEPGRAM_API_KEY" in stt_no_key.json()["error"]

    tts_no_key = client.post("/api/tts", json={"text": "Hello Nexus"})
    assert tts_no_key.status_code == 200
    assert tts_no_key.json()["success"] is False

    # Configured DEEPGRAM_API_KEY calls Deepgram REST endpoints
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key-xyz")

    mock_stt_resp = MagicMock()
    mock_stt_resp.status_code = 200
    mock_stt_resp.json.return_value = {
        "results": {"channels": [{"alternatives": [{"transcript": "weather in Jaipur"}]}]}
    }
    mock_tts_resp = MagicMock()
    mock_tts_resp.status_code = 200
    mock_tts_resp.content = b"ID3-FAKE-MP3"

    async def _fake_post(url, **kwargs):
        if "/v1/listen" in url:
            assert "nova-3" in url or "flux" in url
            return mock_stt_resp
        assert "/v1/speak" in url
        assert "aura-2-andromeda-en" in url
        return mock_tts_resp

    with patch("httpx.AsyncClient.post", side_effect=_fake_post):
        stt_ok = client.post("/api/stt", files={"file": ("clip.wav", b"RIFF0000WAVE", "audio/wav")})
        tts_ok = client.post("/api/tts", json={"text": "It is sunny in Jaipur."})

    assert stt_ok.json()["success"] is True
    assert stt_ok.json()["text"] == "weather in Jaipur"
    assert stt_ok.json()["provider"] == "deepgram"
    assert tts_ok.json()["success"] is True
    assert tts_ok.json()["format"] == "mp3"
    assert tts_ok.json()["provider"] == "deepgram"
    assert len(tts_ok.json()["audio_base64"]) > 0

    # Configured OpenAI API fallback when DEEPGRAM_API_KEY is absent
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-audio-test-123")

    fake_oai_client = MagicMock()
    async def _fake_transcribe(**kw):
        m = MagicMock()
        m.text = "open youtube from openai whisper"
        return m
    async def _fake_speech(**kw):
        res = MagicMock()
        async def _aread():
            return b"ID3-OPENAI-MP3"
        res.aread = _aread
        return res
    fake_oai_client.audio.transcriptions.create = _fake_transcribe
    fake_oai_client.audio.speech.create = _fake_speech

    with patch("agent.main._get_async_openai_client", return_value=fake_oai_client):
        oai_stt = client.post("/api/stt", files={"file": ("clip.wav", b"RIFF0000WAVE", "audio/wav")})
        oai_tts = client.post("/api/tts", json={"text": "Hello from OpenAI TTS."})

    assert oai_stt.json()["success"] is True
    assert oai_stt.json()["provider"] == "openai"
    assert oai_stt.json()["text"] == "open youtube from openai whisper"
    assert oai_tts.json()["success"] is True
    assert oai_tts.json()["provider"] == "openai"
    assert len(oai_tts.json()["audio_base64"]) > 0


# ---------------------------------------------------------------------------
# 3. PostgreSQL Adapter & Redis Caching / Confirmation Store
# ---------------------------------------------------------------------------

def test_postgres_helpers_and_sql_translation():
    from db.models import _DualRow, _translate_qmark_to_pg, normalize_postgres_url

    assert normalize_postgres_url("postgres://u:p@host:5432/db") == "postgresql://u:p@host:5432/db"
    pg_sql = _translate_qmark_to_pg(
        "SELECT * FROM tasks WHERE user_id = ? AND title != 'why?' AND status = ?"
    )
    assert pg_sql == "SELECT * FROM tasks WHERE user_id = %s AND title != 'why?' AND status = %s"

    row = _DualRow({"id": "t-1", "title": "Buy milk"})
    assert row["id"] == "t-1"
    assert row[1] == "Buy milk"
    assert row.get("missing", "x") == "x"


def test_redis_confirmation_task_and_memory_caching():
    from agent.redis_store import (
        redis_get_cached_facts,
        redis_get_cached_tasks,
        redis_get_confirmation,
        redis_health_check,
        redis_pop_confirmation,
        redis_set_confirmation,
    )
    from db.models import db_add_fact, db_add_task, db_forget_fact, db_list_facts, db_list_tasks

    assert redis_health_check()["connected"] is True

    redis_set_confirmation("sess-conf-1", {"tool": "create_event", "question": "Confirm?"})
    assert redis_get_confirmation("sess-conf-1")["tool"] == "create_event"
    popped = redis_pop_confirmation("sess-conf-1")
    assert popped["tool"] == "create_event"
    assert redis_get_confirmation("sess-conf-1") is None

    db_add_task("Buy cloud Redis", priority="high", user_id="u-cache")
    tasks = db_list_tasks(status="pending", user_id="u-cache")
    assert any(t["title"] == "Buy cloud Redis" for t in tasks)
    assert redis_get_cached_tasks("u-cache", "pending") is not None

    db_add_task("Prepare PostgreSQL migration", priority="medium", user_id="u-cache")
    # Write invalidates cached list and fresh read populates updated cache
    assert redis_get_cached_tasks("u-cache", "pending") is None
    tasks_after = db_list_tasks(status="pending", user_id="u-cache")
    assert len(tasks_after) >= 2

    db_add_fact("User prefers dark mode", user_id="u-cache")
    facts = db_list_facts(user_id="u-cache")
    assert any("dark mode" in f["fact"] for f in facts)
    assert redis_get_cached_facts("u-cache", None) is not None
    db_forget_fact("dark mode", user_id="u-cache")
    assert redis_get_cached_facts("u-cache", None) is None


def test_health_endpoint_reports_new_stack():
    from agent.main import app

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["orchestrator"] == "langgraph"
    assert body["stt_model"] == "flux-general-en"
    assert body["tts_model"] == "aura-2-andromeda-en"
    assert body["redis"]["connected"] is True


# ---------------------------------------------------------------------------
# 4. Universal Web Search Routing (FastAPI, LangGraph, LiveKit Voice)
# ---------------------------------------------------------------------------

def test_universal_search_detection_and_refusal_guard():
    from agent.tools.search import (
        extract_web_search_query,
        is_llm_refusal_or_no_live_data,
        is_web_search_query,
    )

    assert is_web_search_query("search quantum computing basics") is True
    assert extract_web_search_query("search quantum computing basics") == "quantum computing basics"
    assert is_web_search_query("weather in Jaipur today") is True
    assert is_web_search_query("bitcoin price today") is True
    assert is_web_search_query("ind vs nz livescorecard") is True
    assert is_web_search_query("search my emails about invoice") is False
    assert is_web_search_query("open youtube") is False
    assert is_web_search_query("my name is keshav") is False
    assert is_web_search_query("What is my name?") is False
    assert is_web_search_query("What did I just say?") is False
    assert is_web_search_query("Who am I?") is False
    assert is_web_search_query("search What is my name") is True

    assert is_llm_refusal_or_no_live_data("I'm sorry, I don't have access to live data or real-time information.") is True
    assert is_llm_refusal_or_no_live_data("It is currently 28 degrees Celsius in Jaipur.") is False


def test_langgraph_preserves_conversational_memory_without_web_search(monkeypatch):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import MemorySaver
    from agent.lc_agent import build_agent_graph, run_langgraph_turn

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-mem")
    fake_llm = MagicMock()
    fake_llm.invoke.side_effect = [
        AIMessage(content="Hello Keshav! Nice to meet you."),
        AIMessage(content="Your name is Keshav."),
    ]
    graph = build_agent_graph(checkpointer=MemorySaver(), custom_llm=fake_llm)

    with patch("agent.lc_agent.graph", graph), \
         patch("agent.lc_agent.run_web_search_tool") as mock_ws:
        r1 = run_langgraph_turn("my name is keshav", session_id="lg-mem-name")
        r2 = run_langgraph_turn("What is my name?", session_id="lg-mem-name")

    mock_ws.assert_not_called()
    assert r1["tool_calls_executed"] == []
    assert r2["tool_calls_executed"] == []
    assert "Keshav" in r2["spoken"]


@pytest.mark.asyncio
async def test_process_user_turn_universal_search_fallback(monkeypatch):
    from agent.main import process_user_turn

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)

    fake_ws = {
        "success": True,
        "query": "weather in Jaipur",
        "results": [{"title": "Jaipur Weather Forecast", "url": "https://example.com/jaipur", "snippet": "Sunny 31C"}],
        "spoken": "Weather in Jaipur: Sunny, 31 degrees Celsius.",
    }
    with patch("agent.tools.search.web_search", return_value=fake_ws), \
         patch.dict("agent.tools.TOOLS_REGISTRY", {"web_search": lambda **kw: fake_ws}):
        res = await process_user_turn("weather in Jaipur", session_id="sess-u-ws", user_id="guest")

    assert any(t["tool"] == "web_search" for t in res["tool_calls_executed"])
    assert "31 degrees" in res["spoken_reply"]


def test_langgraph_turn_recovers_from_llm_refusal_with_web_search(monkeypatch):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import MemorySaver
    from agent.lc_agent import build_agent_graph, run_langgraph_turn

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-lg-ws")
    fake_llm = MagicMock()
    fake_llm.invoke.return_value = AIMessage(content="I am sorry, I don't have access to real-time data.")
    graph = build_agent_graph(checkpointer=MemorySaver(), custom_llm=fake_llm)

    fake_ws = {
        "success": True,
        "query": "bitcoin price today",
        "results": [{"title": "Bitcoin USD Price", "url": "https://example.com/btc", "snippet": "$95,000 USD"}],
        "spoken": "Bitcoin is trading around 95000 dollars today.",
    }
    with patch("agent.lc_agent.graph", graph), \
         patch("agent.lc_agent.run_web_search_tool", return_value=fake_ws):
        out = run_langgraph_turn("bitcoin price today", session_id="lg-ws-rec")

    assert out["status"] == "success"
    assert any(t["tool"] == "web_search" for t in out["tool_calls_executed"])
    assert "95000 dollars" in out["spoken"]


@pytest.mark.asyncio
async def test_livekit_voice_agent_prefetches_universal_search():
    from agent.livekit_worker import LiveKitSessionState, NexusVoiceAgent, _LK_STATE

    fake_ws = {
        "success": True,
        "query": "latest python 3.13 features",
        "results": [{"title": "Python 3.13 Release Notes", "url": "https://docs.python.org", "snippet": "Free-threaded CPython"}],
        "spoken": "Python 3.13 introduces experimental free-threaded mode and an improved interactive shell.",
    }

    state = LiveKitSessionState(user_id="guest")
    tok = _LK_STATE.set(state)
    try:
        agent = NexusVoiceAgent()
        msg = MagicMock()
        msg.raw_text_content = "search latest python 3.13 features"
        msg.text_content = "search latest python 3.13 features"
        msg.content = "search latest python 3.13 features"

        with patch("agent.tools.search.web_search", return_value=fake_ws):
            await agent.on_user_turn_completed(turn_ctx=MagicMock(), new_message=msg)
            chunks = [c async for c in agent.llm_node(chat_ctx=MagicMock(), tools=[], model_settings={})]

        assert len(chunks) == 1
        assert "Python 3.13" in chunks[0]
        assert any(t["tool"] == "web_search" for t in state.current_turn_tools)
    finally:
        _LK_STATE.reset(tok)


def test_embedded_livekit_worker_toggle(monkeypatch):
    import run_server

    monkeypatch.delenv("START_LIVEKIT_WORKER", raising=False)
    assert run_server._should_start_embedded_worker() is False

    monkeypatch.setenv("START_LIVEKIT_WORKER", "true")
    monkeypatch.delenv("LIVEKIT_URL", raising=False)
    assert run_server._should_start_embedded_worker() is False

    monkeypatch.setenv("LIVEKIT_URL", "wss://example.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "API123456")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "your_secret_here")
    assert run_server._should_start_embedded_worker() is False

    monkeypatch.setenv("LIVEKIT_API_SECRET", "real-secret-value")
    assert run_server._should_start_embedded_worker() is True


def test_livekit_backend_publish_url_resolution(monkeypatch):
    from agent.livekit_worker import _resolve_backend_publish_url

    monkeypatch.delenv("BACKEND_URL", raising=False)
    monkeypatch.setenv("PORT", "10000")
    assert _resolve_backend_publish_url() == "http://127.0.0.1:10000/api/updates/publish"

    monkeypatch.setenv("BACKEND_URL", "https://nexus-voice.onrender.com/")
    assert _resolve_backend_publish_url() == "https://nexus-voice.onrender.com/api/updates/publish"


def test_openrouter_includes_nvidia_nim_failover_when_nvidia_key_present(monkeypatch):
    from livekit.agents import llm as lk_llm
    from agent.llm_config import resolve_llm_config
    from agent.livekit_worker import _build_resilient_engines
    from unittest.mock import MagicMock

    for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "FALLBACK_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key-456")

    cfg = resolve_llm_config()
    assert cfg["provider"] == "openrouter"
    assert cfg["nvidia_api_key"] == "nvapi-test-key-456"

    _, llm_eng, _ = _build_resilient_engines(vad_detector=MagicMock())
    assert isinstance(llm_eng, lk_llm.FallbackAdapter)


def test_latency_optimizations_disable_thinking_and_fast_paths(monkeypatch):
    from agent.llm_config import llm_extra_body
    from agent.lc_agent import _normalize_fast_greeting, _try_fast_deterministic_turn

    monkeypatch.delenv("NEMOTRON_REASONING", raising=False)
    assert llm_extra_body("nvidia_nim") == {"chat_template_kwargs": {"enable_thinking": False}}
    assert llm_extra_body("openrouter") == {"reasoning": {"enabled": False}}

    assert _normalize_fast_greeting("hii") == "hi"
    assert _normalize_fast_greeting("heyyy!") == "hey"
    assert _normalize_fast_greeting("hellooo") == "hello"

    g_out = _try_fast_deterministic_turn("hii", "sess-fast-g", "guest", {"passed": True})
    assert g_out is not None and g_out["status"] == "success" and g_out["tool_calls_executed"] == []

    m_out = _try_fast_deterministic_turn("Calculate 18% of 2500", "sess-fast-m", "guest", {"passed": True})
    assert m_out is not None and "450" in m_out["spoken"] and m_out["tool_calls_executed"][0]["tool"] == "calculator"

