from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx

from app.config import AppSettings, get_app_secret
from app.db import Database, to_iso, utc_now


@dataclass
class IncomingMessage:
    message_id: str
    chat_id: str
    chat_title: str
    platform: str  # "telegram_saved" | "telegram" | "whatsapp"
    sender_name: str
    sender_handle: str
    text: str
    timestamp: str
    is_from_me: bool = False
    unread_count: int = 1


def normalize_platform(network_name: str, chat_title: str, is_self_chat: bool) -> str:
    """Normalize Beeper network identifiers into OneLook platform tags."""
    net = (network_name or "").lower()
    title = (chat_title or "").strip().lower()
    if "telegram" in net and (is_self_chat or title in {"saved messages", "notes to self"}):
        return "telegram_saved"
    if "telegram" in net:
        return "telegram"
    if "whatsapp" in net:
        return "whatsapp"
    if is_self_chat or title == "saved messages":
        return "telegram_saved"
    return net or "whatsapp"


class BeeperClient:
    """Client for the local Beeper Desktop REST API (default http://127.0.0.1:23373)."""

    def __init__(self, base_url: str, access_token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def health_check(self) -> tuple[bool, str]:
        if not self.access_token:
            return False, "Missing Beeper access token (onelook-beeper-token)"
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(f"{self.base_url}/v1/info", headers=self._headers())
            if resp.status_code == 200:
                return True, "Connected to Beeper Desktop API"
            return False, f"Beeper API returned HTTP {resp.status_code}"
        except Exception as exc:
            return False, f"Beeper Desktop unreachable ({exc.__class__.__name__})"

    def fetch_delta(
        self,
        db: Database,
        settings: AppSettings,
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]]]:
        """
        Pull only new messages newer than each chat's sync cursor.
        Filters out muted/non-whitelisted group noise before AI processing.
        """
        projects = db.list_projects()
        linked_chat_names = {
            name.lower()
            for p in projects
            for name in p.get("linked_chats", [])
        }

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []

        with httpx.Client(timeout=10.0) as client:
            chats_resp = client.get(
                f"{self.base_url}/v1/chats",
                headers=self._headers(),
                params={"limit": 40},
            )
            chats_resp.raise_for_status()
            payload = chats_resp.json()
            chats = payload.get("items") or payload.get("chats") or payload or []
            if not isinstance(chats, list):
                chats = []

            for chat in chats:
                chat_id = str(chat.get("id") or chat.get("chatID") or "")
                if not chat_id:
                    continue
                chat_title = str(chat.get("title") or chat.get("name") or "Chat")
                is_muted = bool(chat.get("isMuted") or chat.get("muted"))
                is_group = str(chat.get("type") or chat.get("chatType") or "").lower() == "group"
                if (
                    settings.ignore_muted_groups
                    and is_group
                    and is_muted
                    and chat_title.lower() not in linked_chat_names
                ):
                    continue

                network = str(chat.get("network") or chat.get("accountID") or "")
                is_self = bool(chat.get("isSelf") or chat.get("isSavedMessages"))
                platform = normalize_platform(network, chat_title, is_self)

                if platform not in {"telegram_saved", "telegram", "whatsapp"}:
                    continue

                msg_resp = client.get(
                    f"{self.base_url}/v1/chats/{chat_id}/messages",
                    headers=self._headers(),
                    params={"limit": 15},
                )
                if msg_resp.status_code != 200:
                    continue
                msg_payload = msg_resp.json()
                raw_msgs = msg_payload.get("items") or msg_payload.get("messages") or msg_payload or []
                if not isinstance(raw_msgs, list) or not raw_msgs:
                    continue

                cursor = db.get_sync_cursor(chat_id)
                ordered = sorted(
                    raw_msgs,
                    key=lambda m: str(m.get("timestamp") or m.get("sortKey") or ""),
                )

                # Skip historical backlog on first live sync unless explicitly unseen,
                # keeping strictly the latest few messages per thread.
                unseen: list[dict[str, Any]] = []
                if cursor is None:
                    unseen = ordered[-3:]
                else:
                    found_cursor = False
                    for m in ordered:
                        mid = str(m.get("id") or m.get("messageID") or "")
                        if mid == cursor:
                            found_cursor = True
                            continue
                        if found_cursor:
                            unseen.append(m)
                    if not found_cursor:
                        unseen = ordered[-3:]

                latest_msg = ordered[-1]
                latest_id = str(latest_msg.get("id") or latest_msg.get("messageID") or "")
                latest_text = str(latest_msg.get("text") or latest_msg.get("body") or "")
                latest_ts = str(latest_msg.get("timestamp") or to_iso(utc_now()))
                unread = int(chat.get("unreadCount") or 0)

                chat_snapshots.append(
                    {
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                        "platform": platform,
                        "unread_count": unread,
                        "last_message_preview": latest_text,
                        "last_message_at": latest_ts,
                        "sender_handle": str(chat.get("senderHandle") or ""),
                    }
                )

                for m in unseen:
                    mid = str(m.get("id") or m.get("messageID") or "")
                    text = str(m.get("text") or m.get("body") or "").strip()
                    if not text or not mid:
                        continue
                    new_messages.append(
                        IncomingMessage(
                            message_id=mid,
                            chat_id=chat_id,
                            chat_title=chat_title,
                            platform=platform,
                            sender_name=str(m.get("senderName") or chat_title),
                            sender_handle=str(m.get("senderID") or ""),
                            text=text,
                            timestamp=str(m.get("timestamp") or to_iso(utc_now())),
                            is_from_me=bool(m.get("isSender") or m.get("isFromMe")),
                            unread_count=unread,
                        )
                    )
                if latest_id:
                    db.set_sync_cursor(chat_id, latest_id)

        return new_messages, chat_snapshots


class DemoBeeperProvider:
    """Produces deterministic delta messages once per cursor so demo consolidations work offline."""

    def fetch_delta(
        self, db: Database
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]]]:
        now = utc_now()
        demo_stream = [
            IncomingMessage(
                message_id="demo-msg-saved-101",
                chat_id="demo-tg-saved",
                chat_title="Saved Messages",
                platform="telegram_saved",
                sender_name="Saved Messages",
                sender_handle="@self",
                text="Action item: Send Project Atlas pilot invoice draft to Priya before Friday 3pm.",
                timestamp=to_iso(now - timedelta(minutes=18)),
                is_from_me=True,
                unread_count=1,
            ),
            IncomingMessage(
                message_id="demo-msg-wa-102",
                chat_id="demo-wa-marcus",
                chat_title="Marcus Chen",
                platform="whatsapp",
                sender_name="Marcus Chen",
                sender_handle="@marcus_c",
                text="Quick update on Project Atlas: legal cleared the Singapore rollout schedule, let's lock kick-off date.",
                timestamp=to_iso(now - timedelta(minutes=11)),
                is_from_me=False,
                unread_count=3,
            ),
            IncomingMessage(
                message_id="demo-msg-tg-103",
                chat_id="demo-tg-liam",
                chat_title="Liam Tan",
                platform="telegram",
                sender_name="Liam Tan",
                sender_handle="@liamtan",
                text="Updated Q4 Board Deck appendix slide 9 with APAC pipeline figures. Ready for your review.",
                timestamp=to_iso(now - timedelta(minutes=5)),
                is_from_me=False,
                unread_count=2,
            ),
        ]

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []
        for msg in demo_stream:
            cursor = db.get_sync_cursor(msg.chat_id)
            if cursor == msg.message_id:
                continue
            new_messages.append(msg)
            chat_snapshots.append(
                {
                    "chat_id": msg.chat_id,
                    "chat_title": msg.chat_title,
                    "platform": msg.platform,
                    "unread_count": msg.unread_count,
                    "last_message_preview": msg.text,
                    "last_message_at": msg.timestamp,
                    "sender_handle": msg.sender_handle,
                }
            )
            db.set_sync_cursor(msg.chat_id, msg.message_id)

        return new_messages, chat_snapshots


def build_beeper_client(settings: AppSettings) -> BeeperClient:
    token = get_app_secret("onelook-beeper-token")
    return BeeperClient(settings.beeper_base_url, token)
