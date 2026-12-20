"""Cover the local launch profile, microphone upload, chat and session storage."""

import base64
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

from agent.main import app
from db.models import get_db_connection
from run_server import configure_local


@pytest.mark.asyncio
async def test_openai_client_can_be_constructed(monkeypatch):
    from agent import main
    monkeypatch.setattr(main, "_ASYNC_CLIENT_POOL", {})
    client = main._get_async_openai_client("local", "http://127.0.0.1:11434/v1")
    await client.close()


def test_local_launch_isolates_remote_settings(tmp_path):
    settings = {"OPENAI_BASE_URL": "https://example.com/v1", "OPENAI_MODEL": "remote",
                "WHISPER_MODEL": "small", "DATABASE_URL": "postgresql://example.com/db"}
    with patch.dict("os.environ", {"NEXUS_LOCAL_DIR": str(tmp_path)}, clear=True) as env, \
            patch("run_server.dotenv_values", return_value=settings), patch("httpx.get") as get:
        configure_local()
        get.assert_not_called()
        assert env["HOST"] == "127.0.0.1" and env["WORKERS"] == "1"
        assert env["DB_PATH"] == str(tmp_path / "assistant.db")
        assert not env["DATABASE_URL"] and not env["REDIS_URL"]
        assert env["LLM_PROVIDER"] == "tools" and env["WHISPER_MODEL_SIZE"] == "small"


def test_local_model_only_handles_unmatched_turns():
    response = Mock()
    response.json.return_value = {"data": [{"id": "test-model"}]}
    create = AsyncMock(return_value=SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(content="A short story."))
    ]))
    model = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    settings = {"OPENAI_BASE_URL": "http://127.0.0.1:11434/v1", "OPENAI_MODEL": "test-model"}
    with patch.dict("os.environ", settings), patch("run_server.dotenv_values", return_value={}), \
            patch("httpx.get", return_value=response), patch("agent.main._get_async_openai_client", return_value=model):
        configure_local()
        with TestClient(app) as client:
            assert client.get("/health").json()["llm_ready"]
            turn = client.post("/api/chat", json={"message": "What is 12 plus 30?"}).json()
            assert turn["tool_calls_executed"][0]["result"]["result"] == 42
            create.assert_not_called()
            turn = client.post("/api/chat", json={"message": "Write a short story."}).json()
            assert turn["spoken_reply"] == "A short story."
            assert create.await_args.kwargs["model"] == "test-model"


def test_local_voice_to_history(monkeypatch):
    monkeypatch.setenv("NEXUS_LOCAL", "1")
    monkeypatch.setenv("WHISPER_MODEL_SIZE", "tiny.en")
    with TestClient(app) as client, patch("agent.local_voice.transcribe_audio_local", return_value="What time is it?") as stt:
        assert client.get("/api/livekit/status").json()["local_voice"]
        clip = {"file": ("voice.webm", b"audio", "audio/webm")}
        result = client.post("/api/stt", files=clip).json()
        stt.assert_called_once_with(b"audio", "tiny.en")
        assert result["success"]
        turn = client.post("/api/chat", json={"message": result["text"]}).json()
        assert turn["tool_calls_executed"][0]["tool"] == "get_current_time"
        path = "/api/history/" + turn["session_id"]
        assert client.get(path).json()["turns"][0]["spoken_reply"] == turn["spoken_reply"]
        with TestClient(app) as other:
            assert other.get(path).json()["count"] == 0
        with patch("agent.local_voice.synthesize_windows_wav", return_value=b"RIFF-test") as synth:
            audio = client.post("/api/tts", json={"text": turn["spoken_reply"]}).json()
            if synth.called:
                assert base64.b64decode(audio["audio_base64"]) == b"RIFF-test"
            else:
                assert audio["provider"] == "browser"


def test_sqlite_context_closes_connection():
    with get_db_connection() as conn:
        conn.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_livekit_example_credentials_are_unconfigured(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://your-project.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "APIxxxxxxx")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "your_secret_here")
    with TestClient(app) as client:
        assert not client.get("/api/livekit/status").json()["configured"]
        assert not client.get("/api/livekit/token").json()["success"]
