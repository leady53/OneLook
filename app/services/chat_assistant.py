from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.config import load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import build_beeper_client
from app.integrations.gcal import CalendarService
from app.models import ToolActionPayload

_MUTATION_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "create_event": ("add", "schedule", "book", "create", "set up", "put on"),
    "update_event": ("reschedule", "move", "edit", "shift", "change", "update"),
    "delete_event": ("delete", "remove", "cancel", "drop", "clear"),
    "mark_followup_done": ("done", "complete", "finish", "check off", "close", "resolve"),
    "log_project_update": ("log", "record", "update", "add update", "note"),
}


def _user_explicitly_requested_action(user_message: str, action_kind: str) -> bool:
    """
    Indirect prompt-injection guard: never allow an LLM-returned mutating tool_action
    to run unless the user's own message contains explicit intent for that action type.
    """
    keywords = _MUTATION_INTENT_KEYWORDS.get(action_kind)
    if not keywords:
        return True
    low = (user_message or "").lower()
    return any(kw in low for kw in keywords)


class ChatAssistantService:
    """Executes conversational queries and validated calendar/project/search tool actions."""

    def __init__(self, db: Database, calendar: CalendarService) -> None:
        self.db = db
        self.calendar = calendar

    def handle_message(self, message: str, history: list[dict[str, str]]) -> dict[str, Any]:
        settings = load_settings()
        ai = AIEngine(settings)
        context = {
            "projects": self.db.list_projects(),
            "follow_ups": self.db.list_follow_ups(include_done=True),
            "priority_chats": self.db.list_priority_chats(),
            "calendar_events": self.calendar.list_events(force_sync=False),
        }
        result = ai.run_chat_turn(message, context, history)
        reply = str(result.get("reply") or "")
        raw_action = result.get("tool_action")
        executed_action: dict[str, Any] | None = None
        mutated = False

        if isinstance(raw_action, dict):
            try:
                action = ToolActionPayload.model_validate(raw_action)
            except ValidationError:
                return {
                    "reply": reply or "I couldn't validate the requested action parameters safely.",
                    "executed_action": None,
                    "mutated": False,
                }

            kind = action.action
            if kind != "search_messages" and not _user_explicitly_requested_action(message, kind):
                return {
                    "reply": (
                        f"{reply}\n\n[Safety guard] Blocked an unrequested '{kind}' action "
                        "because your prompt did not explicitly request that change."
                    ).strip(),
                    "executed_action": {"action": "blocked", "attempted": kind},
                    "mutated": False,
                }

            if kind == "create_event" and action.start_at and action.end_at:
                created = self.calendar.create_event(
                    title=str(action.title or "Scheduled Event"),
                    start_at=str(action.start_at),
                    end_at=str(action.end_at),
                    location=str(action.location or ""),
                    notes=str(action.notes or "Added by OneLook Assistant"),
                )
                executed_action = {"action": "create_event", "event": created}
                mutated = True
                if created.get("conflicts"):
                    names = ", ".join(c["title"] for c in created["conflicts"])
                    reply = f"{reply}\nNote: overlaps with {names}."
            elif kind == "update_event" and action.event_id is not None:
                updated = self.calendar.update_event(
                    int(action.event_id),
                    title=action.title,
                    start_at=action.start_at,
                    end_at=action.end_at,
                    location=action.location,
                    notes=action.notes,
                )
                if updated:
                    executed_action = {"action": "update_event", "event": updated}
                    mutated = True
                    if updated.get("conflicts"):
                        names = ", ".join(c["title"] for c in updated["conflicts"])
                        reply = f"{reply}\nNote: overlaps with {names}."
            elif kind == "delete_event" and action.event_id is not None:
                removed = self.calendar.delete_event(int(action.event_id))
                if removed:
                    executed_action = {"action": "delete_event", "event": removed}
                    mutated = True
            elif kind == "mark_followup_done" and action.followup_id is not None:
                updated_fu = self.db.patch_follow_up(int(action.followup_id), status="done")
                if updated_fu:
                    executed_action = {"action": "mark_followup_done", "follow_up": updated_fu}
                    mutated = True
            elif kind == "log_project_update" and action.project_id is not None:
                summary = str(action.summary or "").strip()
                if summary:
                    proj = self.db.log_project_update(
                        project_id=int(action.project_id),
                        summary=summary,
                        actor_name="Assistant chat log",
                        source_platform="manual",
                    )
                    if proj:
                        executed_action = {"action": "log_project_update", "project": proj}
                        mutated = True
            elif kind == "search_messages":
                query = str(action.query or "").strip()
                hits: list[dict[str, Any]] = []
                if not settings.demo_mode:
                    hits.extend(build_beeper_client(settings).search_messages(query, limit=6))
                local_hits = self.db.search_local_messages(query, limit=6)
                seen_keys = {(h.get("chat_title"), str(h.get("text", ""))[:80]) for h in hits}
                for lh in local_hits:
                    k = (lh.get("chat_title"), str(lh.get("text", ""))[:80])
                    if k not in seen_keys:
                        seen_keys.add(k)
                        hits.append(lh)
                executed_action = {"action": "search_messages", "query": query, "hits": hits}
                if hits:
                    lines = [f"Matches for '{query}':"]
                    for h in hits[:5]:
                        lines.append(f"- [{h['chat_title']}] {h['sender_name']}: {h['text']}")
                    reply = "\n".join(lines)
                else:
                    reply = f"No messages or project notes matched '{query}'."

        return {
            "reply": reply,
            "executed_action": executed_action,
            "mutated": mutated,
        }
