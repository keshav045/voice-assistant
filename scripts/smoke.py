"""Exercise a running test server on loopback. Use --voice with Windows local mode."""

import argparse
import base64
import os
import secrets
import uuid

import httpx


def verify_live(client: httpx.Client):
    """Test the configured providers through the signed-in application."""
    ready = client.get("/ready")
    if ready.status_code != 200 or not ready.json()["ready"]:
        raise SystemExit("Release is not ready. Check /ready and run python -m agent.production inside the container.")
    health = client.get("/health").raise_for_status().json()
    if not health["deepgram_ready"] or health["llm_provider"] not in {"openrouter", "nvidia_nim"}:
        raise SystemExit("Expected Deepgram and either OpenRouter or NVIDIA.")
    credentials = {"username": os.getenv("NEXUS_SMOKE_USER"), "password": os.getenv("NEXUS_SMOKE_PASSWORD")}
    if not all(credentials.values()):
        raise SystemExit("Set NEXUS_SMOKE_USER and NEXUS_SMOKE_PASSWORD for a dedicated existing test account.")
    token = client.post("/api/auth/login", json=credentials).raise_for_status().json()["token"]
    client.headers["Authorization"] = "Bearer " + token
    session = "provider-check-" + uuid.uuid4().hex

    def speak(text):
        result = client.post("/api/tts", json={"text": text}).raise_for_status().json()
        assert result.get("success") and result.get("provider") == "deepgram", "Deepgram synthesis failed"
        audio = base64.b64decode(result["audio_base64"], validate=True)
        assert len(audio) > 500
        return audio

    try:
        grant = client.get("/api/livekit/token", params={"session_id": session}).raise_for_status().json()
        assert grant.get("success") and grant.get("token"), "LiveKit grant unavailable"
        audio = speak("Repeat the word pineapple exactly once.")
        result = client.post("/api/stt", files={"file": ("prompt.mp3", audio, "audio/mpeg")}).raise_for_status().json()
        assert result.get("provider") == "deepgram" and "pineapple" in result["text"].lower(), "Deepgram recognition failed"
        turn = client.post("/api/chat", json={"message": result["text"], "use_langgraph": True,
                                             "session_id": session}).raise_for_status().json()
        assert not turn["tool_calls_executed"] and "pineapple" in turn["spoken_reply"].lower(), "Unexpected model response"
        speak(turn["spoken_reply"])
        print("Passed Deepgram recognition and synthesis, model reply, and LiveKit token issuance.")
    finally:
        try:
            client.delete("/api/history/" + session).raise_for_status()
        finally:
            client.post("/api/auth/logout").raise_for_status()


def verify(client: httpx.Client, *, voice: bool = False, model: bool = False, production_stores: bool = False):
    health = client.get("/health").raise_for_status().json()
    assert health["status"] == "healthy"
    assert "chat-input" in client.get("/").raise_for_status().text
    assert "submitChatTurn" in client.get("/static/app.js").raise_for_status().text
    persistence = client.get("/api/persistence/health").raise_for_status().json()
    assert persistence["status"] == "healthy"
    if production_stores:
        assert client.get("/api/livekit/status").json()["requires_auth"]
        index = client.get("/").text
        assert 'src="https://' not in index and "cdn.tailwindcss.com" not in index
        for asset in ("tailwind.css", "livekit-client.umd.js", "geist.woff2", "material-symbols-outlined.woff2"):
            assert len(client.get("/static/" + asset).raise_for_status().content) > 1000
        assert client.post("/api/chat", json={"message": "hello"}).status_code == 401
        assert client.get("/api/livekit/token").status_code == 401
        assert client.get("/api/persistence/health").headers["cache-control"] == "no-store"
        assert health["database_backend"] == "postgresql"
        assert persistence["checkpointer_backend"] == "PostgresSaver"
        assert persistence["redis_backend"] == "redis"
    print("Storage:", health["database_backend"], persistence["checkpointer_backend"], persistence["redis_backend"])

    session = "smoke-" + uuid.uuid4().hex
    if production_stores:
        # The CI database is disposable. Never create an account in the local demo.
        credentials = {"username": session, "password": secrets.token_urlsafe(20)}
        signup = client.post("/api/auth/signup", json=credentials).raise_for_status().json()
        client.post("/api/auth/logout", headers={"Authorization": "Bearer " + signup["token"]}).raise_for_status()
        login = client.post("/api/auth/login", json=credentials).raise_for_status().json()
        client.headers["Authorization"] = "Bearer " + login["token"]

    def chat(message, graph=False):
        payload = {"session_id": session, "message": message, "use_langgraph": graph}
        response = client.post("/api/chat", json=payload).raise_for_status().json()
        assert response["session_id"] == session and response["spoken_reply"]
        return response

    def synthesize(text):
        result = client.post("/api/tts", json={"text": text}).raise_for_status().json()
        assert result["success"] and result["format"] == "wav", result.get("error")
        audio = base64.b64decode(result["audio_base64"], validate=True)
        assert audio.startswith(b"RIFF") and len(audio) > 1000
        return audio

    def transcribe(audio):
        # Simulate the WebM/Opus upload made by Chromium's MediaRecorder.
        import av
        import io
        webm = io.BytesIO()
        with av.open(io.BytesIO(audio)) as source, av.open(webm, "w", format="webm") as container:
            encoder = container.add_stream("libopus", rate=48000)
            encoder.layout = "mono"
            for frame in source.decode(audio=0):
                for packet in encoder.encode(frame):
                    container.mux(packet)
            for packet in encoder.encode(None):
                container.mux(packet)
        files = {"file": ("question.webm", webm.getvalue(), "audio/webm")}
        transcript = client.post("/api/stt", files=files).raise_for_status().json()
        assert transcript["success"], transcript.get("error")
        return transcript["text"]

    if voice:
        assert client.get("/api/livekit/status").json()["local_voice"]
        question = transcribe(synthesize("What time is it?"))
        assert "time" in question.lower()
        turn = chat(question)
        assert turn["tool_calls_executed"][0]["tool"] == "get_current_time"
        print("Voice:", question, len(synthesize(turn["spoken_reply"])), "reply bytes")

    if model:
        assert health["llm_ready"] and client.get("/api/livekit/status").json()["local_voice"]
        prompt = "Repeat the word pineapple exactly once."
        if voice:
            prompt = transcribe(synthesize(prompt))
            assert "pineapple" in prompt.lower(), prompt
        response = chat(prompt)
        assert not response["tool_calls_executed"]
        assert "pineapple" in response["spoken_reply"].lower(), response["spoken_reply"]
        if voice:
            print("Spoken model response:", len(synthesize(response["spoken_reply"])), "reply bytes")
        print("Model:", response["model"])

    calc = chat("Calculate 19 + 23", graph=True)
    assert calc["tool_calls_executed"][0]["result"]["result"] == 42
    task = chat("Add a task smoke check")["tool_calls_executed"][0]["result"]
    assert task["success"]
    staged = chat("Delete task " + task["task_id"])
    assert staged["requires_confirmation"]
    decision = {"session_id": session, "approved": True}
    confirmation = client.post("/api/chat/confirm", json=decision).raise_for_status().json()
    assert confirmation["tool_calls_executed"][0]["result"]["success"]
    assert client.post("/api/chat/confirm", json=decision).json()["status"] == "not_found"
    assert chat("Show my pending tasks")["tool_calls_executed"][0]["result"]["count"] == 0
    path = "/api/history/" + session
    history = client.get(path).raise_for_status().json()
    assert history["count"] == 5 + int(voice) + int(model)
    assert client.delete(path).raise_for_status().json()["success"]
    assert client.get(path).json()["count"] == 0
    if production_stores:
        client.post("/api/auth/logout").raise_for_status()
        assert client.get("/api/auth/me").status_code == 401
    print("Passed LangGraph, tasks, confirmation, replay protection and history checks.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--voice", action="store_true", help="Include real Windows SAPI and Whisper")
    parser.add_argument("--model", action="store_true", help="Include a local model completion")
    parser.add_argument("--ci", action="store_true", help="Require PostgreSQL and Redis and create a disposable account")
    parser.add_argument("--live", action="store_true", help="Run billable Deepgram and model checks on a ready release")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run smoke checks without Python optimization.")
    if args.live and (args.ci or args.voice or args.model):
        parser.error("--live is a separate release check.")
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=90, trust_env=False) as client:
        if args.live:
            verify_live(client)
        else:
            verify(client, voice=args.voice, model=args.model, production_stores=args.ci)
