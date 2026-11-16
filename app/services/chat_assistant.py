from __future__ import annotations

from typing import Any

from app.config import load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.gcal import CalendarService


class ChatAssistantService:
    """Executes conversational queries and calendar/task tool actions."""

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
        action = result.get("tool_action")
        executed_action: dict[str, Any] | None = None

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
            elif kind == "delete_event" and action.get("event_id") is not None:
                removed = self.calendar.delete_event(int(action["event_id"]))
                if removed:
                    executed_action = {"action": "delete_event", "event": removed}
            elif kind == "mark_followup_done" and action.get("followup_id") is not None:
                updated_fu = self.db.patch_follow_up(int(action["followup_id"]), status="done")
                if updated_fu:
                    executed_action = {"action": "mark_followup_done", "follow_up": updated_fu}

        return {
            "reply": result.get("reply", ""),
            "executed_action": executed_action,
            "mutated": executed_action is not None,
        }
