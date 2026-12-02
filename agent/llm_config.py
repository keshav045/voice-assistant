"""Unified LLM provider configuration supporting OpenAI API, OpenRouter (Nemotron 3 Ultra), and NVIDIA NIM."""

from __future__ import annotations

import os
from typing import Any, Dict

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

DEFAULT_NEMOTRON_OPENROUTER_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
DEFAULT_NEMOTRON_NIM_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_OPENAI_MODEL = "gpt-4o"


def _is_placeholder_key(val: str) -> bool:
    clean = (val or "").strip()
    return not clean or clean.startswith("your-") or clean in {"ollama", "dummy", "none"}


def is_openai_api_key(val: str) -> bool:
    """Return True only for genuine standard OpenAI API keys (`sk-...`, excluding OpenRouter `sk-or-`)."""
    clean = (val or "").strip()
    return clean.startswith("sk-") and not clean.startswith("sk-or-") and not _is_placeholder_key(clean)


def resolve_deepgram_api_key() -> str:
    """Return the configured Deepgram API key, or empty string if unset/placeholder."""
    val = os.environ.get("DEEPGRAM_API_KEY", "").strip()
    return "" if _is_placeholder_key(val) else val


def resolve_llm_config() -> Dict[str, Any]:
    """Resolve active LLM endpoint, model, API key, fallback OpenAI key, and headers.

    Supports:
    - OpenRouter (`https://openrouter.ai/api/v1`, Nemotron 3 Ultra `:free`)
    - NVIDIA NIM (`https://integrate.api.nvidia.com/v1`, Nemotron 3 Ultra)
    - Standard OpenAI API (`https://api.openai.com/v1`, e.g. `gpt-4o`, `gpt-4o-mini`)
    """
    explicit_provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
    explicit_base = os.environ.get("OPENAI_BASE_URL", "").strip()
    explicit_model = os.environ.get("OPENAI_MODEL", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    nvidia_key = os.environ.get("NVIDIA_API_KEY", "").strip()

    real_openai_key = openai_key if is_openai_api_key(openai_key) else ""

    # Determine provider priority: explicit base URL -> explicit LLM_PROVIDER -> key/model heuristics
    if explicit_base:
        base_url = explicit_base
        low_base = base_url.lower()
        if "api.openai.com" in low_base:
            provider = "openai"
        elif "integrate.api.nvidia.com" in low_base:
            provider = "nvidia_nim"
        elif "openrouter.ai" in low_base:
            provider = "openrouter"
        else:
            provider = "openai_compatible"
    elif explicit_provider in {"openai", "oai"}:
        provider = "openai"
        base_url = DEFAULT_OPENAI_BASE_URL
    elif explicit_provider in {"nvidia", "nvidia_nim", "nim"}:
        provider = "nvidia_nim"
        base_url = DEFAULT_NVIDIA_NIM_BASE_URL
    elif explicit_provider == "openrouter":
        provider = "openrouter"
        base_url = DEFAULT_OPENROUTER_BASE_URL
    elif not _is_placeholder_key(openrouter_key) or openai_key.startswith("sk-or-"):
        provider = "openrouter"
        base_url = DEFAULT_OPENROUTER_BASE_URL
    elif not _is_placeholder_key(nvidia_key) or openai_key.startswith("nvapi-"):
        provider = "nvidia_nim"
        base_url = DEFAULT_NVIDIA_NIM_BASE_URL
    elif real_openai_key or explicit_model.lower().startswith(("gpt-", "o1", "o3", "o4")):
        provider = "openai"
        base_url = DEFAULT_OPENAI_BASE_URL
    else:
        provider = "openrouter"
        base_url = DEFAULT_OPENROUTER_BASE_URL

    if explicit_model:
        model = explicit_model
    elif provider == "openai":
        model = DEFAULT_OPENAI_MODEL
    elif provider == "nvidia_nim":
        model = DEFAULT_NEMOTRON_NIM_MODEL
    elif provider == "openrouter":
        model = DEFAULT_NEMOTRON_OPENROUTER_MODEL
    else:
        model = DEFAULT_OPENAI_MODEL

    api_key = ""
    if provider == "openai":
        api_key = real_openai_key or ("" if _is_placeholder_key(openai_key) else openai_key)
    elif provider == "nvidia_nim":
        if not _is_placeholder_key(nvidia_key):
            api_key = nvidia_key
        elif not _is_placeholder_key(openai_key) and not real_openai_key:
            api_key = openai_key
        elif openai_key.startswith("nvapi-"):
            api_key = openai_key
    elif provider == "openrouter":
        if not _is_placeholder_key(openrouter_key):
            api_key = openrouter_key
        elif openai_key.startswith("sk-or-"):
            api_key = openai_key
        elif not _is_placeholder_key(openai_key) and not real_openai_key:
            api_key = openai_key
    else:
        api_key = "" if _is_placeholder_key(openai_key) else openai_key

    # Clean edge case: user set generic OPENAI_API_KEY (not sk-or- and not nvapi-) without OPENAI_BASE_URL
    if not api_key and not explicit_base and not _is_placeholder_key(openai_key):
        api_key = openai_key

    default_headers: Dict[str, str] = {}
    if provider == "openrouter":
        default_headers = {
            "HTTP-Referer": os.environ.get("OPENROUTER_SITE_URL", "https://nexus-voice.local"),
            "X-Title": os.environ.get("OPENROUTER_APP_NAME", "Nexus AI Voice Assistant"),
        }

    return {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "openai_api_key": real_openai_key,
        "nvidia_api_key": ("" if _is_placeholder_key(nvidia_key) else nvidia_key) or (openai_key if openai_key.startswith("nvapi-") else ""),
        "configured": bool(api_key),
        "default_headers": default_headers,
    }


def llm_extra_body(provider: str) -> Dict[str, Any]:
    """Disable hidden reasoning tokens by default on OpenRouter and NVIDIA NIM for lower latency."""
    if os.environ.get("NEMOTRON_REASONING", "false").strip().lower() in {"1", "true", "yes", "on"}:
        return {}
    prov = (provider or "").strip().lower()
    if prov == "openrouter":
        return {"reasoning": {"enabled": False}}
    if prov == "nvidia_nim":
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return {}


def require_llm_config() -> Dict[str, Any]:
    """Return resolved LLM config or raise a clear configuration error when credentials are missing."""
    cfg = resolve_llm_config()
    if not cfg["configured"]:
        raise RuntimeError(
            "LLM API key is required (OpenAI API, OpenRouter Nemotron 3 Ultra, or NVIDIA NIM). "
            "Set OPENAI_API_KEY (or OPENROUTER_API_KEY / NVIDIA_API_KEY) along with OPENAI_BASE_URL and OPENAI_MODEL."
        )
    return cfg
