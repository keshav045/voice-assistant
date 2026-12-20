"""Initialize the ignored local Compose configuration without overwriting settings."""

import os
from pathlib import Path
import secrets

from dotenv import dotenv_values


def prepare(root: Path) -> None:
    target = root / ".env.production"
    if target.exists():
        print("Existing .env.production preserved.")
        return
    config = (root / ".env.production.example").read_text(encoding="utf-8")
    for key in ("POSTGRES_PASSWORD", "NEXUS_INTERNAL_API_KEY"):
        config = config.replace(key + "=\n", key + "=" + secrets.token_hex(32) + "\n")
    local = dotenv_values(root / ".env", interpolate=False)
    for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET",
                "DEEPGRAM_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY"):
        value = (local.get(key) or "").strip()
        if value and not any(c in value for c in "\r\n'$"):
            config = config.replace(key + "=\n", key + "='" + value + "'\n")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(config)
    print("Created .env.production. Check cloud settings before starting the stack.")


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parents[1])
