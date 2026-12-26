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
    sort_key: str = ""
    forwarded_from: str = ""
    attachment_label: str = ""
    attachment_local_path: str = ""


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


def _extract_attachment_info(msg: dict[str, Any]) -> tuple[str, str]:
    """Return (attachment_label, mxc_url) for the primary attachment if present."""
    attachments = msg.get("attachments") or []
    if not isinstance(attachments, list) or not attachments:
        return "", ""
    first = attachments[0] if isinstance(attachments[0], dict) else {}
    label = str(
        first.get("fileName")
        or first.get("mimeType")
        or first.get("type")
        or "media"
    ).strip()
    mxc_url = str(first.get("srcURL") or first.get("url") or first.get("mxcUrl") or "").strip()
    return label, mxc_url


def _extract_message_text(msg: dict[str, Any]) -> str:
    """Extract text body or synthesize a clean label for attachment-only messages."""
    text = str(msg.get("text") or msg.get("body") or "").strip()
    if text:
        return text
    label, _ = _extract_attachment_info(msg)
    if label:
        return f"[Attachment: {label}]"
    return ""


class BeeperClient:
    """Client for the local Beeper Desktop REST API /v1 (default http://127.0.0.1:23373)."""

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

    def mcp_endpoint_url(self) -> str:
        """Built-in Beeper Desktop Streamable HTTP MCP endpoint."""
        return f"{self.base_url}/v0/mcp"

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

    def _list_chats_paginated(self, client: httpx.Client, max_pages: int = 4, page_limit: int = 50) -> list[dict[str, Any]]:
        """Paginate GET /v1/chats using cursor tokens so active chats past #40 are never truncated."""
        all_chats: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cursor: Optional[str] = None

        for _ in range(max_pages):
            params: dict[str, Any] = {"limit": page_limit}
            if cursor:
                params["cursor"] = cursor
                params["direction"] = "before"
            resp = client.get(
                f"{self.base_url}/v1/chats",
                headers=self._headers(),
                params=params,
            )
            resp.raise_for_status()
            payload = resp.json()
            items = (
                payload.get("items") or payload.get("chats") or []
                if isinstance(payload, dict)
                else payload
            )
            if not isinstance(items, list) or not items:
                break
            added = 0
            for ch in items:
                if not isinstance(ch, dict):
                    continue
                cid = str(ch.get("id") or ch.get("chatID") or "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    all_chats.append(ch)
                    added += 1
            if not isinstance(payload, dict):
                break
            next_cursor = str(payload.get("oldestCursor") or payload.get("nextCursor") or "").strip()
            has_more = payload.get("hasMore")
            if not next_cursor or next_cursor == cursor or added == 0 or has_more is False:
                break
            cursor = next_cursor
        return all_chats

    def _fetch_chat_messages_paginated(
        self,
        client: httpx.Client,
        encoded_chat_id: str,
        cursor_info: Optional[dict[str, str]],
        max_pages: int = 4,
    ) -> tuple[list[dict[str, Any]], str]:
        """
        Fetch messages for one chat using Beeper /v1 cursor pagination.
        Returns (chronologically_ordered_messages, latest_newest_cursor_token).
        """
        collected: dict[str, dict[str, Any]] = {}
        latest_newest_cursor = ""
        saved_cursor_token = (cursor_info or {}).get("cursor_token", "").strip()
        saved_msg_id = (cursor_info or {}).get("last_message_id", "").strip()
        saved_sort_key = (cursor_info or {}).get("last_sort_key", "").strip()

        # Path 1: Forward cursor pagination (`direction="after"`) when we have a Beeper cursor token
        if saved_cursor_token:
            cursor = saved_cursor_token
            for _ in range(max_pages):
                resp = client.get(
                    f"{self.base_url}/v1/chats/{encoded_chat_id}/messages",
                    headers=self._headers(),
                    params={"limit": 50, "cursor": cursor, "direction": "after"},
                )
                if resp.status_code != 200:
                    break
                payload = resp.json()
                raw_msgs = (
                    payload.get("items") or payload.get("messages") or []
                    if isinstance(payload, dict)
                    else payload
                )
                if isinstance(payload, dict) and payload.get("newestCursor"):
                    latest_newest_cursor = str(payload["newestCursor"])
                if not isinstance(raw_msgs, list) or not raw_msgs:
                    break
                new_in_page = 0
                for m in raw_msgs:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or m.get("messageID") or "")
                    if mid and mid not in collected:
                        collected[mid] = m
                        new_in_page += 1
                if not isinstance(payload, dict):
                    break
                nxt = str(payload.get("newestCursor") or "").strip()
                has_more = payload.get("hasMore")
                if not nxt or nxt == cursor or new_in_page == 0 or has_more is False:
                    break
                cursor = nxt
            ordered = sorted(
                collected.values(),
                key=lambda m: (str(m.get("sortKey") or ""), str(m.get("timestamp") or "")),
            )
            return ordered, latest_newest_cursor or saved_cursor_token

        # Path 2: Latest page + backward pagination until saved_msg_id / saved_sort_key is found
        cursor_back: Optional[str] = None
        for page_idx in range(max_pages):
            params: dict[str, Any] = {"limit": 50}
            if cursor_back:
                params["cursor"] = cursor_back
                params["direction"] = "before"
            resp = client.get(
                f"{self.base_url}/v1/chats/{encoded_chat_id}/messages",
                headers=self._headers(),
                params=params,
            )
            if resp.status_code != 200:
                break
            payload = resp.json()
            raw_msgs = (
                payload.get("items") or payload.get("messages") or []
                if isinstance(payload, dict)
                else payload
            )
            if page_idx == 0 and isinstance(payload, dict) and payload.get("newestCursor"):
                latest_newest_cursor = str(payload["newestCursor"])
            if not isinstance(raw_msgs, list) or not raw_msgs:
                break
            found_boundary = False
            new_in_page = 0
            for m in raw_msgs:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("id") or m.get("messageID") or "")
                skey = str(m.get("sortKey") or "")
                if mid and mid not in collected:
                    collected[mid] = m
                    new_in_page += 1
                if (saved_msg_id and mid == saved_msg_id) or (
                    saved_sort_key and skey and skey <= saved_sort_key
                ):
                    found_boundary = True
            # On initial sync (no prior cursor) or once boundary is located, stop paging backward
            if cursor_info is None or found_boundary or not isinstance(payload, dict):
                break
            oldest = str(payload.get("oldestCursor") or "").strip()
            has_more = payload.get("hasMore")
            if not oldest or oldest == cursor_back or new_in_page == 0 or has_more is False:
                break
            cursor_back = oldest

        ordered = sorted(
            collected.values(),
            key=lambda m: (str(m.get("sortKey") or ""), str(m.get("timestamp") or "")),
        )
        return ordered, latest_newest_cursor

    def download_asset(self, mxc_url: str, client: Optional[httpx.Client] = None) -> str:
        """
        Download a Beeper mxc:// / localmxc:// attachment to local disk via POST /v1/assets/download.
        Returns the local file path/URL (srcUrl) or empty string if unavailable.
        """
        if not self.access_token or not mxc_url or not (
            mxc_url.startswith("mxc://") or mxc_url.startswith("localmxc://")
        ):
            return ""
        try:
            if client is not None:
                resp = client.post(
                    f"{self.base_url}/v1/assets/download",
                    headers=self._headers(),
                    json={"url": mxc_url},
                )
            else:
                with self._client(12.0) as tmp_client:
                    resp = tmp_client.post(
                        f"{self.base_url}/v1/assets/download",
                        headers=self._headers(),
                        json={"url": mxc_url},
                    )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return str(data.get("srcUrl") or data.get("srcURL") or data.get("path") or "").strip()
        except Exception:
            pass
        return ""

    def focus_draft(
        self,
        chat_id: str,
        draft_text: str,
        message_id: Optional[str] = None,
        attachment_path: Optional[str] = None,
    ) -> tuple[bool, str]:
        """
        Open the target chat inside Beeper Desktop and pre-fill the composer with `draftText`
        via POST /v1/focus. Strictly draft-only: never auto-sends outbound messages.
        """
        if not self.access_token:
            return False, "Missing Beeper access token (onelook-beeper-token)"
        if not chat_id or not draft_text.strip():
            return False, "Both chat_id and draft_text are required."
        body: dict[str, Any] = {
            "chatID": chat_id,
            "draftText": draft_text.strip(),
        }
        if message_id:
            body["messageID"] = message_id
        if attachment_path:
            body["draftAttachmentPath"] = attachment_path
        try:
            with self._client(6.0) as client:
                resp = client.post(
                    f"{self.base_url}/v1/focus",
                    headers=self._headers(),
                    json=body,
                )
            if 200 <= resp.status_code < 300:
                return True, "Opened draft in Beeper composer (not sent — review & send manually)."
            return False, f"Beeper /v1/focus returned HTTP {resp.status_code}"
        except Exception as exc:
            return False, f"Failed to focus Beeper draft ({exc.__class__.__name__})"

    def fetch_delta(
        self,
        db: Database,
        settings: AppSettings,
        skip_platforms: Optional[set[str]] = None,
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, dict[str, str]]]:
        """
        Pull only new messages newer than each chat's sync cursor using /v1 cursor pagination.
        Returns (new_messages, chat_snapshots, pending_cursors) WITHOUT writing cursors
        to SQLite so callers commit cursors atomically after persistence succeeds.
        """
        skip = skip_platforms or set()
        projects = db.list_projects()
        linked_chat_names = {
            name.lower()
            for p in projects
            for name in p.get("linked_chats", [])
        }

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []
        pending_cursors: dict[str, dict[str, str]] = {}

        with self._client(12.0) as client:
            acct_map = self._load_account_networks(client)
            chats = self._list_chats_paginated(client)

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

                if platform not in {"telegram_saved", "telegram", "whatsapp"} or platform in skip:
                    continue

                encoded_chat_id = quote(chat_id, safe="")
                cursor_info = db.get_sync_cursor_info(chat_id)
                ordered, newest_cursor_token = self._fetch_chat_messages_paginated(
                    client, encoded_chat_id, cursor_info
                )
                if not ordered:
                    continue

                saved_mid = (cursor_info or {}).get("last_message_id", "").strip()
                saved_skey = (cursor_info or {}).get("last_sort_key", "").strip()

                unseen: list[dict[str, Any]] = []
                if cursor_info is None:
                    unseen = ordered[-5:]
                elif cursor_info.get("cursor_token"):
                    # Forward cursor already returns strictly newer items; still dedupe boundary message
                    unseen = [
                        m
                        for m in ordered
                        if str(m.get("id") or m.get("messageID") or "") != saved_mid
                    ]
                else:
                    found_cursor = False
                    for m in ordered:
                        mid = str(m.get("id") or m.get("messageID") or "")
                        if mid == saved_mid:
                            found_cursor = True
                            continue
                        if found_cursor:
                            unseen.append(m)
                    if not found_cursor:
                        if saved_skey:
                            unseen = [
                                m
                                for m in ordered
                                if str(m.get("sortKey") or "") > saved_skey
                            ]
                        else:
                            unseen = ordered[-5:]

                latest_msg = ordered[-1]
                latest_id = str(latest_msg.get("id") or latest_msg.get("messageID") or "")
                latest_skey = str(latest_msg.get("sortKey") or "")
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
                    att_label, att_mxc = _extract_attachment_info(m)
                    att_local = ""
                    if att_mxc and settings.download_beeper_media:
                        att_local = self.download_asset(att_mxc, client=client)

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
                            sort_key=str(m.get("sortKey") or ""),
                            attachment_label=att_label,
                            attachment_local_path=att_local,
                        )
                    )
                if latest_id:
                    pending_cursors[chat_id] = {
                        "last_message_id": latest_id,
                        "cursor_token": newest_cursor_token,
                        "last_sort_key": latest_skey,
                    }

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
                chat_title = str(m.get("chatTitle") or m.get("chatID") or "Chat")
                # Fix: isSender means 'sent by me in any chat', NOT 'Saved Messages self-chat'
                is_saved = bool(m.get("isSavedMessages") or m.get("isSelfChat"))
                hits.append(
                    {
                        "chat_title": chat_title,
                        "sender_name": str(m.get("senderName") or m.get("senderID") or "Contact"),
                        "text": text,
                        "timestamp": str(m.get("timestamp") or ""),
                        "platform": normalize_platform(
                            str(m.get("accountID") or m.get("network") or ""),
                            chat_title,
                            is_saved,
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
    ) -> tuple[list[IncomingMessage], list[dict[str, Any]], dict[str, dict[str, str]]]:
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
                sort_key="000101",
                forwarded_from="Priya Nair",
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
                sort_key="000102",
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
                sort_key="000103",
            ),
        ]

        new_messages: list[IncomingMessage] = []
        chat_snapshots: list[dict[str, Any]] = []
        pending_cursors: dict[str, dict[str, str]] = {}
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
            pending_cursors[msg.chat_id] = {
                "last_message_id": msg.message_id,
                "cursor_token": "",
                "last_sort_key": msg.sort_key,
            }

        return new_messages, chat_snapshots, pending_cursors


def build_beeper_client(settings: AppSettings) -> BeeperClient:
    token = get_app_secret("onelook-beeper-token")
    return BeeperClient(settings.beeper_base_url, token)
