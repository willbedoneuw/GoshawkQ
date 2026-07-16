"""
Configuration loader for GoshawkQ.

Reads settings from environment variables and an optional `.env` file that
sits next to this module. No third-party dependency (python-dotenv) is
required; a tiny parser handles the `.env` file.

Nothing secret is hard-coded here. All secrets come from the environment.
"""

from __future__ import annotations

import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Populate os.environ from a simple KEY=VALUE .env file.

    Existing environment variables always win over the file, so the file is
    only a convenience for local runs. Lines starting with '#' and blank lines
    are ignored. Surrounding quotes on the value are stripped.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            f"Set it in the environment or in a .env file (see .env.example)."
        )
    return value


def _int(name: str, default: int | None = None) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        if default is None:
            raise RuntimeError(f"Missing required integer env variable: {name}")
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Env variable {name} must be an integer, got {raw!r}") from exc


class Config:
    """Resolved configuration. Instantiated once in main.py."""

    def __init__(self) -> None:
        # --- Telegram application credentials (from https://my.telegram.org) ---
        self.API_ID: int = _int("API_ID")
        self.API_HASH: str = _require("API_HASH")

        # --- Control bot (a normal Bot API bot; uses long polling) ---
        self.BOT_TOKEN: str = _require("BOT_TOKEN")
        # The only Telegram user allowed to talk to the bot.
        self.OWNER_ID: int = _int("OWNER_ID")

        # --- TDLib ---
        # Optional explicit path to libtdjson.so / .dylib / tdjson.dll.
        # If empty, the library is auto-discovered (see tdjson.find_library).
        self.TDJSON_PATH: str = os.environ.get("TDJSON_PATH", "").strip()
        # TDLib internal log verbosity (0 = fatal only ... 1 = errors, higher = noisier).
        self.TDLIB_VERBOSITY: int = _int("TDLIB_VERBOSITY", 1)

        # --- Storage ---
        # Root directory that holds one sub-directory per logged-in account.
        self.SESSIONS_DIR: Path = Path(
            os.environ.get("SESSIONS_DIR", str(BASE_DIR / "data" / "accounts"))
        ).resolve()

        # --- Behaviour tuning (safe defaults; rarely changed) ---
        # Max seconds we are willing to wait for the server's resend timeout
        # before giving up on the "wait then resend to reach SMS" strategy.
        self.MAX_RESEND_WAIT: int = _int("MAX_RESEND_WAIT", 180)
        # How long (seconds) to wait for the account to reach "Ready" during a
        # session-restore test before declaring the restore failed.
        self.RESTORE_TIMEOUT: int = _int("RESTORE_TIMEOUT", 45)
        # Device labels reported to Telegram (cosmetic).
        self.DEVICE_MODEL: str = os.environ.get("DEVICE_MODEL", "GoshawkQ Test")
        self.APP_VERSION: str = os.environ.get("APP_VERSION", "0.1.0")

    def ensure_dirs(self) -> None:
        self.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
