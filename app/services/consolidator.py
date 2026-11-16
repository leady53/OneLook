from __future__ import annotations

import threading
from dataclasses import asdict
from typing import Any

from app.config import AppSettings, load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import DemoBeeperProvider, IncomingMessage, build_beeper_client
from app.integrations.telegram_push import send_telegram_digest

_CONSOLIDATION_LOCK = threading.Lock()


class ConsolidatorService:
    """
    Shared delta chat consolidation pipeline across WhatsApp and Telegram (including Saved Messages).
    Used identically by one-pass CLI runs, the interactive WebApp, the 24/7 scheduler,
    and the Antigravity workspace skill.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def fetch_pending_delta(self) -> dict[str, Any]:
        """
        Pull unseen messages without advancing cursors in SQLite.
        Returns raw IncomingMessage objects alongside JSON-serializable payloads.
        """
        settings: AppSettings = load_settings()
        contacts = self.db.list_contacts()
        projects = self.db.list_projects()

        if settings.demo_mode:
            messages, snapshots, pending_cursors = DemoBeeperProvider().fetch_delta(self.db)
            return {
                "ok": True,
                "mode": "demo",
                "detail": f"Fetched {len(messages)} unseen demo message(s).",
                "messages": messages,
                "messages_json": [asdict(m) for m in messages],
                "chat_snapshots": snapshots,
                "pending_cursors": pending_cursors,
                "contacts": contacts,
                "projects": projects,
            }

        client = build_beeper_client(settings)
        healthy, detail = client.health_check()
        if not healthy:
            return {
                "ok": False,
                "mode": "live-unreachable",
                "detail": detail,
                "messages": [],
                "messages_json": [],
                "chat_snapshots": [],
                "pending_cursors": {},
                "contacts": contacts,
                "projects": projects,
            }

        messages, snapshots, pending_cursors = client.fetch_delta(self.db, settings)
        return {
            "ok": True,
            "mode": "live",
            "detail": f"Fetched {len(messages)} unseen live message(s).",
            "messages": messages,
            "messages_json": [asdict(m) for m in messages],
            "chat_snapshots": snapshots,
            "pending_cursors": pending_cursors,
            "contacts": contacts,
            "projects": projects,
        }

    def apply_extracted_triage(
        self,
        extracted: dict[str, Any],
        chat_snapshots: list[dict[str, Any]],
        pending_cursors: dict[str, str],
        mode: str,
        messages_count: int,
        engine_used: str,
        push_telegram: bool = False,
    ) -> dict[str, Any]:
        """
        Persist extracted follow-ups, timeline updates, and priority chats idempotently,
        then commit sync_cursors atomically.
        """
        settings: AppSettings = load_settings()
        existing_rows = self.db.list_follow_ups(include_done=True)
        existing_titles = {f["title"].lower() for f in existing_rows}
        existing_ids = {f["id"] for f in existing_rows}

        followups_added = 0
        for item in extracted.get("follow_ups", []):
            title = str(item.get("title") or "").strip()
            src_mid = str(item.get("source_message_id") or "").strip() or None
            if not title:
                continue
            if not src_mid and title.lower() in existing_titles:
                continue
            created = self.db.create_follow_up(
                title=title,
                context_snippet=str(item.get("context_snippet") or ""),
                source_platform=str(item.get("source_platform") or "whatsapp"),
                chat_title=str(item.get("chat_title") or ""),
                contact_id=item.get("contact_id"),
                project_id=item.get("project_id"),
                urgency=int(item.get("urgency") or 2),
                due_hint=str(item.get("due_hint") or ""),
                created_at=item.get("created_at"),
                source_message_id=src_mid,
            )
            existing_titles.add(created["title"].lower())
            if created["id"] not in existing_ids:
                existing_ids.add(created["id"])
                followups_added += 1

        timeline_added = 0
        for ev in extracted.get("timeline_events", []):
            pid = ev.get("project_id")
            summary = str(ev.get("summary") or "").strip()
            if not pid or not summary:
                continue
            src_mid = str(ev.get("source_message_id") or "").strip() or None
            before_tl = len(self.db.list_timeline(project_id=int(pid), limit=500))
            self.db.log_project_update(
                project_id=int(pid),
                summary=summary,
                actor_name=str(ev.get("actor_name") or "Chat update"),
                source_platform=str(ev.get("source_platform") or "whatsapp"),
                occurred_at=ev.get("occurred_at"),
                raw_excerpt=str(ev.get("raw_excerpt") or ""),
                source_message_id=src_mid,
            )
            after_tl = len(self.db.list_timeline(project_id=int(pid), limit=500))
            if after_tl > before_tl:
                timeline_added += 1

        reply_flags = extracted.get("chat_reply_flags", {})
        for snap in chat_snapshots:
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

        self.db.set_sync_cursors_batch(pending_cursors)

        run = self.db.record_sync_run(
            mode=mode,
            messages_scanned=messages_count,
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
            "detail": (
                f"Scanned {messages_count} new message(s) "
                f"(+{followups_added} follow-ups, +{timeline_added} timeline events)."
            ),
            "run": run,
            "telegram_push": push_status,
        }

    def run_pass(self, push_telegram: bool = False) -> dict[str, Any]:
        """Run an exclusive end-to-end consolidation pass."""
        if not _CONSOLIDATION_LOCK.acquire(blocking=False):
            return {
                "ok": False,
                "detail": "Consolidation already in progress.",
                "run": self.db.get_last_sync_run(),
                "telegram_push": "Skipped (busy)",
            }

        try:
            delta = self.fetch_pending_delta()
            if not delta["ok"]:
                run = self.db.record_sync_run(
                    mode=delta["mode"],
                    messages_scanned=0,
                    followups_added=0,
                    timeline_added=0,
                    ai_engine_used="none",
                )
                return {
                    "ok": False,
                    "detail": delta["detail"],
                    "run": run,
                    "telegram_push": "Skipped",
                }

            messages: list[IncomingMessage] = delta["messages"]
            if not messages:
                self.db.set_sync_cursors_batch(delta["pending_cursors"])
                run = self.db.record_sync_run(
                    mode=delta["mode"],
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

            ai = AIEngine(load_settings())
            extracted, engine_used = ai.consolidate_messages_batch(
                messages, delta["contacts"], delta["projects"]
            )
            return self.apply_extracted_triage(
                extracted=extracted,
                chat_snapshots=delta["chat_snapshots"],
                pending_cursors=delta["pending_cursors"],
                mode=delta["mode"],
                messages_count=len(messages),
                engine_used=engine_used,
                push_telegram=push_telegram,
            )
        finally:
            _CONSOLIDATION_LOCK.release()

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
