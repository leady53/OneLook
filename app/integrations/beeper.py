from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Optional
from urllib.parse import quote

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
    """Normalize Beeper network/accountID strings into OneLook platform tags."""
    net = (network_name or "").lower()
    title = (chat_title or "").strip().lower()
    saved_titles = {"saved messages", "notes to self", "note to self"}
    if "telegram" in net and (is_self_chat or title in saved_titles):
        return "telegram_saved"
    if "telegram" in net:
        return "telegram"
    if "whatsapp" in net:
        return "whatsapp"
    if is_self_chat or title in saved_titles:
        return "telegram_saved"
    return net or "whatsapp"


def _extract_message_text(msg: dict[str, Any]) -> str:
    """Extract text body or synthesize a clean label for attachment-only messages."""
    text = str(msg.get("text") or msg.get("body") or "").strip()
    if text:
        return text
    attachments = msg.get("attachments") or []
    if isinstance(attachments, list) and attachments:
        first = attachments[0] if isinstance(attachments[0], dict) else {}
        label = first.get("fileName") or first.get("mimeType") or first.get("type") or "media"
        return f"[Attachment: {label}]"
    return ""


class BeeperClient:
    """Client for the local Beeper Desktop REST API (default http://127.0.0.1:23373)."""

    def __init__(
        self,
        base_url: str,
        access_token: str = "",
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.transport = transport

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, transport=self.transport)

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def health_check(self) -> tuple[bool, str]:
        if not self.access_token:
            return False, "Missing Beeper access token (onelook-beeper-token)"
        try:
            with self._client(3.0) as client:
                resp = client.get(f"{self.base_url}/v1/info", headers=self._headers())
            if resp.status_code == 200:
                return True, "Connected to Beeper Desktop API"
            return False, f"Beeper API returned HTTP {resp.status_code}"
        except Exception as exc:
            return False, f"Beeper Desktop unreachable ({exc.__class__.__name__})"

    def _load_account_networks(self, client: httpx.Client) -> dict[str, str]:
        """Best-effort map of Beeper accountID -> network name via GET /v1/accounts."""
        mapping: dict[str, str] = {}
        try:
            resp = client.get(f"{self.base_url}/v1/accounts", headers=self._headers())
            if resp.status_code != 200:
                return mapping
            payload = resp.json()
            accounts = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(accounts, list):
                return mapping
            for acct in accounts:
                if not isinstance(acct, dict):
                    continue
                aid = str(acct.get("accountID") or acct.get("id") or "")
                net = str(acct.get("network") or acct.get("service") or aid)
                if aid:
                    mapping[aid] = net
        except Exception:
            pass
        return mapping

    def fetch_delta(
        self,
        db: Database,
        settings: AppSettings,
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, str]]:
        """
        Pull only new messages newer than each chat's sync cursor.
        Returns (new_messages, chat_snapshots, pending_cursors) WITHOUT writing cursors
        to SQLite so callers commit cursors only after persistence succeeds.
        """
        projects = db.list_projects()
        linked_chat_names = {
            name.lower()
            for p in projects
            for name in p.get("linked_chats", [])
        }

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []
        pending_cursors: dict[str, str] = {}

        with self._client(10.0) as client:
            acct_map = self._load_account_networks(client)
            chats_resp = client.get(
                f"{self.base_url}/v1/chats",
                headers=self._headers(),
                params={"limit": 40},
            )
            chats_resp.raise_for_status()
            payload = chats_resp.json()
            chats = (
                payload.get("items") or payload.get("chats") or []
                if isinstance(payload, dict)
                else payload
            )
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

                participants_obj = chat.get("participants") or {}
                participants_items = (
                    participants_obj.get("items")
                    if isinstance(participants_obj, dict)
                    else []
                ) or []
                participant_by_id: dict[str, dict[str, Any]] = {
                    str(p.get("id")): p
                    for p in participants_items
                    if isinstance(p, dict) and p.get("id")
                }

                account_id = str(chat.get("accountID") or "")
                network = str(chat.get("network") or acct_map.get(account_id) or account_id)
                is_self = bool(chat.get("isSelf") or chat.get("isSavedMessages")) or (
                    len(participants_items) > 0
                    and all(bool(p.get("isSelf")) for p in participants_items if isinstance(p, dict))
                )
                platform = normalize_platform(network, chat_title, is_self)

                if platform not in {"telegram_saved", "telegram", "whatsapp"}:
                    continue

                encoded_chat_id = quote(chat_id, safe="")
                msg_resp = client.get(
                    f"{self.base_url}/v1/chats/{encoded_chat_id}/messages",
                    headers=self._headers(),
                    params={"limit": 15},
                )
                if msg_resp.status_code != 200:
                    continue
                msg_payload = msg_resp.json()
                raw_msgs = (
                    msg_payload.get("items") or msg_payload.get("messages") or []
                    if isinstance(msg_payload, dict)
                    else msg_payload
                )
                if not isinstance(raw_msgs, list) or not raw_msgs:
                    continue

                cursor = db.get_sync_cursor(chat_id)
                ordered = sorted(
                    raw_msgs,
                    key=lambda m: (
                        str(m.get("sortKey") or ""),
                        str(m.get("timestamp") or ""),
                    ),
                )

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
                latest_text = _extract_message_text(latest_msg)
                latest_ts = str(latest_msg.get("timestamp") or to_iso(utc_now()))
                unread = int(chat.get("unreadCount") or 0)

                non_self_participant = next(
                    (
                        p
                        for p in participants_items
                        if isinstance(p, dict) and not p.get("isSelf")
                    ),
                    {},
                )
                snap_handle = str(
                    chat.get("senderHandle")
                    or non_self_participant.get("phoneNumber")
                    or non_self_participant.get("username")
                    or ""
                )

                chat_snapshots.append(
                    {
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                        "platform": platform,
                        "unread_count": unread,
                        "last_message_preview": latest_text,
                        "last_message_at": latest_ts,
                        "sender_handle": snap_handle,
                    }
                )

                for m in unseen:
                    mid = str(m.get("id") or m.get("messageID") or "")
                    text = _extract_message_text(m)
                    if not text or not mid:
                        continue
                    sender_id = str(m.get("senderID") or "")
                    participant = participant_by_id.get(sender_id, {})
                    sender_name = str(
                        m.get("senderName")
                        or participant.get("fullName")
                        or participant.get("username")
                        or chat_title
                    )
                    sender_handle = str(
                        participant.get("phoneNumber")
                        or participant.get("username")
                        or sender_id
                    )
                    is_from_me = bool(
                        m.get("isSender")
                        or m.get("isFromMe")
                        or participant.get("isSelf")
                    )
                    new_messages.append(
                        IncomingMessage(
                            message_id=mid,
                            chat_id=chat_id,
                            chat_title=chat_title,
                            platform=platform,
                            sender_name=sender_name,
                            sender_handle=sender_handle,
                            text=text,
                            timestamp=str(m.get("timestamp") or to_iso(utc_now())),
                            is_from_me=is_from_me,
                            unread_count=unread,
                        )
                    )
                if latest_id:
                    pending_cursors[chat_id] = latest_id

        return new_messages, chat_snapshots, pending_cursors

    def search_messages(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Query Beeper's live full-text search endpoint GET /v1/messages/search."""
        if not self.access_token or not query.strip():
            return []
        try:
            with self._client(6.0) as client:
                resp = client.get(
                    f"{self.base_url}/v1/messages/search",
                    headers=self._headers(),
                    params={"query": query.strip(), "limit": limit},
                )
            if resp.status_code != 200:
                return []
            payload = resp.json()
            items = (
                payload.get("items") or payload.get("messages") or []
                if isinstance(payload, dict)
                else payload
            )
            if not isinstance(items, list):
                return []
            hits: list[dict[str, Any]] = []
            for m in items[:limit]:
                if not isinstance(m, dict):
                    continue
                text = _extract_message_text(m)
                if not text:
                    continue
                hits.append(
                    {
                        "chat_title": str(m.get("chatTitle") or m.get("chatID") or "Chat"),
                        "sender_name": str(m.get("senderName") or m.get("senderID") or "Contact"),
                        "text": text,
                        "timestamp": str(m.get("timestamp") or ""),
                        "platform": normalize_platform(
                            str(m.get("accountID") or m.get("network") or ""),
                            str(m.get("chatTitle") or ""),
                            bool(m.get("isSender")),
                        ),
                    }
                )
            return hits
        except Exception:
            return []


class DemoBeeperProvider:
    """Produces deterministic delta messages once per cursor without prematurely committing cursors."""

    def fetch_delta(
        self, db: Database
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, str]]:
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
        pending_cursors: dict[str, str] = {}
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
            pending_cursors[msg.chat_id] = msg.message_id

        return new_messages, chat_snapshots, pending_cursors


def build_beeper_client(settings: AppSettings) -> BeeperClient:
    token = get_app_secret("onelook-beeper-token")
    return BeeperClient(settings.beeper_base_url, token)
