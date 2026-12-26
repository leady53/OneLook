from __future__ import annotations

from dataclasses import asdict
from typing import Any, Optional

from app.config import AppSettings, load_settings
from app.db import Database, parse_iso
from app.integrations.ai_engine import AIEngine, _format_in_tz
from app.integrations.beeper import DemoBeeperProvider, IncomingMessage, build_beeper_client
from app.integrations.gcal import CalendarService
from app.integrations.telegram_mtproto import TelegramMTProtoClient
from app.integrations.telegram_push import send_telegram_digest


class ConsolidatorService:
    """
    Shared delta chat consolidation pipeline across WhatsApp and Telegram (including Saved Messages).
    Uses a cross-process SQLite lease lock and single-transaction atomic commits so Antigravity
    Remote sessions, one-pass CLI runs, the WebApp, and the 24/7 scheduler stay safely synchronized.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def fetch_pending_delta(self) -> dict[str, Any]:
        """
        Pull unseen messages without advancing cursors in SQLite.
        Includes sliding-window thread context (`recent_context`) and open follow-ups
        so subscription AI triage understands pronoun references and closure signals.
        """
        settings: AppSettings = load_settings()
        contacts = self.db.list_contacts()
        projects = self.db.list_projects()
        open_follow_ups = self.db.list_follow_ups(include_done=False)

        if settings.demo_mode:
            messages, snapshots, pending_cursors = DemoBeeperProvider().fetch_delta(self.db)
            active_chat_ids = list({m.chat_id for m in messages})
            recent_ctx = self.db.get_recent_messages_for_chats(active_chat_ids, per_chat=5)
            return {
                "ok": True,
                "mode": "demo",
                "detail": f"Fetched {len(messages)} unseen demo message(s).",
                "messages": messages,
                "messages_json": [asdict(m) for m in messages],
                "recent_context": recent_ctx,
                "open_follow_ups": open_follow_ups,
                "chat_snapshots": snapshots,
                "pending_cursors": pending_cursors,
                "contacts": contacts,
                "projects": projects,
            }

        all_messages: list[IncomingMessage] = []
        all_snapshots: list[dict[str, Any]] = []
        all_cursors: dict[str, Any] = {}
        sources_used: list[str] = []
        skip_beeper_platforms: set[str] = set()

        # Optional hybrid direct Telegram MTProto adapter for rich Saved Messages provenance
        mtproto = TelegramMTProtoClient()
        if mtproto.is_ready(settings):
            tg_msgs, tg_snaps, tg_cursors = mtproto.fetch_delta(self.db, settings)
            all_messages.extend(tg_msgs)
            all_snapshots.extend(tg_snaps)
            all_cursors.update(tg_cursors)
            skip_beeper_platforms.add("telegram_saved")
            sources_used.append("telegram-mtproto")

        beeper_client = build_beeper_client(settings)
        healthy, detail = beeper_client.health_check()
        if healthy:
            b_msgs, b_snaps, b_cursors = beeper_client.fetch_delta(
                self.db, settings, skip_platforms=skip_beeper_platforms
            )
            all_messages.extend(b_msgs)
            all_snapshots.extend(b_snaps)
            all_cursors.update(b_cursors)
            sources_used.append("beeper")
        elif not sources_used:
            return {
                "ok": False,
                "mode": "live-unreachable",
                "detail": detail,
                "messages": [],
                "messages_json": [],
                "recent_context": {},
                "open_follow_ups": open_follow_ups,
                "chat_snapshots": [],
                "pending_cursors": {},
                "contacts": contacts,
                "projects": projects,
            }

        active_chat_ids = list({m.chat_id for m in all_messages})
        recent_ctx = self.db.get_recent_messages_for_chats(active_chat_ids, per_chat=5)
        source_note = "+".join(sources_used)
        return {
            "ok": True,
            "mode": "live",
            "detail": f"Fetched {len(all_messages)} unseen live message(s) via {source_note}.",
            "messages": all_messages,
            "messages_json": [asdict(m) for m in all_messages],
            "recent_context": recent_ctx,
            "open_follow_ups": open_follow_ups,
            "chat_snapshots": all_snapshots,
            "pending_cursors": all_cursors,
            "contacts": contacts,
            "projects": projects,
        }

    def apply_extracted_triage(
        self,
        extracted: dict[str, Any],
        chat_snapshots: list[dict[str, Any]],
        pending_cursors: dict[str, Any],
        mode: str,
        messages_count: int,
        engine_used: str,
        raw_messages: Optional[list[dict[str, Any]]] = None,
        push_telegram: bool = False,
    ) -> dict[str, Any]:
        """
        Persist raw messages (for FTS5 search), extracted follow-ups, timeline updates,
        high-confidence resolutions, priority chats, and cursors in ONE atomic SQLite transaction.
        """
        settings: AppSettings = load_settings()
        batch_res = self.db.apply_triage_batch(
            follow_ups=list(extracted.get("follow_ups", [])),
            timeline_events=list(extracted.get("timeline_events", [])),
            resolved_followups=list(extracted.get("resolved_followups", [])),
            raw_messages=list(raw_messages or []),
            chat_snapshots=chat_snapshots,
            chat_reply_flags=dict(extracted.get("chat_reply_flags", {})),
            pending_cursors=pending_cursors,
            mode=mode,
            messages_count=messages_count,
            engine_used=engine_used,
        )

        push_status = "Disabled"
        if push_telegram:
            digest = self.build_mobile_digest()
            _, push_status = send_telegram_digest(digest, settings)

        resolved_note = (
            f", {batch_res['followups_resolved']} auto-resolved"
            if batch_res["followups_resolved"] > 0
            else ""
        )
        return {
            "ok": True,
            "detail": (
                f"Scanned {messages_count} new message(s) "
                f"(+{batch_res['followups_added']} follow-ups, +{batch_res['timeline_added']} timeline events{resolved_note})."
            ),
            "run": batch_res["run"],
            "messages_archived": batch_res["messages_archived"],
            "followups_resolved": batch_res["followups_resolved"],
            "telegram_push": push_status,
        }

    def run_pass(self, push_telegram: bool = False) -> dict[str, Any]:
        """Run an exclusive cross-process end-to-end consolidation pass."""
        if not self.db.acquire_lock("consolidate", ttl_seconds=300):
            return {
                "ok": False,
                "detail": "Consolidation already in progress in this or another OneLook process.",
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

            # Refresh Google Calendar mirror during consolidation pass if OAuth is connected
            CalendarService(self.db).sync_from_remote(force=True)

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
                    "detail": "No new messages since last pass (0 subscription quota used).",
                    "run": run,
                    "telegram_push": "Skipped (no delta)",
                }

            ai = AIEngine(load_settings())
            extracted, engine_used = ai.consolidate_messages_batch(
                messages,
                delta["contacts"],
                delta["projects"],
                recent_context=delta.get("recent_context"),
                open_follow_ups=delta.get("open_follow_ups"),
            )
            return self.apply_extracted_triage(
                extracted=extracted,
                chat_snapshots=delta["chat_snapshots"],
                pending_cursors=delta["pending_cursors"],
                raw_messages=delta["messages_json"],
                mode=delta["mode"],
                messages_count=len(messages),
                engine_used=engine_used,
                push_telegram=push_telegram,
            )
        finally:
            self.db.release_lock("consolidate")

    def build_mobile_digest(self, include_calendar: bool = True) -> str:
        """
        Format a compact, phone-friendly OneLook briefing card suited for Antigravity Remote
        chat replies and optional Telegram push digests.
        """
        settings = load_settings()
        projects = self.db.list_projects()
        stale = [p for p in projects if p.get("is_stale")]
        open_todos = self.db.list_follow_ups(include_done=False)
        i_owe = [f for f in open_todos if f.get("commitment_type") == "i_owe"][:5]
        waiting_on = [f for f in open_todos if f.get("commitment_type") == "waiting_on"][:4]
        saved_notes = [f for f in open_todos if f.get("commitment_type") == "note"][:4]

        lines = ["OneLook Briefing Update"]
        if stale:
            lines.append("")
            lines.append("Stale projects needing a check-in:")
            for p in stale:
                lines.append(
                    f"- [#{p['id']}] {p['name']} ({p['days_silent']}d silent, lead: {p.get('owner_name') or 'unassigned'}): {p['latest_summary']}"
                )
        if i_owe:
            lines.append("")
            lines.append("I Owe (top priority):")
            for item in i_owe:
                lines.append(f"- [#{item['id']}] {item['title']} [{item['priority_reason']}]")
        if waiting_on:
            lines.append("")
            lines.append("Waiting On others:")
            for item in waiting_on:
                lines.append(f"- [#{item['id']}] {item['title']} [{item['priority_reason']}]")
        if saved_notes:
            lines.append("")
            lines.append("Saved Messages captures:")
            for item in saved_notes:
                lines.append(f"- [#{item['id']}] {item['title']}")

        if include_calendar:
            events = self.db.list_local_calendar_events()[:4]
            if events:
                lines.append("")
                lines.append("Upcoming schedule:")
                for ev in events:
                    dt = parse_iso(ev["start_at"])
                    when = _format_in_tz(dt, settings.timezone) if dt else ev["start_at"]
                    lines.append(f"- [#{ev['id']}] {when}: {ev['title']}")

        return "\n".join(lines)
