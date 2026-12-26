from __future__ import annotations

import argparse
import asyncio
import importlib.util
from pathlib import Path
from typing import Any, Optional

from app.config import AppSettings, get_app_secret, get_data_dir
from app.db import Database, to_iso, utc_now
from app.integrations.beeper import IncomingMessage


class TelegramMTProtoClient:
    """
    Optional direct Telegram MTProto adapter (via `telethon`) for rich Saved Messages ingestion.
    Activates only when `settings.telegram_mtproto_enabled` is True, `telethon` is installed,
    and OS vault secrets `onelook-telegram-api-id` + `onelook-telegram-api-hash` exist.

    Unlocks forwarded-source provenance (`fwd_from` / `saved_from_peer`), full Saved Messages
    history, and native voice-note/media downloads without requiring Electron for Telegram.
    """

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else get_data_dir()
        self.session_base = self.data_dir / "telegram_user"
        self.session_file = self.data_dir / "telegram_user.session"

    def is_library_installed(self) -> bool:
        return importlib.util.find_spec("telethon") is not None

    def _credentials(self) -> tuple[Optional[int], str]:
        raw_id = get_app_secret("onelook-telegram-api-id")
        api_hash = get_app_secret("onelook-telegram-api-hash")
        try:
            api_id = int(raw_id) if raw_id else None
        except ValueError:
            api_id = None
        return api_id, api_hash

    def status(self, settings: AppSettings) -> dict[str, Any]:
        if not settings.telegram_mtproto_enabled:
            return {
                "enabled": False,
                "ready": False,
                "label": "Disabled (using Beeper Desktop for Telegram)",
            }
        if not self.is_library_installed():
            return {
                "enabled": True,
                "ready": False,
                "label": "Enabled, but `telethon` is not installed (`pip install telethon`)",
            }
        api_id, api_hash = self._credentials()
        if not api_id or not api_hash:
            return {
                "enabled": True,
                "ready": False,
                "label": "Missing vault keys: onelook-telegram-api-id / onelook-telegram-api-hash",
            }
        if not self.session_file.exists():
            return {
                "enabled": True,
                "ready": False,
                "label": "Run one-time login: `python -m app.integrations.telegram_mtproto --auth`",
            }
        return {
            "enabled": True,
            "ready": True,
            "label": "Direct Telegram MTProto (Saved Messages + provenance active)",
        }

    def is_ready(self, settings: AppSettings) -> bool:
        return bool(self.status(settings).get("ready"))

    def fetch_delta(
        self,
        db: Database,
        settings: AppSettings,
        limit: int = 40,
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, dict[str, str]]]:
        """Fetch unseen Telegram Saved Messages with forwarded-source provenance."""
        if not self.is_ready(settings):
            return [], [], {}
        api_id, api_hash = self._credentials()
        if not api_id or not api_hash:
            return [], [], {}
        return asyncio.run(self._fetch_saved_messages_async(db, settings, api_id, api_hash, limit))

    async def _fetch_saved_messages_async(
        self,
        db: Database,
        settings: AppSettings,
        api_id: int,
        api_hash: str,
        limit: int,
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, dict[str, str]]]:
        from telethon import TelegramClient

        chat_id = "tg-mtproto-saved"
        cursor_info = db.get_sync_cursor_info(chat_id)
        min_id = 0
        if cursor_info and cursor_info.get("last_message_id", "").isdigit():
            min_id = int(cursor_info["last_message_id"])

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []
        pending_cursors: dict[str, dict[str, str]] = {}

        media_dir = self.data_dir / "media"
        if settings.download_beeper_media:
            media_dir.mkdir(parents=True, exist_ok=True)

        async with TelegramClient(str(self.session_base), api_id, api_hash) as client:
            if not await client.is_user_authorized():
                return [], [], {}

            kwargs: dict[str, Any] = {"limit": limit if min_id > 0 else 8}
            if min_id > 0:
                kwargs["min_id"] = min_id
            raw_msgs = await client.get_messages("me", **kwargs)
            ordered = sorted(raw_msgs, key=lambda m: int(getattr(m, "id", 0)))
            if not ordered:
                return [], [], {}

            for msg in ordered:
                mid = str(msg.id)
                text = (getattr(msg, "message", None) or "").strip()
                att_label = ""
                att_local = ""
                if getattr(msg, "media", None) is not None:
                    file_obj = getattr(msg, "file", None)
                    att_label = str(
                        getattr(file_obj, "name", None)
                        or getattr(file_obj, "mime_type", None)
                        or "media"
                    )
                    if not text:
                        text = f"[Attachment: {att_label}]"
                    if settings.download_beeper_media:
                        try:
                            saved = await msg.download_media(file=str(media_dir))
                            if saved:
                                att_local = str(saved)
                        except Exception:
                            pass

                if not text:
                    continue

                fwd_from = ""
                fwd = getattr(msg, "fwd_from", None)
                if fwd is not None:
                    fwd_from = str(getattr(fwd, "from_name", None) or "").strip()
                    if not fwd_from:
                        peer = getattr(fwd, "saved_from_peer", None) or getattr(fwd, "from_id", None)
                        if peer is not None:
                            try:
                                ent = await client.get_entity(peer)
                                fwd_from = str(
                                    getattr(ent, "title", None)
                                    or " ".join(
                                        x
                                        for x in (
                                            getattr(ent, "first_name", None),
                                            getattr(ent, "last_name", None),
                                        )
                                        if x
                                    )
                                    or getattr(ent, "username", None)
                                    or ""
                                ).strip()
                            except Exception:
                                fwd_from = ""

                ts_dt = getattr(msg, "date", None)
                ts_iso = to_iso(ts_dt) if ts_dt is not None else to_iso(utc_now())
                display_text = f"[Forwarded from {fwd_from}] {text}" if fwd_from else text
                new_messages.append(
                    IncomingMessage(
                        message_id=f"tg-saved-{mid}",
                        chat_id=chat_id,
                        chat_title="Saved Messages",
                        platform="telegram_saved",
                        sender_name=fwd_from or "Saved Messages",
                        sender_handle="@self",
                        text=display_text,
                        timestamp=ts_iso,
                        is_from_me=True,
                        unread_count=1,
                        sort_key=f"{int(msg.id):012d}",
                        forwarded_from=fwd_from,
                        attachment_label=att_label,
                        attachment_local_path=att_local,
                    )
                )

            latest = ordered[-1]
            latest_ts = to_iso(latest.date) if getattr(latest, "date", None) else to_iso(utc_now())
            latest_preview = (
                new_messages[-1].text
                if new_messages
                else str(getattr(latest, "message", "") or "[Attachment]")
            )
            chat_snapshots.append(
                {
                    "chat_id": chat_id,
                    "chat_title": "Saved Messages",
                    "platform": "telegram_saved",
                    "unread_count": len(new_messages),
                    "last_message_preview": latest_preview,
                    "last_message_at": latest_ts,
                    "sender_handle": "@self",
                }
            )
            pending_cursors[chat_id] = {
                "last_message_id": str(latest.id),
                "cursor_token": "",
                "last_sort_key": f"{int(latest.id):012d}",
            }

        return new_messages, chat_snapshots, pending_cursors


def run_mtproto_auth() -> int:
    """Interactive one-time Telethon login storing session locally in data/telegram_user.session."""
    client_wrapper = TelegramMTProtoClient()
    if not client_wrapper.is_library_installed():
        print("[ERROR] `telethon` is not installed. Run: pip install telethon")
        return 1
    api_id, api_hash = client_wrapper._credentials()
    if not api_id or not api_hash:
        print(
            "[ERROR] Store Telegram API credentials first:\n"
            "  python -m app.cli secrets --set onelook-telegram-api-id\n"
            "  python -m app.cli secrets --set onelook-telegram-api-hash"
        )
        return 1

    from telethon import TelegramClient

    async def _login() -> None:
        async with TelegramClient(str(client_wrapper.session_base), api_id, api_hash) as tg:
            me = await tg.get_me()
            print(f"[OK] Signed into Telegram MTProto as {getattr(me, 'username', None) or getattr(me, 'first_name', 'user')}")
            print(f"[OK] Session stored at {client_wrapper.session_file}")

    asyncio.run(_login())
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OneLook optional direct Telegram MTProto helper")
    parser.add_argument("--auth", action="store_true", help="Run interactive Telegram user login")
    ns = parser.parse_args()
    if ns.auth:
        raise SystemExit(run_mtproto_auth())
