"""Audio recording, speech-to-text (Whisper), and text-to-speech (TTS) engine."""

import io
import logging
import os
import re
import subprocess
import threading
import time
from typing import Optional, Tuple

try:
    import numpy as np
except ImportError:
    np = None

try:
    import scipy.io.wavfile as wavfile
except ImportError:
    wavfile = None

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None
import httpx
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("voice_assistant.voice")

DEFAULT_SAMPLERATE = 16000
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")


def extract_inline_tool_calls(text: str) -> list[dict]:
    """Parse leaked XML or bracket-stripped <tool_call><function=...> blocks into {tool, args} dicts."""
    if not text:
        return []
    calls: list[dict] = []
    seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

    def _add_call(tool_name: str, args: dict) -> None:
        name = (tool_name or "").strip()
        if not name:
            return
        sig = (name, tuple(sorted((str(k), str(v)) for k, v in (args or {}).items())))
        if sig in seen:
            return
        seen.add(sig)
        calls.append({"tool": name, "args": args})

    for tc_inner in re.findall(r"<tool_call>([\s\S]*?)(?:</tool_call>|$)", text, flags=re.IGNORECASE):
        trimmed = tc_inner.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                import json as _json
                obj = _json.loads(trimmed)
                fn_block = obj.get("function") if isinstance(obj.get("function"), dict) else {}
                fn_name = obj.get("name") or (fn_block.get("name") if fn_block else None) or (obj.get("function") if isinstance(obj.get("function"), str) else None)
                fn_args = obj.get("arguments") or obj.get("parameters") or obj.get("args") or fn_block.get("arguments") or {}
                if isinstance(fn_args, str):
                    fn_args = _json.loads(fn_args)
                if fn_name and isinstance(fn_args, dict):
                    _add_call(str(fn_name), fn_args)
                    continue
            except Exception:
                pass
        fn_match = re.search(r"<function=([a-zA-Z0-9_]+)>([\s\S]*?)(?:</function>|$)", tc_inner, flags=re.IGNORECASE)
        if fn_match:
            fn_name, fn_body = fn_match.group(1), fn_match.group(2)
            args = {
                k.strip(): v.strip()
                for k, v in re.findall(r"<parameter=([a-zA-Z0-9_]+)>([\s\S]*?)(?:</parameter>|$)", fn_body, flags=re.IGNORECASE)
            }
            _add_call(fn_name, args)

    for fn_name, fn_body in re.findall(r"<function=([a-zA-Z0-9_]+)>([\s\S]*?)(?:</function>|$)", text, flags=re.IGNORECASE):
        args = {
            k.strip(): v.strip()
            for k, v in re.findall(r"<parameter=([a-zA-Z0-9_]+)>([\s\S]*?)(?:</parameter>|$)", fn_body, flags=re.IGNORECASE)
        }
        _add_call(fn_name, args)

    for fn_name, fn_body in re.findall(r"\btool_call\s+function=([a-zA-Z0-9_]+)\s+([\s\S]*?)(?:/function|/tool_call|$)", text, flags=re.IGNORECASE):
        args = {
            k.strip(): v.strip()
            for k, v in re.findall(r"\bparameter=([a-zA-Z0-9_]+)\s+([\s\S]*?)(?=\s+/parameter\b)", fn_body, flags=re.IGNORECASE)
        }
        _add_call(fn_name, args)

    return calls


def strip_model_markup(text: str) -> str:
    """Remove leaked model reasoning (<think>) and inline tool-call XML/bracket-stripped tags."""
    if not text:
        return ""
    clean = str(text)
    clean = re.sub(r"<think>[\s\S]*?</think>", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<think>[\s\S]*$", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<tool_call>[\s\S]*?</tool_call>", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<tool_call>[\s\S]*$", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<function=[^>]*>[\s\S]*?(?:</function>|$)", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"</?(?:tool_call|function|parameter|think)[^>]*>", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\btool_call\s+function=[a-zA-Z0-9_]+\b[\s\S]*?(?:/tool_call|$)", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\bfunction=[a-zA-Z0-9_]+\s+parameter=[a-zA-Z0-9_]+\b[\s\S]*?(?:/function|$)", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def clean_spoken_text(text: str) -> str:
    """Clean text for natural speech synthesis by removing markdown and formatting artifacts."""
    if not text:
        return ""
    clean = strip_model_markup(text)
    if not clean:
        return ""
    # Remove markdown headers, bold, italics, links, backticks
    clean = re.sub(r"#+\s*", "", clean)
    clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean)
    clean = re.sub(r"\*([^*]+)\*", r"\1", clean)
    clean = re.sub(r"`([^`]+)`", r"\1", clean)
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
    clean = re.sub(r"https?://\S+", "", clean)
    clean = re.sub(r"[-*]\s+", "", clean)
    # Remove emojis and stray artifacts while preserving spoken math/currency symbols (+, =, %, $, /)
    clean = re.sub(r"[^\w\s.,!?'\":\-+=%$/()&]", "", clean)
    # Normalize spaces
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def record_audio_push_to_talk(stop_event: threading.Event, samplerate: int = DEFAULT_SAMPLERATE):
    """Record audio from the default microphone until stop_event is set."""
    if stop_event.is_set() and np is not None:
        return np.zeros((0, 1), dtype=np.int16)
    if sd is None or np is None:
        logger.warning("sounddevice or numpy not available in this environment.")
        return np.zeros((0, 1), dtype=np.int16) if np is not None else None

    audio_frames = []

    def callback(indata, frames, time_info, status):
        if status:
            logger.debug(f"Input stream status: {status}")
        audio_frames.append(indata.copy())

    with sd.InputStream(samplerate=samplerate, channels=1, dtype="int16", callback=callback):
        while not stop_event.is_set():
            time.sleep(0.05)

    if not audio_frames:
        return np.zeros((0, 1), dtype=np.int16)

    return np.concatenate(audio_frames, axis=0)


def calibrate_ambient_noise(duration: float = 0.5, samplerate: int = DEFAULT_SAMPLERATE) -> float:
    """Measure the background ambient noise level in RMS amplitude."""
    if sd is None or np is None:
        return 300.0

    samples = int(duration * samplerate)
    rec = sd.rec(samples, samplerate=samplerate, channels=1, dtype="int16")
    sd.wait()
    rms = np.sqrt(np.mean(rec.astype(np.float32) ** 2))
    return float(rms)


def record_audio_vad(
    silence_timeout: float = 1.3,
    samplerate: int = DEFAULT_SAMPLERATE,
    max_duration: float = 20.0,
    stop_event: Optional[threading.Event] = None
):
    """Record audio automatically using Voice Activity Detection (silence detection).
    
    Begins recording when speech is detected and stops after silence_timeout seconds of silence.
    """
    if sd is None or np is None:
        return np.zeros((0, 1), dtype=np.int16) if np is not None else None
    chunk_duration = 0.1  # 100ms chunks
    chunk_samples = int(chunk_duration * samplerate)
    
    # Calibrate ambient noise
    ambient_rms = calibrate_ambient_noise(0.4, samplerate=samplerate)
    threshold = max(600.0, ambient_rms * 2.2)

    audio_frames = []
    is_speaking = False
    silence_elapsed = 0.0
    start_time = time.time()

    with sd.InputStream(samplerate=samplerate, channels=1, dtype="int16") as stream:
        while True:
            if stop_event and stop_event.is_set():
                break
            if time.time() - start_time > max_duration:
                break

            chunk, _ = stream.read(chunk_samples)
            chunk_rms = np.sqrt(np.mean(chunk.astype(np.float32) ** 2))

            if chunk_rms > threshold:
                is_speaking = True
                silence_elapsed = 0.0
                audio_frames.append(chunk)
            elif is_speaking:
                audio_frames.append(chunk)
                silence_elapsed += chunk_duration
                if silence_elapsed >= silence_timeout:
                    # User finished speaking
                    break
            else:
                # Still waiting for speech to begin
                time.sleep(0.01)

    if not audio_frames:
        return np.zeros((0, 1), dtype=np.int16)

    return np.concatenate(audio_frames, axis=0)


def transcribe_audio(audio_data, samplerate: int = DEFAULT_SAMPLERATE) -> str:
    """Transcribe audio numpy array into text using OpenAI Whisper."""
    if audio_data is None or wavfile is None:
        return ""

    if hasattr(audio_data, "size") and audio_data.size == 0:
        return ""

    # Check for empty audio / silence
    max_amp = np.max(np.abs(audio_data))
    if max_amp < 300:
        return ""

    # Convert PCM to in-memory WAV
    buf = io.BytesIO()
    wavfile.write(buf, samplerate, audio_data)
    buf.name = "input_speech.wav"
    buf.seek(0)

    from agent.llm_config import is_openai_api_key, resolve_deepgram_api_key

    deepgram_key = resolve_deepgram_api_key()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    has_openai = is_openai_api_key(openai_key)

    if not deepgram_key and not has_openai:
        logger.warning("Neither DEEPGRAM_API_KEY nor OpenAI API key is configured for CLI STT.")
        return ""

    if deepgram_key:
        stt_model = os.environ.get("DEEPGRAM_REST_STT_MODEL", "nova-3").strip() or "nova-3"
        try:
            resp = httpx.post(
                f"https://api.deepgram.com/v1/listen?model={stt_model}&smart_format=true&language=en",
                headers={
                    "Authorization": f"Token {deepgram_key}",
                    "Content-Type": "audio/wav",
                },
                content=buf.getvalue(),
                timeout=20.0,
            )
            if resp.status_code < 400:
                data = resp.json()
                alts = data.get("results", {}).get("channels", [{}])[0].get("alternatives", [{}])
                text = (alts[0].get("transcript") or "").strip() if alts else ""
                if text or not has_openai:
                    return text
            else:
                logger.warning(f"Deepgram STT error ({resp.status_code}): {resp.text[:200]}")
        except Exception as e:
            logger.error(f"Deepgram STT error: {e}")

    if has_openai:
        try:
            buf.seek(0)
            client = OpenAI(api_key=openai_key)
            tr = client.audio.transcriptions.create(model="whisper-1", file=buf, language="en")
            return (tr.text or "").strip()
        except Exception as e:
            logger.error(f"OpenAI Whisper STT error: {e}")
    return ""


def speak_text(text: str, voice: str = "aura-2-andromeda-en", use_openai: bool = True) -> None:
    """Speak text aloud via Deepgram Aura REST TTS, OpenAI TTS-1 fallback, or Windows Speech."""
    clean = clean_spoken_text(text)
    if not clean:
        return

    if sd is None or np is None:
        logger.info(f"[Spoken]: {clean}")
        return

    from agent.llm_config import is_openai_api_key, resolve_deepgram_api_key

    deepgram_key = resolve_deepgram_api_key()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    has_openai = is_openai_api_key(openai_key)

    tts_model = voice if (voice or "").startswith("aura-") else (
        os.environ.get("DEEPGRAM_TTS_MODEL", "aura-2-andromeda-en").strip() or "aura-2-andromeda-en"
    )
    if deepgram_key:
        try:
            resp = httpx.post(
                f"https://api.deepgram.com/v1/speak?model={tts_model}&encoding=linear16&sample_rate=24000&container=none",
                headers={
                    "Authorization": f"Token {deepgram_key}",
                    "Content-Type": "application/json",
                },
                json={"text": clean},
                timeout=20.0,
            )
            if resp.status_code < 400 and resp.content:
                audio_array = np.frombuffer(resp.content, dtype=np.int16)
                sd.play(audio_array, samplerate=24000)
                sd.wait()
                return
            logger.warning(f"Deepgram Aura TTS HTTP {resp.status_code}; checking fallbacks.")
        except Exception as e:
            logger.warning(f"Deepgram Aura TTS playback failed: {e}.")

    if use_openai and has_openai:
        try:
            oai_voice = voice if voice in {"alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer"} else os.environ.get("OPENAI_TTS_VOICE", "alloy")
            client = OpenAI(api_key=openai_key)
            response = client.audio.speech.create(
                model="tts-1",
                voice=oai_voice,
                input=clean,
                response_format="pcm",
            )
            audio_array = np.frombuffer(response.content, dtype=np.int16)
            sd.play(audio_array, samplerate=24000)
            sd.wait()
            return
        except Exception as e:
            logger.warning(f"OpenAI TTS playback failed: {e}. Falling back to Windows speech.")

    # Fallback: Windows Speech Synthesis (.NET System.Speech / SAPI)
    try:
        escaped = clean.replace("'", "''").replace('"', '')
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            f"Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{escaped}')"
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        logger.error(f"Windows TTS fallback error: {e}")
