from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Coroutine, Optional
from zoneinfo import ZoneInfo

import httpx

from app.config import AppSettings, get_app_secret
from app.db import parse_iso, to_iso, utc_now
from app.integrations.beeper import IncomingMessage

ACTION_VERBS = (
    "action item",
    "please",
    "confirm",
    "send",
    "review",
    "check",
    "approve",
    "share",
    "follow up",
    "remind",
    "lock",
    "schedule",
    "sign",
    "need",
)
URGENT_HINTS = ("asap", "urgent", "today", "tomorrow", "friday", "thursday", "noon", "sla", "rollback", "deadline")


def _run_coro_safely(coro_factory: Callable[[], Coroutine[Any, Any, str]]) -> str:
    """Execute an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(coro_factory())).result(timeout=35)
    except RuntimeError:
        return asyncio.run(coro_factory())


def _extract_json_block(text: str) -> Optional[dict[str, Any]]:
    """Extract the first JSON object from an LLM response."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None


def _parse_time_expression(text: str, tz_name: str, base_start: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """
    Parse natural time expressions like 'tomorrow 10am to 11am', 'today 4pm',
    or '2026-11-18 14:30' into timezone-aware UTC (start, end) datetimes.
    """
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    now_local = datetime.now(tz)
    low = text.lower()

    iso_matches = re.findall(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", text)
    if iso_matches:
        start_local = datetime.strptime(
            f"{iso_matches[0][0]} {iso_matches[0][1]}", "%Y-%m-%d %H:%M"
        ).replace(tzinfo=tz)
        if len(iso_matches) >= 2:
            end_local = datetime.strptime(
                f"{iso_matches[1][0]} {iso_matches[1][1]}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=tz)
        else:
            end_local = start_local + timedelta(hours=1)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)

    if base_start is not None:
        target_date = base_start.astimezone(tz).date()
    elif "tomorrow" in low:
        target_date = (now_local + timedelta(days=1)).date()
    elif "today" in low:
        target_date = now_local.date()
    else:
        target_date = (now_local + timedelta(days=1)).date()

    time_matches = re.findall(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", low)
    parsed_hours: list[tuple[int, int]] = []
    for h_str, m_str, ampm in time_matches:
        hour = int(h_str)
        minute = int(m_str or 0)
        if not ampm and ":" not in text and hour > 23:
            continue
        # Avoid interpreting numbers like 'q4' or durations unless formatted as time
        if not ampm and m_str is None:
            continue
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            parsed_hours.append((hour, minute))

    if parsed_hours:
        sh, sm = parsed_hours[0]
        start_local = datetime(
            target_date.year, target_date.month, target_date.day, sh, sm, tzinfo=tz
        )
        if len(parsed_hours) >= 2:
            eh, em = parsed_hours[1]
            end_local = datetime(
                target_date.year, target_date.month, target_date.day, eh, em, tzinfo=tz
            )
            if end_local <= start_local:
                end_local = start_local + timedelta(hours=1)
        elif "30 min" in low or "30m" in low:
            end_local = start_local + timedelta(minutes=30)
        else:
            end_local = start_local + timedelta(hours=1)
    else:
        start_local = datetime(
            target_date.year, target_date.month, target_date.day, 10, 0, tzinfo=tz
        )
        end_local = start_local + timedelta(hours=1)

    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


class AIEngine:
    """
    AI orchestration layer supporting:
      1. Google Antigravity SDK (uses customer's Gemini AI Plus / Pro login)
      2. Gemini API Flash key (if explicitly configured in Keychain/Credential Manager)
      3. Deterministic zero-cost local fallback (for demo mode & offline reliability)
    """

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    def active_engine_name(self) -> str:
        if self.settings.demo_mode:
            return "local-fallback"
        if importlib.util.find_spec("google.antigravity") is not None:
            return "antigravity-flash"
        if get_app_secret("onelook-gemini-api-key"):
            return "gemini-api-flash"
        return "local-fallback"

    def _call_remote_json(self, system_prompt: str, user_prompt: str) -> tuple[Optional[dict[str, Any]], str]:
        """Try Antigravity SDK first, then Gemini API key; return (parsed_dict, engine_name)."""
        if self.settings.demo_mode:
            return None, "local-fallback"

        if importlib.util.find_spec("google.antigravity") is not None:
            try:
                from google.antigravity import Agent, LocalAgentConfig

                async def _ask() -> str:
                    cfg = LocalAgentConfig(
                        system_instructions=system_prompt
                        + "\nPrefer fast Gemini Flash reasoning. Respond strictly with valid JSON."
                    )
                    async with Agent(cfg) as agent:
                        resp = await agent.chat(user_prompt)
                        chunks: list[str] = []
                        async for tok in resp:
                            chunks.append(str(tok))
                        return "".join(chunks)

                raw = _run_coro_safely(_ask)
                parsed = _extract_json_block(raw)
                if parsed is not None:
                    return parsed, "antigravity-flash"
            except Exception:
                pass

        api_key = get_app_secret("onelook-gemini-api-key")
        if api_key:
            model = "gemini-2.5-flash" if "flash" in self.settings.ai_model_preference else "gemini-2.5-pro"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                with httpx.Client(timeout=20.0) as client:
                    resp = client.post(
                        url,
                        params={"key": api_key},
                        json={
                            "systemInstruction": {"parts": [{"text": system_prompt}]},
                            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                            "generationConfig": {"responseMimeType": "application/json"},
                        },
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    txt = data["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = _extract_json_block(txt)
                    if parsed is not None:
                        return parsed, "gemini-api-flash"
            except Exception:
                pass

        return None, "local-fallback"

    def consolidate_messages_batch(
        self,
        messages: list[IncomingMessage],
        contacts: list[dict[str, Any]],
        projects: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], str]:
        """
        Batch-analyze delta messages into follow-ups and project timeline events.
        Runs a single compact request to protect weekly Gemini AI Plus quotas.
        """
        if not messages:
            return {"follow_ups": [], "timeline_events": [], "chat_reply_flags": {}}, "skipped-no-delta"

        compact_msgs = [
            {
                "message_id": m.message_id,
                "chat_id": m.chat_id,
                "chat_title": m.chat_title,
                "platform": m.platform,
                "sender_name": m.sender_name,
                "timestamp": m.timestamp,
                "is_from_me": m.is_from_me,
                "text": m.text[:450],
            }
            for m in messages
        ]
        compact_contacts = [
            {"id": c["id"], "name": c["name"], "priority_tier": c["priority_tier"]}
            for c in contacts
        ]
        compact_projects = [
            {
                "id": p["id"],
                "name": p["name"],
                "keywords": p.get("keywords", []),
                "linked_chats": p.get("linked_chats", []),
            }
            for p in projects
        ]

        sys_prompt = (
            "You are OneLook's message triage engine. Given new WhatsApp and Telegram messages "
            "(including Telegram Saved Messages), VIP contacts, and tracked projects, return JSON with keys: "
            "'follow_ups' (list of {title, context_snippet, source_platform, chat_title, source_message_id, contact_id, project_id, urgency(1-3), due_hint, created_at}), "
            "'timeline_events' (list of {project_id, occurred_at, source_platform, actor_name, source_message_id, summary, raw_excerpt}), "
            "and 'chat_reply_flags' (dict mapping chat_id to boolean needs_reply)."
        )
        usr_prompt = json.dumps(
            {
                "messages": compact_msgs,
                "contacts": compact_contacts,
                "projects": compact_projects,
            }
        )
        remote_res, engine = self._call_remote_json(sys_prompt, usr_prompt)
        if remote_res is not None and "follow_ups" in remote_res:
            return remote_res, engine

        return self._local_consolidate(messages, contacts, projects), "local-fallback"

    def _match_contact(
        self, msg: IncomingMessage, contacts: list[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        low_sender = msg.sender_name.lower()
        low_chat = msg.chat_title.lower()
        low_handle = msg.sender_handle.lower()
        for c in contacts:
            cname = c["name"].lower()
            chandle = (c.get("handle") or "").lower()
            if cname in low_sender or cname in low_chat or (chandle and chandle == low_handle):
                return c
        return None

    def _match_project(
        self, msg: IncomingMessage, projects: list[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        hay = f"{msg.chat_title} {msg.text}".lower()
        for p in projects:
            if any(lc.lower() == msg.chat_title.lower() for lc in p.get("linked_chats", [])):
                return p
            if p["name"].lower() in hay:
                return p
            if any(kw.lower() in hay for kw in p.get("keywords", []) if kw):
                return p
        return None

    def _local_consolidate(
        self,
        messages: list[IncomingMessage],
        contacts: list[dict[str, Any]],
        projects: list[dict[str, Any]],
    ) -> dict[str, Any]:
        follow_ups: list[dict[str, Any]] = []
        timeline_events: list[dict[str, Any]] = []
        chat_reply_flags: dict[str, bool] = {}

        for msg in messages:
            contact = self._match_contact(msg, contacts)
            project = self._match_project(msg, projects)
            low = msg.text.lower()

            is_saved = msg.platform == "telegram_saved"
            has_action = is_saved or "?" in msg.text or any(v in low for v in ACTION_VERBS)
            needs_reply = (not msg.is_from_me) and ("?" in msg.text or any(v in low for v in ACTION_VERBS))
            chat_reply_flags[msg.chat_id] = bool(chat_reply_flags.get(msg.chat_id) or needs_reply or is_saved)

            if has_action:
                clean_title = re.sub(r"^(action item|todo|note|reminder):\s*", "", msg.text.strip(), flags=re.I)
                if len(clean_title) > 95:
                    clean_title = clean_title[:92].rstrip() + "..."
                urgency = 2
                if any(u in low for u in URGENT_HINTS) or (contact and contact["priority_tier"] == 1):
                    urgency = 3
                due_hint = "Saved note" if is_saved else ("Urgent" if urgency == 3 else "Follow up")
                follow_ups.append(
                    {
                        "title": clean_title,
                        "context_snippet": msg.text,
                        "source_platform": msg.platform,
                        "chat_title": msg.chat_title,
                        "source_message_id": msg.message_id,
                        "contact_id": contact["id"] if contact else None,
                        "project_id": project["id"] if project else None,
                        "urgency": urgency,
                        "due_hint": due_hint,
                        "created_at": msg.timestamp,
                    }
                )

            if project is not None:
                summary = msg.text.strip()
                if len(summary) > 160:
                    summary = summary[:157].rstrip() + "..."
                timeline_events.append(
                    {
                        "project_id": project["id"],
                        "occurred_at": msg.timestamp,
                        "source_platform": msg.platform,
                        "actor_name": msg.sender_name,
                        "source_message_id": msg.message_id,
                        "summary": summary,
                        "raw_excerpt": msg.text,
                    }
                )

        return {
            "follow_ups": follow_ups,
            "timeline_events": timeline_events,
            "chat_reply_flags": chat_reply_flags,
        }

    def draft_stale_checkin(self, project: dict[str, Any]) -> str:
        """Draft a polite, ready-to-send check-in message (strictly draft-only)."""
        owner = project.get("owner_name") or "team"
        first_name = owner.split()[0] if owner != "team" else "there"
        days = project.get("days_silent", 0)
        summary = project.get("latest_summary") or "our last checkpoint"

        sys_prompt = (
            "Draft a concise, friendly 2-sentence WhatsApp/Telegram check-in message asking for a "
            "project update. Return JSON: {\"draft\": \"...\"}."
        )
        usr_prompt = json.dumps(
            {
                "project": project["name"],
                "recipient": first_name,
                "days_silent": days,
                "last_known_status": summary,
            }
        )
        remote, _ = self._call_remote_json(sys_prompt, usr_prompt)
        if remote and isinstance(remote.get("draft"), str) and remote["draft"].strip():
            return remote["draft"].strip()

        return (
            f"Hi {first_name}, checking in on {project['name']} since it has been {days} days "
            f"since our last note ({summary}). Any fresh updates or blockers I can help unblock today?"
        )

    def run_chat_turn(
        self,
        user_message: str,
        context: dict[str, Any],
        history: list[dict[str, str]],
    ) -> dict[str, Any]:
        """
        Process a user prompt and return {reply, tool_action} where tool_action is optional:
          - {"action": "create_event", "title": ..., "start_at": ..., "end_at": ..., "location": ..., "notes": ...}
          - {"action": "update_event", "event_id": int, "title": ..., "start_at": ..., "end_at": ...}
          - {"action": "delete_event", "event_id": int}
          - {"action": "mark_followup_done", "followup_id": int}
        """
        sys_prompt = (
            "You are OneLook, a personal AI assistant managing WhatsApp/Telegram follow-ups, "
            "project timelines, and Google Calendar. Answer concisely and ground all facts strictly in the provided context. "
            "Never claim you sent a message to a third-party contact (draft only). "
            "Respond strictly as JSON with keys: 'reply' (string) and 'tool_action' (null or object with 'action' in "
            "['create_event', 'update_event', 'delete_event', 'mark_followup_done', 'log_project_update', 'search_messages'])."
        )
        usr_prompt = json.dumps(
            {
                "user_message": user_message,
                "history": history[-6:],
                "context": {
                    "projects": context.get("projects", []),
                    "follow_ups": context.get("follow_ups", [])[:8],
                    "priority_chats": context.get("priority_chats", [])[:6],
                    "calendar_events": context.get("calendar_events", [])[:12],
                    "timezone": self.settings.timezone,
                    "now_utc": to_iso(utc_now()),
                },
            }
        )
        remote, _ = self._call_remote_json(sys_prompt, usr_prompt)
        if remote and isinstance(remote.get("reply"), str):
            return {
                "reply": remote["reply"],
                "tool_action": remote.get("tool_action"),
            }

        return self._local_chat_turn(user_message, context)

    def _local_chat_turn(self, user_message: str, context: dict[str, Any]) -> dict[str, Any]:
        msg = user_message.strip()
        low = msg.lower()
        events = context.get("calendar_events", [])
        projects = context.get("projects", [])
        follow_ups = [f for f in context.get("follow_ups", []) if f.get("status") == "open"]

        # 1. Delete / Remove / Cancel calendar event
        if any(w in low for w in ("delete ", "remove ", "cancel ")) and (
            any(w in low for w in ("event", "meeting", "calendar", "call", "sync", "review", "check-in", "appointment", "hold"))
            or any(ev["title"].lower() in low for ev in events)
        ):
            target = self._match_event_from_text(low, events)
            if target:
                return {
                    "reply": f"Removed '{target['title']}' from your calendar.",
                    "tool_action": {"action": "delete_event", "event_id": target["id"]},
                }
            return {
                "reply": "Which calendar event should I remove? Try mentioning its title (for example: 'Remove Harbor Cutover Check-In').",
                "tool_action": None,
            }

        # 2. Edit / Reschedule / Move calendar event
        if any(w in low for w in ("reschedule", "move ", "edit ", "shift ", "change time")):
            target = self._match_event_from_text(low, events)
            if target:
                base_start = parse_iso(target["start_at"])
                new_start, new_end = _parse_time_expression(msg, self.settings.timezone, base_start=base_start)
                return {
                    "reply": f"Updated '{target['title']}' to {new_start.astimezone().strftime('%b %d %H:%M')}.",
                    "tool_action": {
                        "action": "update_event",
                        "event_id": target["id"],
                        "start_at": to_iso(new_start),
                        "end_at": to_iso(new_end),
                    },
                }
            return {
                "reply": "I couldn't match that event title in your upcoming calendar. Mention the event name and new time (e.g. 'Reschedule Atlas SLA Review to tomorrow 3pm').",
                "tool_action": None,
            }

        # 3. Add / Schedule / Book calendar event
        if any(w in low for w in ("add ", "schedule ", "book ", "create event", "create meeting")) and any(
            k in low for k in ("calendar", "meeting", "event", "appointment", "call", "sync", "dentist", "am", "pm", "tomorrow", "today", ":")
        ):
            start_utc, end_utc = _parse_time_expression(msg, self.settings.timezone)
            cleaned_title = re.sub(
                r"^(please\s+)?(add|schedule|book|create)(\s+an?)?(\s+calendar)?(\s+event|\s+meeting)?(\s+for|\s+called)?\s*",
                "",
                msg,
                flags=re.I,
            )
            cleaned_title = re.sub(
                r"\s+(on\s+)?(today|tomorrow)(\s+at.*)?$", "", cleaned_title, flags=re.I
            )
            cleaned_title = re.sub(
                r"\s+at\s+\d{1,2}(:\d{2})?\s*(am|pm)?(\s+to\s+\d{1,2}(:\d{2})?\s*(am|pm)?)?.*$",
                "",
                cleaned_title,
                flags=re.I,
            ).strip(" .,-")
            title = cleaned_title[:80].strip().capitalize() if cleaned_title else "Scheduled meeting"
            return {
                "reply": f"Added '{title}' to your calendar for {start_utc.astimezone().strftime('%b %d %H:%M')}.",
                "tool_action": {
                    "action": "create_event",
                    "title": title,
                    "start_at": to_iso(start_utc),
                    "end_at": to_iso(end_utc),
                    "location": "",
                    "notes": "Created via OneLook Assistant",
                },
            }

        # 4. Log project update ("Log update on Harbor Migration: vendor confirmed Saturday slot")
        if any(w in low for w in ("log update", "add update", "record update", "update project")) and ":" in msg:
            left_part, summary_part = msg.split(":", 1)
            summary_clean = summary_part.strip()
            matched_upd = None
            for p in projects:
                if p["name"].lower() in left_part.lower() or any(
                    kw.lower() in left_part.lower() for kw in p.get("keywords", []) if len(kw) > 2
                ):
                    matched_upd = p
                    break
            if matched_upd and summary_clean:
                return {
                    "reply": f"Logged timeline update on {matched_upd['name']}: {summary_clean}",
                    "tool_action": {
                        "action": "log_project_update",
                        "project_id": matched_upd["id"],
                        "summary": summary_clean,
                    },
                }

        # 5. Search messages ("Search messages for SLA", "What did Marcus say about rollout?")
        search_match = re.match(
            r"^(?:search(?:\s+messages|\s+chats)?\s+(?:for|about)|find\s+messages\s+(?:about|for)|what\s+did\s+\w+\s+say\s+about)\s+(.+)$",
            msg,
            flags=re.I,
        )
        if search_match:
            query_str = search_match.group(1).strip(" ?.!")
            if query_str:
                return {
                    "reply": f"Searching chats and project notes for '{query_str}'...",
                    "tool_action": {"action": "search_messages", "query": query_str},
                }

        # 6. Mark follow-up complete
        if any(w in low for w in ("mark done", "complete ", "finish ")) and follow_ups:
            for f in follow_ups:
                words = [w for w in f["title"].lower().split() if len(w) > 3]
                if any(w in low for w in words):
                    return {
                        "reply": f"Marked '{f['title']}' as done.",
                        "tool_action": {"action": "mark_followup_done", "followup_id": f["id"]},
                    }

        # 5. Project status / latest updates / stale check
        matched_proj = None
        for p in projects:
            if p["name"].lower() in low or any(kw.lower() in low for kw in p.get("keywords", []) if len(kw) > 2):
                matched_proj = p
                break
        if matched_proj or any(w in low for w in ("project", "latest update", "status", "timeline", "stale")):
            if matched_proj:
                stale_note = (
                    f" Warning: no updates for {matched_proj['days_silent']} days — consider prompting {matched_proj.get('owner_name') or 'the owner'}."
                    if matched_proj.get("is_stale")
                    else f" Updated {matched_proj['days_silent']}d ago."
                )
                return {
                    "reply": f"{matched_proj['name']}: {matched_proj['latest_summary']}{stale_note}",
                    "tool_action": None,
                }
            stale_list = [p for p in projects if p.get("is_stale")]
            lines = [f"- {p['name']} ({p['days_silent']}d ago): {p['latest_summary']}" for p in projects]
            if stale_list:
                lines.append(
                    f"Prompt needed: {', '.join(p['name'] for p in stale_list)} exceeded silence threshold."
                )
            return {"reply": "\n".join(lines), "tool_action": None}

        # 6. Follow-ups / Priorities / Chats
        if any(w in low for w in ("follow", "todo", "to-do", "priority", "vip", "saved", "urgent", "chat")):
            if not follow_ups:
                return {"reply": "All follow-ups are cleared right now.", "tool_action": None}
            top = follow_ups[:3]
            lines = ["Top ranked follow-ups:"]
            for idx, item in enumerate(top, start=1):
                lines.append(f"{idx}. {item['title']} ({item['priority_reason']})")
            return {"reply": "\n".join(lines), "tool_action": None}

        # 7. Calendar listing
        if any(w in low for w in ("calendar", "schedule", "today", "tomorrow", "agenda")):
            if not events:
                return {"reply": "Your calendar is clear right now.", "tool_action": None}
            lines = ["Upcoming schedule:"]
            for ev in events[:5]:
                dt = parse_iso(ev["start_at"])
                when = dt.astimezone().strftime("%b %d %H:%M") if dt else ev["start_at"]
                lines.append(f"- {when}: {ev['title']}")
            return {"reply": "\n".join(lines), "tool_action": None}

        return {
            "reply": (
                "I can check your VIP follow-ups, summarize project timelines (try 'Latest on Harbor Migration'), "
                "or manage your calendar (try 'Add Client Sync tomorrow 2pm to 3pm', 'Reschedule ...', or 'Remove ...')."
            ),
            "tool_action": None,
        }

    def _match_event_from_text(self, low_text: str, events: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for ev in events:
            if ev["title"].lower() in low_text:
                return ev
        best = None
        best_hits = 0
        for ev in events:
            tokens = [t for t in re.findall(r"[a-z0-9]+", ev["title"].lower()) if len(t) > 2]
            hits = sum(1 for t in tokens if t in low_text)
            if hits > best_hits:
                best_hits = hits
                best = ev
        return best if best_hits > 0 else None
