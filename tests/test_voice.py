"""Tests for voice recording, speech-to-text, and audio playback."""

import threading
import numpy as np
import pytest

from agent.voice import clean_spoken_text, record_audio_push_to_talk, transcribe_audio, DEFAULT_SAMPLERATE


def test_clean_spoken_text():
    # Markdown headers, bold, italics, backticks, links
    raw = "### **India** vs *New Zealand* match! [Link](https://cricinfo.com) `score: 200`."
    cleaned = clean_spoken_text(raw)
    assert "**" not in cleaned
    assert "###" not in cleaned
    assert "`" not in cleaned
    assert "https://" not in cleaned
    assert "India vs New Zealand match! Link score: 200." == cleaned


def test_clean_spoken_text_empty():
    assert clean_spoken_text("") == ""
    assert clean_spoken_text(None) == ""


def test_strip_model_markup_and_inline_tool_call_extraction():
    from agent.voice import extract_inline_tool_calls, strip_model_markup

    xml_leak = (
        "<think>Let me check cricket live score</think>"
        "<tool_call>\n<function=web_search>\n<parameter=max_results>\n5\n</parameter>\n"
        "<parameter=query>\nIndia vs New Zealand cricket live score today December 2025\n</parameter>\n"
        "</function>\n</tool_call>\n"
    )
    assert clean_spoken_text(xml_leak) == ""
    assert strip_model_markup(f"{xml_leak} India scored 246.") == "India scored 246."

    bracket_stripped = (
        "tool_call function=web_search parameter=max_results 5 /parameter "
        "parameter=query India vs New Zealand cricket live score today December 2025 /parameter /function /tool_call"
    )
    assert clean_spoken_text(bracket_stripped) == ""

    parsed = extract_inline_tool_calls(xml_leak)
    assert parsed == [{
        "tool": "web_search",
        "args": {
            "max_results": "5",
            "query": "India vs New Zealand cricket live score today December 2025",
        },
    }]

    parsed_bare = extract_inline_tool_calls(bracket_stripped)
    assert parsed_bare == [{
        "tool": "web_search",
        "args": {
            "max_results": "5",
            "query": "India vs New Zealand cricket live score today December 2025",
        },
    }]


def test_transcribe_silent_audio():
    # Silent audio below threshold should return empty string without failing
    silent_audio = np.zeros(DEFAULT_SAMPLERATE, dtype=np.int16)
    res = transcribe_audio(silent_audio)
    assert res == ""


def test_push_to_talk_stop_event(monkeypatch):
    # Already cancelled recordings must never open a real microphone.
    from unittest.mock import Mock
    device = Mock()
    monkeypatch.setattr("agent.voice.sd", device)
    stop_event = threading.Event()
    stop_event.set()
    audio = record_audio_push_to_talk(stop_event)
    assert isinstance(audio, np.ndarray)
    assert audio.shape == (0, 1)
    device.InputStream.assert_not_called()
