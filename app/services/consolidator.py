from __future__ import annotations

from typing import Any

from app.config import AppSettings, load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import DemoBeeperProvider, build_beeper_client
from app.integrations.telegram_push import send_telegram_digest


class ConsolidatorService:
    """
    Runs delta chat consolidation across WhatsApp and Telegram (including Saved Messages).
    Zero-token guard: if no new messages arrived since the last cursor, skips AI calls completely.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def run_pass(self, push_telegram: bool = False) -> dict[str, Any]:
        settings: AppSettings = load_settings()
        contacts = self.db.list_contacts()
        projects = self.db.list_projects()
        ai = AIEngine(settings)

        mode = "demo"
        if settings.demo_mode:
            messages, snapshots = DemoBeeperProvider().fetch_delta(self.db)
        else:
            client = build_beeper_client(settings)
            healthy, detail = client.health_check()
            if healthy:
                mode = "live"
                messages, snapshots = client.fetch_delta(self.db, settings)
            else:
                messages, snapshots = [], []
                run = self.db.record_sync_run(
                    mode="live-unreachable",
                    messages_scanned=0,
                    followups_added=0,
                    timeline_added=0,
                    ai_engine_used="none",
                )
                return {
                    "ok": False,
                    "detail": detail,
                    "run": run,
                    "telegram_push": "Skipped",
                }

        if not messages:
            run = self.db.record_sync_run(
                mode=mode,
                messages_scanned=0,
                followups_added=0,
                timeline_added=0,
                ai_engine_used="skipped-no-delta",
            )
            return {
                "ok": True,
                "detail": "No new messages since last pass (0 AI tokens used).",
                "run": run,
                "telegram_push": "Skipped (no delta)",
            }

        extracted, engine_used = ai.consolidate_messages_batch(messages, contacts, projects)
        existing_titles = {f["title"].lower() for f in self.db.list_follow_ups(include_done=True)}

        followups_added = 0
        for item in extracted.get("follow_ups", []):
            title = str(item.get("title") or "").strip()
            if not title or title.lower() in existing_titles:
                continue
            self.db.create_follow_up(
                title=title,
                context_snippet=str(item.get("context_snippet") or ""),
                source_platform=str(item.get("source_platform") or "whatsapp"),
                chat_title=str(item.get("chat_title") or ""),
                contact_id=item.get("contact_id"),
                project_id=item.get("project_id"),
                urgency=int(item.get("urgency") or 2),
                due_hint=str(item.get("due_hint") or ""),
                created_at=item.get("created_at"),
            )
            existing_titles.add(title.lower())
            followups_added += 1

        timeline_added = 0
        for ev in extracted.get("timeline_events", []):
            pid = ev.get("project_id")
            summary = str(ev.get("summary") or "").strip()
            if not pid or not summary:
                continue
            self.db.log_project_update(
                project_id=int(pid),
                summary=summary,
                actor_name=str(ev.get("actor_name") or "Chat update"),
                source_platform=str(ev.get("source_platform") or "whatsapp"),
                occurred_at=ev.get("occurred_at"),
                raw_excerpt=str(ev.get("raw_excerpt") or ""),
            )
            timeline_added += 1

        reply_flags = extracted.get("chat_reply_flags", {})
        for snap in snapshots:
            matched_contact = self.db.find_contact_by_name_or_handle(
                snap.get("chat_title", "")
            ) or self.db.find_contact_by_name_or_handle(snap.get("sender_handle", ""))
            self.db.upsert_priority_chat(
                chat_id=snap["chat_id"],
                chat_title=snap["chat_title"],
                platform=snap["platform"],
                contact_id=matched_contact["id"] if matched_contact else None,
                unread_count=int(snap.get("unread_count") or 0),
                last_message_preview=str(snap.get("last_message_preview") or ""),
                last_message_at=str(snap.get("last_message_at") or ""),
                needs_reply=bool(reply_flags.get(snap["chat_id"], True)),
            )

        run = self.db.record_sync_run(
            mode=mode,
            messages_scanned=len(messages),
            followups_added=followups_added,
            timeline_added=timeline_added,
            ai_engine_used=engine_used,
        )

        push_status = "Disabled"
        if push_telegram:
            digest = self.build_mobile_digest()
            _, push_status = send_telegram_digest(digest, settings)

        return {
            "ok": True,
            "detail": f"Scanned {len(messages)} new messages (+{followups_added} follow-ups, +{timeline_added} timeline events).",
            "run": run,
            "telegram_push": push_status,
        }

    def build_mobile_digest(self) -> str:
        """Format a compact plain-text OneLook briefing card for Telegram push."""
        projects = self.db.list_projects()
        stale = [p for p in projects if p.get("is_stale")]
        open_todos = [f for f in self.db.list_follow_ups(include_done=False)][:4]

        lines = ["OneLook Briefing Update"]
        if stale:
            lines.append("")
            lines.append("Stale projects needing a check-in:")
            for p in stale:
                lines.append(f"- {p['name']} ({p['days_silent']}d silent): {p['latest_summary']}")
        if open_todos:
            lines.append("")
            lines.append("Top priority follow-ups:")
            for idx, item in enumerate(open_todos, start=1):
                lines.append(f"{idx}. {item['title']} [{item['priority_reason']}]")
        return "\n".join(lines)
