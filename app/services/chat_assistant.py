from __future__ import annotations

from typing import Any

from app.config import load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import build_beeper_client
from app.integrations.gcal import CalendarService


class ChatAssistantService:
    """Executes conversational queries and calendar/project/search tool actions."""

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
            "calendar_events": self.calendar.list_events(),
        }
        result = ai.run_chat_turn(message, context, history)
        reply = result.get("reply", "")
        action = result.get("tool_action")
        executed_action: dict[str, Any] | None = None
        mutated = False

        if isinstance(action, dict):
            kind = action.get("action")
            if kind == "create_event":
                created = self.calendar.create_event(
                    title=str(action.get("title") or "Scheduled Event"),
                    start_at=str(action.get("start_at")),
                    end_at=str(action.get("end_at")),
                    location=str(action.get("location") or ""),
                    notes=str(action.get("notes") or "Added by OneLook Assistant"),
                )
                executed_action = {"action": "create_event", "event": created}
                mutated = True
                if created.get("conflicts"):
                    names = ", ".join(c["title"] for c in created["conflicts"])
                    reply = f"{reply}\nNote: overlaps with {names}."
            elif kind == "update_event" and action.get("event_id") is not None:
                updated = self.calendar.update_event(
                    int(action["event_id"]),
                    title=action.get("title"),
                    start_at=action.get("start_at"),
                    end_at=action.get("end_at"),
                    location=action.get("location"),
                    notes=action.get("notes"),
                )
                if updated:
                    executed_action = {"action": "update_event", "event": updated}
                    mutated = True
                    if updated.get("conflicts"):
                        names = ", ".join(c["title"] for c in updated["conflicts"])
                        reply = f"{reply}\nNote: overlaps with {names}."
            elif kind == "delete_event" and action.get("event_id") is not None:
                removed = self.calendar.delete_event(int(action["event_id"]))
                if removed:
                    executed_action = {"action": "delete_event", "event": removed}
                    mutated = True
            elif kind == "mark_followup_done" and action.get("followup_id") is not None:
                updated_fu = self.db.patch_follow_up(int(action["followup_id"]), status="done")
                if updated_fu:
                    executed_action = {"action": "mark_followup_done", "follow_up": updated_fu}
                    mutated = True
            elif kind == "log_project_update" and action.get("project_id") is not None:
                summary = str(action.get("summary") or "").strip()
                if summary:
                    proj = self.db.log_project_update(
                        project_id=int(action["project_id"]),
                        summary=summary,
                        actor_name="Assistant chat log",
                        source_platform="manual",
                    )
                    if proj:
                        executed_action = {"action": "log_project_update", "project": proj}
                        mutated = True
            elif kind == "search_messages":
                query = str(action.get("query") or "").strip()
                hits: list[dict[str, Any]] = []
                if not settings.demo_mode:
                    hits.extend(build_beeper_client(settings).search_messages(query, limit=6))
                if not hits:
                    hits.extend(self.db.search_local_messages(query, limit=6))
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
