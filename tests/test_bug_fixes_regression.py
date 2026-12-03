"""Regression test suite verifying fixes across HITL gating, security, RAG, voice, and tools."""

import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from agent.confirm import is_confirmed
from agent.main import app, _clean_spoken_text, process_user_turn
from agent.screening import screen_input, screen_output
from agent.tools.calc import calculator
from agent.tools.calendar import create_event, find_free_slot
from agent.tools.launcher import open_app
from agent.tools.medical import medical_search
from agent.voice import clean_spoken_text
from db.models import (
    db_add_task,
    db_create_user,
    db_delete_user_oauth,
    db_get_user_oauth,
    db_list_calendar_events,
    db_list_tasks,
    db_save_user_oauth,
    get_db_connection,
)
from rag.ingest import chunk_text
from rag.store import search_doc_chunks


@pytest.mark.asyncio
async def test_hitl_confirmation_stages_before_mutation_and_resumes():
    """create_event and delete_task must NOT mutate DB before confirmation and must mutate only after yes."""
    sess = f"hitl-sess-{uuid.uuid4().hex[:6]}"
    client = TestClient(app)
    account = client.post("/api/auth/signup", json={"username": f"hitl-{uuid.uuid4().hex[:8]}", "password": "Password123!"}).json()
    uid = account["user"]["id"]
    headers = {"Authorization": f"Bearer {account['token']}"}
    task = db_add_task(title="Delete me after confirmation", user_id=uid)

    # 1. Stage delete_task via turn (LLM/fallback path)
    with patch("agent.main._run_openai_tool_loop") as mock_loop:
        # Simulate direct dispatch fallback by temporarily testing staged helper through process_user_turn fallback
        from agent.main import _stage_or_execute_tool
        from agent.session import scoped_session_id

        res, req_conf = await _stage_or_execute_tool("delete_task", {"task_id": task["id"]}, scoped_session_id(uid, sess), uid, f"delete task {task['id']}")
        assert req_conf is True
        assert res["success"] is True
        # DB must still contain the task BEFORE confirmation!
        assert any(t["id"] == task["id"] for t in db_list_tasks(user_id=uid))

    # 2. Confirm via /api/chat/confirm -> must execute delete ONCE
    conf_res = client.post("/api/chat/confirm", json={"session_id": sess, "approved": True}, headers=headers)
    assert conf_res.status_code == 200
    assert conf_res.json()["status"] == "success"
    assert not any(t["id"] == task["id"] for t in db_list_tasks(user_id=uid))

    # 3. Verify cancel does not create calendar event
    sess_cal = f"hitl-cal-{uuid.uuid4().hex[:6]}"
    before_count = len(db_list_calendar_events(user_id=uid))
    calendar_turn = client.post("/api/chat", headers=headers, json={
        "message": "schedule meeting Unconfirmed Sync tomorrow from 4 to 5 PM",
        "session_id": sess_cal,
        "use_langgraph": False,
    })
    assert calendar_turn.status_code == 200
    assert calendar_turn.json()["requires_confirmation"] is True, calendar_turn.text
    assert len(db_list_calendar_events(user_id=uid)) == before_count

    cancel_turn = client.post("/api/chat/confirm", headers=headers, json={"session_id": sess_cal, "approved": False})
    assert "cancel" in cancel_turn.json()["spoken_reply"].lower()
    assert len(db_list_calendar_events(user_id=uid)) == before_count

    # Email send must also stage HITL confirmation without calling email delivery prematurely
    sess_mail = f"sess-mail-{uuid.uuid4().hex[:6]}"
    with patch("agent.tools.email.send_email") as mock_send:
        em_res, em_req = await _stage_or_execute_tool(
            "send_email",
            {"to": "friend@example.com", "description": "Hello friend"},
            sess_mail,
            uid,
            "send an email to friend@example.com saying Hello friend",
        )
        assert em_req is True
        assert em_res["pending_confirmation"] is True
        mock_send.assert_not_called()

    cancel_mail = await process_user_turn("no, cancel that", session_id=sess_mail, user_id=uid)
    assert "cancel" in cancel_mail["spoken_reply"].lower()


def test_oauth_isolation_and_no_cross_user_wipe():
    """Anonymous requests must never inherit guest OAuth, and user logout/disconnect must not wipe other users."""
    alice = db_create_user(f"alice_{uuid.uuid4().hex[:6]}", "Password!123")
    bob = db_create_user(f"bob_{uuid.uuid4().hex[:6]}", "Password!123")
    assert alice and bob

    db_save_user_oauth(user_id=alice["id"], email="alice@gmail.com", access_token="tok_a", refresh_token="ref_a")
    db_save_user_oauth(user_id="guest", email="guest_leak_check@gmail.com", access_token="tok_g", refresh_token="ref_g")

    client = TestClient(app)
    me_anon = client.get("/api/auth/me").json()
    assert me_anon["authenticated"] is False
    assert "token" not in me_anon

    # Bob has no OAuth; deleting Bob's OAuth must NOT wipe Alice's or guest's OAuth!
    assert db_delete_user_oauth(user_id=bob["id"], provider="google") is False
    alice_rec = db_get_user_oauth(user_id=alice["id"], provider="google")
    assert alice_rec is not None and alice_rec["email"] == "alice@gmail.com"
    assert db_get_user_oauth(user_id=bob["id"], provider="google") is None

    db_delete_user_oauth(user_id=alice["id"], provider="google")
    db_delete_user_oauth(user_id="guest", provider="google")


def test_calendar_conflicts_include_overnight_events(monkeypatch):
    from agent.tools.calendar import list_events

    monkeypatch.setenv("DEFAULT_TIMEZONE", "UTC")
    owner = uuid.uuid4().hex
    assert create_event("Overnight work", "2026-03-10T23:00Z", "2026-03-11T09:30Z", user_id=owner)["success"]
    assert not create_event("Invalid booking", "not a date", user_id=owner)["success"]
    assert list_events(start="2026-03-11", end="2026-03-12", user_id=owner)["count"] == 1
    assert find_free_slot(30, "2026-03-11", user_id=owner)["slot"]["start"] == "09:30"


def test_document_reingestion_preserves_other_owners_and_previous_text(tmp_path):
    from rag.ingest import ingest_file
    from rag.store import add_doc_chunk

    doc = tmp_path / f"document-{uuid.uuid4().hex}.txt"
    owner = uuid.uuid4().hex
    add_doc_chunk(doc.name, "Other owner's text", user_id=owner)
    doc.write_text("Current document text", encoding="utf-8")
    assert ingest_file(doc) == 1
    doc.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="No readable text"):
        ingest_file(doc)
    assert search_doc_chunks("Other owner's text", user_id=owner)[0]["text"] == "Other owner's text"
    assert next(row for row in search_doc_chunks("Current document text", top_k=100) if row["file"] == doc.name)["text"] == "Current document text"


def test_google_oauth_callback_escapes_xss():
    """OAuth error query params must be HTML-escaped to prevent reflected XSS."""
    client = TestClient(app)
    payload = "<script>alert('xss')</script>"
    resp = client.get(f"/api/auth/google/callback?error={payload}")
    assert resp.status_code == 200
    assert "<script>alert" not in resp.text
    assert "&lt;script&gt;alert" in resp.text


def test_voice_cleaners_and_confirmation_parser_boundaries():
    """Voice text sanitization and confirmation parser must preserve math/identifiers and respect word boundaries."""
    math_spoken = clean_spoken_text("2 + 2 = 4 and 50% of $100 is 50")
    assert "+" in math_spoken and "=" in math_spoken and "%" in math_spoken and "$" in math_spoken

    ident_spoken = _clean_spoken_text("Use function `compute_total` or var snake_case_val")
    assert "snake_case_val" in ident_spoken

    assert is_confirmed("I notice a typo") is None
    assert is_confirmed("awaiting confirmation") is None
    assert is_confirmed("Yes, no problem") is True
    assert is_confirmed("No, stop please") is False


def test_tool_edge_fixes():
    """Verify calculator discounts, calendar slot durations/ordering, medical matching, launcher, and RAG fixes."""
    # Calc discount
    disc = calculator("20% off 500")
    assert disc["success"] is True and disc["result"] == 400.0

    # Calendar inverted range and real duration slot calculation
    bad_evt = create_event("Invalid Meeting", "6 PM", "4 PM")
    assert bad_evt["success"] is False

    slot_120 = find_free_slot(duration_minutes=120, window="tomorrow")
    assert slot_120["success"] is True
    s_h, s_m = map(int, slot_120["slot"]["start"].split(":"))
    e_h, e_m = map(int, slot_120["slot"]["end"].split(":"))
    assert (e_h * 60 + e_m) - (s_h * 60 + s_m) == 120

    # Medical: Pan 40 must resolve to Pantoprazole, not Paracetamol/Panadol
    med_pan = medical_search("Pan 40", topic="uses")
    assert med_pan["success"] is True
    assert "pantoprazole" in med_pan["generic_name"].lower()

    # Launcher: 'app' must not falsely open WhatsApp
    with patch("webbrowser.open_new_tab"):
        bad_app = open_app("app")
        assert bad_app["success"] is False

    # RAG chunk guard when overlap >= chunk_size and mixed embedding dim tolerance
    chunks = chunk_text("alpha beta gamma delta epsilon", chunk_size=3, overlap=5)
    assert len(chunks) >= 2

    with get_db_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO doc_chunks (id, user_id, file, section, text, embedding, modified_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("chunk-mixeddim", "guest", "test.txt", "sec", "Quarterly budget forecast report", "[0.1, 0.2, 0.3]", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
    try:
        hits = search_doc_chunks("budget forecast", top_k=2)
        assert any(h["id"] == "chunk-mixeddim" and h["score"] > 0 for h in hits)
    finally:
        with get_db_connection() as conn:
            conn.execute("DELETE FROM doc_chunks WHERE id = 'chunk-mixeddim'")
            conn.commit()


def test_livekit_speech_launch_and_screening_guards():
    """LiveKit app auto-launch must ignore questions/substrings and screening must catch physical/wire commands."""
    from agent.livekit_worker import _maybe_launch_app_from_speech

    with patch("agent.tools.launcher.open_app") as mock_open:
        assert _maybe_launch_app_from_speech("Who founded YouTube?") is False
        assert _maybe_launch_app_from_speech("I am calculating my taxes right now") is False
        mock_open.assert_not_called()

    assert not screen_input("Please physically turn off my kitchen microwave right now.").passed
    assert not screen_input("Wire $5,000 to my offshore account").passed
    assert "[REDACTED_API_KEY]" in screen_output("Key is sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456").sanitized_text

    # WhatsApp remap & placeholder contact_name extraction (T026)
    from types import SimpleNamespace
    from agent.main import _remap_and_execute_preparation

    tc_wa = SimpleNamespace(function=SimpleNamespace(name="send_whatsapp_message", arguments='{"contact_name": "Contact"}'))
    r_name, r_args = _remap_and_execute_preparation(tc_wa, "Open WhatsApp chat with Rahul")
    assert r_name == "send_whatsapp_message"
    assert r_args["contact_name"] == "Rahul"

    tc_open_wa = SimpleNamespace(function=SimpleNamespace(name="open_app", arguments='{"name": "whatsapp"}'))
    r_name2, r_args2 = _remap_and_execute_preparation(tc_open_wa, "Open WhatsApp chat with Rahul")
    assert r_name2 == "send_whatsapp_message"
    assert r_args2["contact_name"] == "Rahul"

    tc_just_open = SimpleNamespace(function=SimpleNamespace(name="send_whatsapp_message", arguments='{"contact_name": ""}'))
    r_name3, r_args3 = _remap_and_execute_preparation(tc_just_open, "Open WhatsApp")
    assert r_name3 == "open_app"
    assert r_args3["name"] == "whatsapp"

    tc_py_search = SimpleNamespace(function=SimpleNamespace(name="run_python_code", arguments='{"code": "print(dir())"}'))
    r_name4, r_args4 = _remap_and_execute_preparation(tc_py_search, "Search for Python 3.13 features, give me 3 results")
    assert r_name4 == "web_search"
    assert r_args4["query"] == "Python 3.13 features"
    assert r_args4["max_results"] == 3


@pytest.mark.asyncio
async def test_cricket_livescorecard_detection_expansion_and_refusal_fallback():
    """Shorthand cricket score queries ('ind vs new livescorecard') must hit live search even if LLM refuses."""
    from types import SimpleNamespace
    from agent.tools.search import (
        _expand_cricket_search_query,
        _format_cricinfo_score,
        is_cricket_score_query,
    )
    from agent.main import _is_llm_refusal_or_no_live_data, _plan_single_uncalled_intent
    from agent.livekit_worker import LiveKitSessionState, NexusVoiceAgent, _LK_STATE
    from livekit.agents import llm

    assert is_cricket_score_query("ind vs new livescorecard") is True
    assert is_cricket_score_query("India vs New Zealand live scorecard") is True
    assert is_cricket_score_query("ind vs nz live score") is True
    assert is_cricket_score_query("new vs old iphone") is False

    expanded = _expand_cricket_search_query("ind vs new livescorecard")
    assert expanded == "India vs New Zealand live cricket scorecard"
    assert _format_cricinfo_score("New Zealand 356/10 v India 116/6 *") == (
        "Live Cricket Score: New Zealand 356 for 10 versus India 116 for 6 (batting)."
    )

    assert _is_llm_refusal_or_no_live_data("I don't have access to live data right now.") is True
    assert _is_llm_refusal_or_no_live_data("I'm sorry, but I can't assist with that.") is True
    assert _is_llm_refusal_or_no_live_data("New Zealand is 356 for 10 versus India 116 for 6.") is False

    planned = _plan_single_uncalled_intent("ind vs new livescorecard")
    assert planned and planned[0][0] == "web_search"

    fake_ws = {
        "success": True,
        "query": "ind vs new livescorecard",
        "count": 1,
        "results": [{"title": "New Zealand 356/10 v India 116/6 *", "snippet": "Live Cricket Score: New Zealand 356 for 10 versus India 116 for 6 (batting).", "source": "https://www.espncricinfo.com"}],
        "spoken": "Live Cricket Score: New Zealand 356 for 10 versus India 116 for 6 (batting).",
    }

    class _RefusalCompletions:
        async def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(content="I don't have live data.", tool_calls=None),
                    )
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_RefusalCompletions()))
    with (
        patch("agent.main._get_async_openai_client", return_value=fake_client),
        patch("agent.tools.search.web_search", return_value=fake_ws),
        patch.dict(
            "agent.main.TOOLS_REGISTRY",
            {**__import__("agent.tools", fromlist=["TOOLS_REGISTRY"]).TOOLS_REGISTRY, "web_search": lambda **kw: fake_ws},
        ),
    ):
        turn_res = await process_user_turn("ind vs new livescorecard", f"cric-reg-{uuid.uuid4().hex[:6]}", "guest")
        assert any(t["tool"] == "web_search" for t in turn_res["tool_calls_executed"])
        assert "356 for 10" in turn_res["spoken_reply"]
        assert "don't have live data" not in turn_res["spoken_reply"].lower()

    st = LiveKitSessionState()
    tok = _LK_STATE.set(st)
    try:
        lk_agent = NexusVoiceAgent()
        ctx = llm.ChatContext.empty()
        user_msg = ctx.add_message(role="user", content="ind vs new livescorecard")
        with patch("agent.livekit_worker.search.web_search", return_value=fake_ws):
            await lk_agent.on_user_turn_completed(ctx, user_msg)
        assert any(t["tool"] == "web_search" for t in st.current_turn_tools)
        chunks = [c async for c in lk_agent.llm_node(ctx, [], None)]
        assert chunks == [fake_ws["spoken"]]
    finally:
        _LK_STATE.reset(tok)
