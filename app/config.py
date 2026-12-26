from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent

# Subscription-only architecture: OneLook uses your signed-in Google AI Plus/Pro
# Antigravity session (Antigravity Remote / Desktop skill or headless `agy -p`),
# never a separate billed Gemini API key.
SECRET_ENV_MAP: dict[str, str] = {
    "onelook-beeper-token": "ONELOOK_BEEPER_TOKEN",
    "onelook-telegram-bot-token": "ONELOOK_TELEGRAM_BOT_TOKEN",
    "onelook-telegram-api-id": "ONELOOK_TELEGRAM_API_ID",
    "onelook-telegram-api-hash": "ONELOOK_TELEGRAM_API_HASH",
    "onelook-gcal-token": "ONELOOK_GCAL_TOKEN",
}

_CHUNK_LIMIT = 900  # Stay safely below Windows CredWriteW 1,280 UTF-16 char ceiling.
_CHUNK_HEADER_PREFIX = "__ONELOOK_CHUNKED__:"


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
    telegram_mtproto_enabled: bool = False
    download_beeper_media: bool = False
    ai_model_preference: str = ""  # Blank uses active Antigravity subscription default model
    agy_cli_path: str = ""  # Blank auto-detects `agy` on PATH / standard install dirs
    ignore_muted_groups: bool = True
    ignore_readonly_channels: bool = True
    ignored_chats: list[str] = Field(default_factory=list)
    default_stale_days: int = 3
    timezone: str = "Asia/Singapore"
    calendar_ids: list[str] = Field(default_factory=lambda: ["primary"])
    calendar_sync_ttl_seconds: int = 300
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_tailscale_users: list[str] = Field(default_factory=list)


def load_settings() -> AppSettings:
    """Load non-secret settings from disk, falling back to safe defaults."""
    path = get_settings_path()
    if not path.exists():
        settings = AppSettings()
        save_settings(settings)
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        # Migrate legacy default "flash" from earlier MVP so `agy` uses subscription default
        if isinstance(raw, dict) and raw.get("ai_model_preference") == "flash":
            raw["ai_model_preference"] = ""
        return AppSettings.model_validate(raw)
    except Exception:
        return AppSettings()


def save_settings(settings: AppSettings) -> AppSettings:
    """Persist non-secret settings cleanly to data/settings.json."""
    path = get_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(settings.model_dump_json(indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return settings


def _keyring_get_raw(service_slug: str) -> str:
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


def _keyring_set_raw(service_slug: str, value: str) -> bool:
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
                value,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            return True
    try:
        import keyring

        keyring.set_password("onelook", service_slug, value)
        return True
    except Exception:
        return False


def _keyring_delete_raw(service_slug: str) -> bool:
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", service_slug],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    try:
        import keyring

        keyring.delete_password("onelook", service_slug)
        return True
    except Exception:
        return False


def get_app_secret(service_slug: str, env_var: Optional[str] = None) -> str:
    """
    Load a secret strictly into process memory from:
      1. Environment variable (if set),
      2. macOS Login Keychain / OS Keyring (with transparent chunk reassembly).
    Never prints, logs, or persists secrets in plaintext files.
    """
    mapped_env = env_var or SECRET_ENV_MAP.get(service_slug)
    if mapped_env:
        val = os.getenv(mapped_env, "").strip()
        if val and not val.startswith("<KEYCHAIN:") and not val.startswith("KEYCHAIN:"):
            return val

    raw = _keyring_get_raw(service_slug)
    if not raw:
        return ""
    if raw.startswith(_CHUNK_HEADER_PREFIX):
        try:
            count = int(raw[len(_CHUNK_HEADER_PREFIX) :].strip())
            parts: list[str] = []
            for idx in range(count):
                part = _keyring_get_raw(f"{service_slug}__part_{idx}")
                if not part:
                    return ""
                parts.append(part)
            return "".join(parts)
        except Exception:
            return ""
    return raw


def set_app_secret(service_slug: str, secret_value: str) -> bool:
    """
    Store or update a secret in the OS credential vault (macOS Keychain / Windows Credential Manager).
    Long secrets (> 900 chars, e.g., Google OAuth JSON) are automatically chunked to stay safely
    under Windows CredWriteW's 1,280 UTF-16 character limit.
    """
    clean = (secret_value or "").strip()
    if not clean:
        return False

    # Clean up any prior chunk header count if shrinking/updating
    prev = _keyring_get_raw(service_slug)
    prev_count = 0
    if prev.startswith(_CHUNK_HEADER_PREFIX):
        try:
            prev_count = int(prev[len(_CHUNK_HEADER_PREFIX) :].strip())
        except Exception:
            prev_count = 0

    if len(clean) <= _CHUNK_LIMIT:
        ok = _keyring_set_raw(service_slug, clean)
        if ok and prev_count > 0:
            for idx in range(prev_count):
                _keyring_delete_raw(f"{service_slug}__part_{idx}")
        return ok

    chunks = [clean[i : i + _CHUNK_LIMIT] for i in range(0, len(clean), _CHUNK_LIMIT)]
    for idx, chunk in enumerate(chunks):
        if not _keyring_set_raw(f"{service_slug}__part_{idx}", chunk):
            return False
    if not _keyring_set_raw(service_slug, f"{_CHUNK_HEADER_PREFIX}{len(chunks)}"):
        return False
    for idx in range(len(chunks), prev_count):
        _keyring_delete_raw(f"{service_slug}__part_{idx}")
    return True


def delete_app_secret(service_slug: str) -> bool:
    """Remove a secret (and any stored chunks) from the OS credential vault."""
    prev = _keyring_get_raw(service_slug)
    if prev.startswith(_CHUNK_HEADER_PREFIX):
        try:
            count = int(prev[len(_CHUNK_HEADER_PREFIX) :].strip())
            for idx in range(count):
                _keyring_delete_raw(f"{service_slug}__part_{idx}")
        except Exception:
            pass
    return _keyring_delete_raw(service_slug)


def check_app_secret(service_slug: str) -> tuple[bool, int]:
    """Return (exists, length) without exposing secret characters."""
    val = get_app_secret(service_slug)
    return (bool(val), len(val))
