from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_ENV_MAP: dict[str, str] = {
    "onelook-beeper-token": "ONELOOK_BEEPER_TOKEN",
    "onelook-telegram-bot-token": "ONELOOK_TELEGRAM_BOT_TOKEN",
    "onelook-gemini-api-key": "ONELOOK_GEMINI_API_KEY",
}


def get_data_dir() -> Path:
    """Return the runtime data directory, creating it if needed."""
    env_dir = os.getenv("ONELOOK_DATA_DIR", "").strip()
    path = Path(env_dir) if env_dir else (BASE_DIR / "data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_db_path() -> Path:
    """Return path to the SQLite state database."""
    return get_data_dir() / "onelook.db"


def get_settings_path() -> Path:
    """Return path to non-secret JSON settings."""
    return get_data_dir() / "settings.json"


class AppSettings(BaseModel):
    """Non-secret configuration persisted in data/settings.json."""

    beeper_base_url: str = "http://127.0.0.1:23373"
    demo_mode: bool = True
    scheduled_sync_enabled: bool = False
    scheduled_sync_times: list[str] = Field(
        default_factory=lambda: ["09:00", "13:00", "18:00"]
    )
    telegram_chat_id: str = ""
    ai_model_preference: str = "flash"
    ignore_muted_groups: bool = True
    default_stale_days: int = 3
    timezone: str = "Asia/Singapore"


def load_settings() -> AppSettings:
    """Load non-secret settings from disk, falling back to safe defaults."""
    path = get_settings_path()
    if not path.exists():
        settings = AppSettings()
        save_settings(settings)
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return AppSettings.model_validate(raw)
    except Exception:
        return AppSettings()


def save_settings(settings: AppSettings) -> AppSettings:
    """Persist non-secret settings cleanly to data/settings.json."""
    path = get_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return settings


def get_app_secret(service_slug: str, env_var: Optional[str] = None) -> str:
    """
    Load a secret strictly into process memory from:
      1. Environment variable (if set),
      2. macOS Login Keychain (darwin),
      3. OS Keyring via `keyring` (Windows Credential Manager / Keychain).
    Never prints, logs, or persists secrets in plaintext files.
    """
    mapped_env = env_var or SECRET_ENV_MAP.get(service_slug)
    if mapped_env:
        val = os.getenv(mapped_env, "").strip()
        if val and not val.startswith("<KEYCHAIN:") and not val.startswith("KEYCHAIN:"):
            return val

    if sys.platform == "darwin":
        try:
            secret = subprocess.check_output(
                ["/usr/bin/security", "find-generic-password", "-s", service_slug, "-w"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if secret:
                return secret
        except Exception:
            pass

    try:
        import keyring

        val = (keyring.get_password("onelook", service_slug) or "").strip()
        if val:
            return val
    except Exception:
        pass

    return ""


def set_app_secret(service_slug: str, secret_value: str) -> bool:
    """
    Store or update a secret in the OS credential vault (macOS Keychain / Windows Credential Manager).
    """
    clean = (secret_value or "").strip()
    if not clean:
        return False

    if sys.platform == "darwin":
        account = os.environ.get("USER", "onelook")
        res = subprocess.run(
            [
                "/usr/bin/security",
                "add-generic-password",
                "-U",
                "-a",
                account,
                "-s",
                service_slug,
                "-w",
                clean,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            return True

    try:
        import keyring

        keyring.set_password("onelook", service_slug, clean)
        return True
    except Exception:
        return False


def check_app_secret(service_slug: str) -> tuple[bool, int]:
    """Return (exists, length) without exposing secret characters."""
    val = get_app_secret(service_slug)
    return (bool(val), len(val))
