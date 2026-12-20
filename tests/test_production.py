"""Release gates and production-only behavior, without external services."""

import secrets
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from agent import main, production
from agent.llm_config import resolve_llm_config
from db import models


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("START_LIVEKIT_WORKER", "false")
    monkeypatch.delenv("LIVEKIT_WORKER_HEALTH_URL", raising=False)
    with TestClient(main.app) as client:
        yield client


@pytest.mark.parametrize("key,provider", [("OPENROUTER_API_KEY", "openrouter"),
                                         ("NVIDIA_API_KEY", "nvidia_nim")])
def test_release_settings(monkeypatch, key, provider):
    with patch.dict("os.environ", {
        "ENVIRONMENT": "production", "DATABASE_URL": "postgresql://postgres/nexus",
        "REDIS_URL": "redis://redis:6379", "DEEPGRAM_API_KEY": "speech-test",
        "LIVEKIT_URL": "wss://test.livekit.cloud", "LIVEKIT_API_KEY": "test",
        "LIVEKIT_API_SECRET": "test", "START_LIVEKIT_WORKER": "true", key: "test-only",
    }, clear=True):
        assert resolve_llm_config()["provider"] == provider
        assert not production.configuration_errors()
        monkeypatch.setenv("DEBUG", "true")
        monkeypatch.setenv("DEEPGRAM_API_KEY", "your-key")
        monkeypatch.setenv(key, "")
        assert len(production.configuration_errors()) == 3


@pytest.mark.parametrize("value", ["sk-test-secret", "nvapi-test-secret", "same-as-speech-key"])
def test_credentials_are_rejected_as_public_model_names(monkeypatch, value):
    monkeypatch.setenv("OPENAI_MODEL", value)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "same-as-speech-key")
    with pytest.raises(ValueError, match="OPENAI_MODEL") as exc:
        resolve_llm_config()
    errors = production.configuration_errors()
    assert any("OPENAI_MODEL" in error for error in errors)
    assert value not in str(exc.value) + str(errors)


def test_provider_keys_are_separate(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-your-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai.invalid/v1")
    cfg = resolve_llm_config()
    assert not cfg["configured"] and not cfg["nvidia_api_key"]


def test_readiness_fails_closed(release, monkeypatch):
    assert release.get("/health").status_code == 200
    probe = release.get("/ready")
    assert probe.status_code == 503
    assert not any(probe.json()["checks"].values())
    monkeypatch.setattr(main, "readiness", lambda: {"configuration": True, "livekit": True})
    ok = release.get("/ready")
    assert ok.status_code == 200 and ok.json()["ready"]
    assert ok.headers["cache-control"] == "no-store"


def test_release_rejects_guests_and_limits_body(release):
    for path in ("/api/chat", "/api/langgraph/chat", "/api/chat/confirm", "/api/tts", "/api/stt"):
        assert release.post(path, json={}).status_code == 401
    assert release.get("/api/livekit/token").status_code == 401
    assert release.post("/api/chat", content=b"x" * 65537).status_code == 413
    assert "record_counts" not in release.get("/api/persistence/health").json()
    assert release.get("/api/livekit/status").json()["requires_auth"]


@pytest.mark.parametrize("question", ["What time is it?", "Current time.", "What's the time?"])
def test_transcribed_clock_questions_do_not_need_a_model(release, question):
    credentials = {"username": "clock-" + secrets.token_hex(6), "password": secrets.token_hex(12)}
    signup = release.post("/api/auth/signup", json=credentials).raise_for_status().json()
    response = release.post("/api/chat", headers={"Authorization": "Bearer " + signup["token"]},
                            json={"message": question, "use_langgraph": True})
    turn = response.raise_for_status().json()
    assert turn["spoken_reply"]
    assert turn["tool_calls_executed"][0]["tool"] == "get_current_time"


def test_expiry_and_rate_limits(release, monkeypatch):
    credentials = {"username": "prod-" + secrets.token_hex(6), "password": secrets.token_hex(12)}
    signup = release.post("/api/auth/signup", json=credentials).raise_for_status().json()
    token = signup["token"]
    headers = {"Authorization": "Bearer " + token}
    assert release.get("/api/auth/me", headers=headers).json()["authenticated"]
    assert release.post("/api/tts", headers=headers, json={"text": "x" * 4001}).status_code == 422
    with models.get_db_connection() as conn:
        row = conn.execute("SELECT token FROM user_tokens WHERE user_id = ?", (signup["user"]["id"],)).fetchone()
        assert row[0] != token
        conn.execute("UPDATE user_tokens SET created_at = ? WHERE user_id = ?",
                     ("2000-01-01T00:00:00+00:00", signup["user"]["id"]))
        conn.commit()
    assert release.get("/api/auth/me", headers=headers).status_code == 401
    assert production.take_request_slot("test", token, 1)
    assert not production.take_request_slot("test", token, 1)
    monkeypatch.setattr(main, "take_request_slot", lambda *args: False)
    assert release.post("/api/auth/login", json=credentials).status_code == 429


def test_host_tools_disabled_in_release(release, monkeypatch):
    from agent.tools.coding import run_python_code
    from agent.tools.email import _load_contacts_from_csv

    monkeypatch.setenv("ENABLE_HOST_PYTHON", "true")
    assert not run_python_code("print(42)")["success"]
    assert _load_contacts_from_csv()[0] == []
