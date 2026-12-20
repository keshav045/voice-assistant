"""Unified LLM provider configuration supporting OpenAI API, OpenRouter (Nemotron 3 Ultra), and NVIDIA NIM."""

from __future__ import annotations

import os
from typing import Any, Dict
from urllib.parse import urlsplit

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

DEFAULT_NEMOTRON_OPENROUTER_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
DEFAULT_NEMOTRON_NIM_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_OPENAI_MODEL = "gpt-4o"


def model_name_is_secret(value: str) -> bool:
    """Model names are public in health responses and are sent to providers."""
    name = value.strip().strip("'\"").strip()
    if not name:
        return False
    if name.lower().startswith(("sk-", "nvapi-", "bearer ")):
        return True
    return any(name == os.getenv(key, "").strip() for key in (
        "OPENAI_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "DEEPGRAM_API_KEY",
        "LIVEKIT_API_SECRET", "NEXUS_INTERNAL_API_KEY",
    ))


def livekit_credentials() -> tuple[str, str, str]:
    """Ignore empty keys and the placeholders shipped with .env.example."""
    def value(name: str) -> str:
        raw = os.getenv(name, "").strip().strip('"\'').strip()
        if raw.startswith(("your-", "your_")) or raw == "APIxxxxxxx" or "your-project.livekit.cloud" in raw:
            return ""
        return raw

    return value("LIVEKIT_URL"), value("LIVEKIT_API_KEY"), value("LIVEKIT_API_SECRET")


def _is_placeholder_key(val: str) -> bool:
    clean = (val or "").strip()
    return not clean or clean.lower().startswith(("your-", "your_", "sk-your-", "nvapi-your-", "sk-or-your-")) or clean.lower() in {"ollama", "dummy", "none"}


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
    if model_name_is_secret(explicit_model):
        raise ValueError("OPENAI_MODEL must be a model ID or blank. Remove the credential from this field.")
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    nvidia_key = os.environ.get("NVIDIA_API_KEY", "").strip()

    real_openai_key = openai_key if is_openai_api_key(openai_key) else ""

    # Determine provider priority: explicit base URL -> explicit LLM_PROVIDER -> key/model heuristics
    if explicit_provider == "tools":
        provider = "tools"
        base_url = ""
    elif explicit_base:
        base_url = explicit_base
        host = urlsplit(base_url).hostname
        if host == "api.openai.com":
            provider = "openai"
        elif host == "integrate.api.nvidia.com":
            provider = "nvidia_nim"
        elif host == "openrouter.ai":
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
        api_key = real_openai_key
    elif provider == "nvidia_nim":
        if not _is_placeholder_key(nvidia_key):
            api_key = nvidia_key
        elif openai_key.startswith("nvapi-") and not _is_placeholder_key(openai_key):
            api_key = openai_key
    elif provider == "openrouter":
        if not _is_placeholder_key(openrouter_key):
            api_key = openrouter_key
        elif openai_key.startswith("sk-or-") and not _is_placeholder_key(openai_key):
            api_key = openai_key
    elif provider == "openai_compatible":
        api_key = "" if _is_placeholder_key(openai_key) else openai_key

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
        "nvidia_api_key": ("" if _is_placeholder_key(nvidia_key) else nvidia_key) or (openai_key if openai_key.startswith("nvapi-") and not _is_placeholder_key(openai_key) else ""),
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
