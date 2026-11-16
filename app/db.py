from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from app.config import get_db_path

TIER_WEIGHTS = {1: 30.0, 2: 18.0, 3: 8.0}
TIER_LABELS = {1: "P1 VIP", 2: "P2 Priority", 3: "P3 Standard"}


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """Serialize a timezone-aware datetime to ISO 8601 UTC string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO timestamp tolerating Z suffix or naive timestamps."""
    if not value:
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def slugify(text: str) -> str:
    """Convert project names to clean kebab-case slugs."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "project"


def compute_priority_score(
    priority_tier: Optional[int],
    urgency: int,
    source_platform: str,
    created_at_iso: Optional[str],
    contact_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[float, str]:
    """
    Compute deterministic priority score and human-readable ranking reason:
      score = Tier Weight (P1=30, P2=18, P3=8)
            + Saved Messages intent boost (+12)
            + Urgency (1..3 * 8)
            + Age hours (capped at +10)
    """
    tier = priority_tier if priority_tier in TIER_WEIGHTS else 3
    tier_pts = TIER_WEIGHTS[tier]
    saved_pts = 12.0 if source_platform == "telegram_saved" else 0.0
    urg_clamped = max(1, min(3, int(urgency or 2)))
    urg_pts = float(urg_clamped * 8)

    ref_now = now or utc_now()
    created_dt = parse_iso(created_at_iso) or ref_now
    age_hours = max(0.0, (ref_now - created_dt).total_seconds() / 3600.0)
    age_pts = min(10.0, round(age_hours * 0.25, 2))

    total = round(tier_pts + saved_pts + urg_pts + age_pts, 2)

    parts: list[str] = []
    if contact_name:
        parts.append(f"{TIER_LABELS[tier]} ({contact_name})")
    elif priority_tier in (1, 2):
        parts.append(TIER_LABELS[tier])
    if source_platform == "telegram_saved":
        parts.append("Saved Messages capture")
    urg_word = {3: "High urgency", 2: "Medium urgency", 1: "Low urgency"}[urg_clamped]
    parts.append(urg_word)
    reason = " · ".join(parts)
    return total, reason


def compute_chat_priority_score(
    priority_tier: Optional[int],
    unread_count: int,
    needs_reply: bool,
    platform: str,
) -> float:
    """Rank active chat threads by person priority tier and reply expectation."""
    tier = priority_tier if priority_tier in TIER_WEIGHTS else 3
    score = TIER_WEIGHTS[tier]
    if needs_reply:
        score += 15.0
    if platform == "telegram_saved":
        score += 10.0
    score += min(10.0, float(max(0, unread_count)) * 1.5)
    return round(score, 2)


class Database:
    """SQLite persistence layer for OneLook."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    handle TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'whatsapp',
                    priority_tier INTEGER NOT NULL DEFAULT 2,
                    role_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL UNIQUE,
                    owner_contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    linked_chats_json TEXT NOT NULL DEFAULT '[]',
                    stale_days_threshold INTEGER NOT NULL DEFAULT 3,
                    last_update_at TEXT NOT NULL,
                    latest_summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    snoozed_until TEXT
                );

                CREATE TABLE IF NOT EXISTS follow_ups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    context_snippet TEXT NOT NULL DEFAULT '',
                    source_platform TEXT NOT NULL DEFAULT 'manual',
                    chat_title TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT,
                    contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                    urgency INTEGER NOT NULL DEFAULT 2,
                    priority_score REAL NOT NULL DEFAULT 0.0,
                    priority_reason TEXT NOT NULL DEFAULT '',
                    due_hint TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS priority_chats (
                    chat_id TEXT PRIMARY KEY,
                    chat_title TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                    unread_count INTEGER NOT NULL DEFAULT 0,
                    last_message_preview TEXT NOT NULL DEFAULT '',
                    last_message_at TEXT NOT NULL,
                    needs_reply INTEGER NOT NULL DEFAULT 1,
                    priority_score REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS timeline_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    occurred_at TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    actor_name TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT,
                    summary TEXT NOT NULL,
                    raw_excerpt TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS calendar_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    gcal_event_id TEXT,
                    title TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    location TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                    sync_source TEXT NOT NULL DEFAULT 'local'
                );

                CREATE TABLE IF NOT EXISTS sync_cursors (
                    chat_id TEXT PRIMARY KEY,
                    last_message_id TEXT NOT NULL,
                    last_synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ran_at TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    messages_scanned INTEGER NOT NULL DEFAULT 0,
                    followups_added INTEGER NOT NULL DEFAULT 0,
                    timeline_added INTEGER NOT NULL DEFAULT 0,
                    ai_engine_used TEXT NOT NULL DEFAULT 'local-fallback'
                );
                """
            )
            for tbl in ("follow_ups", "timeline_events"):
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "source_message_id" not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN source_message_id TEXT")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_followups_src_msg
                ON follow_ups(source_message_id)
                WHERE source_message_id IS NOT NULL AND source_message_id != ''
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_timeline_proj_msg
                ON timeline_events(project_id, source_message_id)
                WHERE source_message_id IS NOT NULL AND source_message_id != ''
                """
            )

    def seed_demo_data_if_empty(self) -> bool:
        """Populate realistic WhatsApp + Telegram Saved Messages + Project + Calendar data once."""
        with self.connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            if count > 0:
                return False

            now = utc_now()
            t_2h = to_iso(now - timedelta(hours=2))
            t_5h = to_iso(now - timedelta(hours=5))
            t_1d = to_iso(now - timedelta(days=1, hours=2))
            t_2d = to_iso(now - timedelta(days=2, hours=4))
            t_5d = to_iso(now - timedelta(days=5, hours=3))
            t_8d = to_iso(now - timedelta(days=8))
            t_11d = to_iso(now - timedelta(days=11))

            contacts_seed = [
                ("Marcus Chen", "@marcus_c", "whatsapp", 1, "Client sponsor — Atlas & Q4 Board", to_iso(now - timedelta(days=30))),
                ("Elena Rostova", "@elena_r", "whatsapp", 1, "Infra Lead — Harbor Migration", to_iso(now - timedelta(days=30))),
                ("Liam Tan", "@liamtan", "telegram", 2, "Product Design Partner", to_iso(now - timedelta(days=25))),
                ("Priya Nair", "@priya_ops", "both", 2, "Finance & Legal Ops", to_iso(now - timedelta(days=20))),
                ("Samir Patel", "@samir_vendor", "whatsapp", 3, "External Cloud Contractor", to_iso(now - timedelta(days=15))),
            ]
            conn.executemany(
                """
                INSERT INTO contacts (name, handle, platform, priority_tier, role_note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                contacts_seed,
            )

            marcus_id = conn.execute("SELECT id FROM contacts WHERE name='Marcus Chen'").fetchone()[0]
            elena_id = conn.execute("SELECT id FROM contacts WHERE name='Elena Rostova'").fetchone()[0]
            liam_id = conn.execute("SELECT id FROM contacts WHERE name='Liam Tan'").fetchone()[0]
            priya_id = conn.execute("SELECT id FROM contacts WHERE name='Priya Nair'").fetchone()[0]
            samir_id = conn.execute("SELECT id FROM contacts WHERE name='Samir Patel'").fetchone()[0]

            projects_seed = [
                (
                    "Project Atlas",
                    "project-atlas",
                    marcus_id,
                    json.dumps(["atlas", "pilot", "staging", "singapore rollout"]),
                    json.dumps(["Atlas Core Team", "Marcus Chen"]),
                    3,
                    t_2h,
                    "Staging auth passed security review; awaiting Friday client sign-off.",
                    "active",
                    None,
                ),
                (
                    "Harbor Migration",
                    "harbor-migration",
                    elena_id,
                    json.dumps(["harbor", "cutover", "dns", "database migration"]),
                    json.dumps(["Harbor Infra", "Elena Rostova"]),
                    3,
                    t_5d,
                    "Elena flagged DNS TTL lowering pending vendor maintenance window.",
                    "active",
                    None,
                ),
                (
                    "Q4 Board Deck",
                    "q4-board-deck",
                    priya_id,
                    json.dumps(["board deck", "q4", "arr", "slides"]),
                    json.dumps(["Exec Briefing", "Priya Nair"]),
                    4,
                    t_2d,
                    "Priya sent updated Q4 revenue cohort table; design pass underway with Liam.",
                    "active",
                    None,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO projects (
                    name, slug, owner_contact_id, keywords_json, linked_chats_json,
                    stale_days_threshold, last_update_at, latest_summary, status, snoozed_until
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                projects_seed,
            )

            atlas_id = conn.execute("SELECT id FROM projects WHERE slug='project-atlas'").fetchone()[0]
            harbor_id = conn.execute("SELECT id FROM projects WHERE slug='harbor-migration'").fetchone()[0]
            board_id = conn.execute("SELECT id FROM projects WHERE slug='q4-board-deck'").fetchone()[0]

            raw_followups = [
                (
                    "Send signed Atlas pilot SLA addendum to Marcus",
                    "Marcus asked on WhatsApp: 'Can you confirm the revised SLA wording before Thursday noon?'",
                    "whatsapp",
                    "Marcus Chen",
                    marcus_id,
                    atlas_id,
                    3,
                    "Due Thu 12:00",
                    t_2h,
                ),
                (
                    "Review Harbor cutover rollback checklist",
                    "Forwarded to Telegram Saved Messages: 'Check Harbor DNS rollback steps before Friday freeze'",
                    "telegram_saved",
                    "Saved Messages",
                    None,
                    harbor_id,
                    3,
                    "Saved note",
                    t_5h,
                ),
                (
                    "Follow up with Elena on Harbor vendor maintenance slot",
                    "No update on Harbor Migration for 5 days — last note mentioned waiting on cloud window.",
                    "whatsapp",
                    "Elena Rostova",
                    elena_id,
                    harbor_id,
                    2,
                    "Overdue nudge",
                    t_5d,
                ),
                (
                    "Approve Liam's Q4 slide layout mockup",
                    "Telegram DM from Liam: 'Dropped v3 board slides in Figma, let me know if metric cards look crisp.'",
                    "telegram",
                    "Liam Tan",
                    liam_id,
                    board_id,
                    2,
                    "Today",
                    t_1d,
                ),
                (
                    "Renew test SSL cert for contractor sandbox",
                    "Forwarded link in Telegram Saved Messages: cert expiry alert from staging monitor.",
                    "telegram_saved",
                    "Saved Messages",
                    None,
                    None,
                    1,
                    "This week",
                    t_2d,
                ),
                (
                    "Confirm Samir's contractor invoice hours",
                    "WhatsApp message: 'Sent Oct timesheet PDF, please confirm when convenient.'",
                    "whatsapp",
                    "Samir Patel",
                    samir_id,
                    None,
                    1,
                    "Low priority",
                    t_1d,
                ),
            ]
            for title, snippet, plat, chat_t, cid, pid, urg, due, created in raw_followups:
                tier = None
                cname = None
                if cid:
                    row = conn.execute(
                        "SELECT priority_tier, name FROM contacts WHERE id = ?", (cid,)
                    ).fetchone()
                    if row:
                        tier, cname = row["priority_tier"], row["name"]
                score, reason = compute_priority_score(
                    tier, urg, plat, created, cname, now=now
                )
                conn.execute(
                    """
                    INSERT INTO follow_ups (
                        title, context_snippet, source_platform, chat_title,
                        contact_id, project_id, urgency, priority_score,
                        priority_reason, due_hint, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                    """,
                    (
                        title,
                        snippet,
                        plat,
                        chat_t,
                        cid,
                        pid,
                        urg,
                        score,
                        reason,
                        due,
                        created,
                    ),
                )

            chats_seed = [
                (
                    "demo-wa-marcus",
                    "Marcus Chen",
                    "whatsapp",
                    marcus_id,
                    2,
                    "Can you confirm the revised Atlas SLA wording before Thursday noon?",
                    t_2h,
                    1,
                ),
                (
                    "demo-tg-saved",
                    "Saved Messages",
                    "telegram_saved",
                    None,
                    1,
                    "Check Harbor DNS rollback steps before Friday freeze",
                    t_5h,
                    1,
                ),
                (
                    "demo-wa-elena",
                    "Elena Rostova",
                    "whatsapp",
                    elena_id,
                    0,
                    "Waiting on cloud vendor to lock our maintenance window.",
                    t_5d,
                    1,
                ),
                (
                    "demo-tg-liam",
                    "Liam Tan",
                    "telegram",
                    liam_id,
                    3,
                    "Dropped v3 board slides in Figma, let me know if metric cards look crisp.",
                    t_1d,
                    1,
                ),
                (
                    "demo-wa-samir",
                    "Samir Patel",
                    "whatsapp",
                    samir_id,
                    1,
                    "Sent Oct timesheet PDF, please confirm when convenient.",
                    t_1d,
                    0,
                ),
            ]
            for chat_id, title, plat, cid, unread, preview, last_at, needs_reply in chats_seed:
                tier = None
                if cid:
                    row = conn.execute(
                        "SELECT priority_tier FROM contacts WHERE id = ?", (cid,)
                    ).fetchone()
                    if row:
                        tier = row["priority_tier"]
                c_score = compute_chat_priority_score(
                    tier, unread, bool(needs_reply), plat
                )
                conn.execute(
                    """
                    INSERT INTO priority_chats (
                        chat_id, chat_title, platform, contact_id,
                        unread_count, last_message_preview, last_message_at,
                        needs_reply, priority_score
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chat_id,
                        title,
                        plat,
                        cid,
                        unread,
                        preview,
                        last_at,
                        needs_reply,
                        c_score,
                    ),
                )

            timeline_seed = [
                (atlas_id, t_8d, "whatsapp", "Marcus Chen", "Kicked off Atlas pilot scope and target SLA terms.", "Approved initial 3-week pilot milestones."),
                (atlas_id, t_2d, "telegram_saved", "Saved Messages", "Captured Atlas penetration test checklist.", "Saved security items for SSO callback validation."),
                (atlas_id, t_2h, "whatsapp", "Marcus Chen", "Staging auth passed security review; awaiting SLA addendum sign-off.", "Can you confirm the revised SLA wording before Thursday noon?"),
                (harbor_id, t_11d, "whatsapp", "Elena Rostova", "Completed Harbor schema dry-run on staging replica.", "Dry-run finished in 14m with zero table locks."),
                (harbor_id, t_5d, "whatsapp", "Elena Rostova", "Flagged DNS TTL reduction pending vendor maintenance slot.", "Waiting on cloud vendor to lock our maintenance window."),
                (board_id, t_5d, "telegram_saved", "Saved Messages", "Saved Q4 KPI baseline notes for board narrative.", "Highlight net retention 114% and APAC pipeline."),
                (board_id, t_2d, "telegram", "Priya Nair", "Delivered finalized Q4 ARR & cohort table.", "Attached verified Q4 figures for Liam's slide layout."),
            ]
            conn.executemany(
                """
                INSERT INTO timeline_events (
                    project_id, occurred_at, source_platform, actor_name, summary, raw_excerpt
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                timeline_seed,
            )

            local_today = now.astimezone().replace(minute=0, second=0, microsecond=0)
            base_day = local_today.replace(hour=9)
            if base_day < local_today - timedelta(hours=3):
                base_day = base_day + timedelta(days=1)

            cal_seed = [
                (
                    None,
                    "Atlas SLA Review with Marcus",
                    to_iso(base_day + timedelta(hours=1)),
                    to_iso(base_day + timedelta(hours=2)),
                    "Google Meet",
                    "Finalize revised SLA addendum wording.",
                    atlas_id,
                    "local",
                ),
                (
                    None,
                    "Harbor Cutover Check-In",
                    to_iso(base_day + timedelta(hours=5)),
                    to_iso(base_day + timedelta(hours=5, minutes=30)),
                    "WhatsApp Call",
                    "Confirm vendor maintenance window with Elena.",
                    harbor_id,
                    "local",
                ),
                (
                    None,
                    "Q4 Board Deck Design Sync",
                    to_iso(base_day + timedelta(days=1, hours=2)),
                    to_iso(base_day + timedelta(days=1, hours=3)),
                    "Figma Huddle",
                    "Walk through v3 slides with Liam & Priya.",
                    board_id,
                    "local",
                ),
            ]
            conn.executemany(
                """
                INSERT INTO calendar_events (
                    gcal_event_id, title, start_at, end_at, location, notes, project_id, sync_source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                cal_seed,
            )

            conn.execute(
                """
                INSERT INTO sync_runs (ran_at, mode, messages_scanned, followups_added, timeline_added, ai_engine_used)
                VALUES (?, 'demo', 14, 6, 7, 'demo-seed')
                """,
                (t_2h,),
            )
            return True

    # ---- Contacts ----
    def list_contacts(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM contacts ORDER BY priority_tier ASC, name ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def create_contact(
        self,
        name: str,
        handle: str = "",
        platform: str = "whatsapp",
        priority_tier: int = 2,
        role_note: str = "",
    ) -> dict[str, Any]:
        now_iso = to_iso(utc_now())
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO contacts (name, handle, platform, priority_tier, role_note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name.strip(), handle.strip(), platform, priority_tier, role_note.strip(), now_iso),
            )
            cid = cur.lastrowid
        self.recalculate_all_priorities()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contacts WHERE id = ?", (cid,)).fetchone()
            return dict(row)

    def update_contact(self, contact_id: int, **fields: Any) -> Optional[dict[str, Any]]:
        allowed = {"name", "handle", "platform", "priority_tier", "role_note"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            updates[k] = v.strip() if isinstance(v, str) else v
        with self.connect() as conn:
            existing = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
            if not existing:
                return None
            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE contacts SET {set_clause} WHERE id = ?",
                    tuple(list(updates.values()) + [contact_id]),
                )
        self.recalculate_all_priorities()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
            return dict(row) if row else None

    def delete_contact(self, contact_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.recalculate_all_priorities()
        return deleted

    def recalculate_all_priorities(self) -> None:
        """Re-link unlinked items and recompute follow-up and chat priority scores."""
        now = utc_now()
        with self.connect() as conn:
            contacts = [dict(r) for r in conn.execute("SELECT * FROM contacts").fetchall()]
            by_id = {c["id"]: c for c in contacts}

            def _match(text_hint: str) -> Optional[dict[str, Any]]:
                q = (text_hint or "").strip().lower()
                if not q:
                    return None
                for c in contacts:
                    cname = c["name"].lower()
                    chandle = (c.get("handle") or "").lower()
                    if cname in q or q in cname or (chandle and (chandle in q or q in chandle)):
                        return c
                return None

            fu_rows = conn.execute("SELECT * FROM follow_ups WHERE status = 'open'").fetchall()
            for r in fu_rows:
                cid = r["contact_id"]
                matched = by_id.get(cid) if cid else None
                if matched is None and r["source_platform"] != "telegram_saved":
                    matched = _match(r["chat_title"]) or _match(r["context_snippet"])
                    if matched:
                        cid = matched["id"]
                tier = matched["priority_tier"] if matched else None
                cname = matched["name"] if matched else None
                score, reason = compute_priority_score(
                    tier,
                    r["urgency"],
                    r["source_platform"],
                    r["created_at"],
                    cname,
                    now=now,
                )
                conn.execute(
                    """
                    UPDATE follow_ups
                    SET contact_id = ?, priority_score = ?, priority_reason = ?
                    WHERE id = ?
                    """,
                    (cid, score, reason, r["id"]),
                )

            chat_rows = conn.execute("SELECT * FROM priority_chats").fetchall()
            for r in chat_rows:
                cid = r["contact_id"]
                matched = by_id.get(cid) if cid else None
                if matched is None and r["platform"] != "telegram_saved":
                    matched = _match(r["chat_title"])
                    if matched:
                        cid = matched["id"]
                tier = matched["priority_tier"] if matched else None
                c_score = compute_chat_priority_score(
                    tier,
                    int(r["unread_count"] or 0),
                    bool(r["needs_reply"]),
                    r["platform"],
                )
                conn.execute(
                    """
                    UPDATE priority_chats
                    SET contact_id = ?, priority_score = ?
                    WHERE chat_id = ?
                    """,
                    (cid, c_score, r["chat_id"]),
                )

    def find_contact_by_name_or_handle(self, query: str) -> Optional[dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return None
        for c in self.list_contacts():
            if q in c["name"].lower() or (c["handle"] and q in c["handle"].lower()):
                return c
        return None

    # ---- Projects & Zero-Token Staleness ----
    def list_projects(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        ref_now = now or utc_now()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*, c.name AS owner_name, c.priority_tier AS owner_tier
                FROM projects p
                LEFT JOIN contacts c ON p.owner_contact_id = c.id
                ORDER BY p.last_update_at DESC
                """
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["keywords"] = json.loads(item.pop("keywords_json", "[]") or "[]")
            item["linked_chats"] = json.loads(item.pop("linked_chats_json", "[]") or "[]")
            last_dt = parse_iso(item["last_update_at"]) or ref_now
            days_silent = max(0, int((ref_now - last_dt).total_seconds() // 86400))
            snoozed_dt = parse_iso(item.get("snoozed_until"))
            is_snoozed = bool(snoozed_dt and snoozed_dt > ref_now)
            threshold = int(item.get("stale_days_threshold") or 3)
            is_stale = (
                item.get("status") == "active"
                and days_silent >= threshold
                and not is_snoozed
            )
            item["days_silent"] = days_silent
            item["is_snoozed"] = is_snoozed
            item["is_stale"] = is_stale
            if is_stale:
                owner = item.get("owner_name") or "the team"
                item["stale_prompt"] = (
                    f"No updates on {item['name']} for {days_silent} days "
                    f"(threshold: {threshold}d). Prompt {owner} for the latest status?"
                )
            else:
                item["stale_prompt"] = ""
            items.append(item)
        return items

    def get_project(self, project_id: int, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
        for p in self.list_projects(now=now):
            if p["id"] == project_id:
                return p
        return None

    def create_project(
        self,
        name: str,
        owner_contact_id: Optional[int] = None,
        keywords: Optional[list[str]] = None,
        linked_chats: Optional[list[str]] = None,
        stale_days_threshold: int = 3,
        latest_summary: str = "",
    ) -> dict[str, Any]:
        now_iso = to_iso(utc_now())
        base_slug = slugify(name)
        with self.connect() as conn:
            slug = base_slug
            suffix = 2
            while conn.execute("SELECT 1 FROM projects WHERE slug = ?", (slug,)).fetchone():
                slug = f"{base_slug}-{suffix}"
                suffix += 1
            cur = conn.execute(
                """
                INSERT INTO projects (
                    name, slug, owner_contact_id, keywords_json, linked_chats_json,
                    stale_days_threshold, last_update_at, latest_summary, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                (
                    name.strip(),
                    slug,
                    owner_contact_id,
                    json.dumps(keywords or [name.lower()]),
                    json.dumps(linked_chats or []),
                    stale_days_threshold,
                    now_iso,
                    latest_summary.strip() or f"Tracking started for {name.strip()}.",
                ),
            )
            pid = cur.lastrowid
        return self.get_project(pid)  # type: ignore[return-value]

    def log_project_update(
        self,
        project_id: int,
        summary: str,
        actor_name: str = "Manual update",
        source_platform: str = "manual",
        occurred_at: Optional[str] = None,
        raw_excerpt: str = "",
        source_message_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        ts_dt = parse_iso(occurred_at) or utc_now()
        ts = to_iso(ts_dt)
        clean_mid = (source_message_id or "").strip() or None
        with self.connect() as conn:
            proj = conn.execute(
                "SELECT id, last_update_at FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if not proj:
                return None
            if clean_mid:
                dup = conn.execute(
                    "SELECT id FROM timeline_events WHERE project_id = ? AND source_message_id = ?",
                    (project_id, clean_mid),
                ).fetchone()
                if dup:
                    return self.get_project(project_id)
            conn.execute(
                """
                INSERT INTO timeline_events (
                    project_id, occurred_at, source_platform, actor_name, source_message_id, summary, raw_excerpt
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    ts,
                    source_platform,
                    actor_name.strip() or "Update",
                    clean_mid,
                    summary.strip(),
                    raw_excerpt.strip(),
                ),
            )
            existing_dt = parse_iso(proj["last_update_at"])
            if existing_dt is None or ts_dt >= existing_dt:
                conn.execute(
                    """
                    UPDATE projects
                    SET latest_summary = ?, last_update_at = ?, snoozed_until = NULL
                    WHERE id = ?
                    """,
                    (summary.strip(), ts, project_id),
                )
        return self.get_project(project_id)

    def snooze_project(self, project_id: int, hours: int = 24) -> Optional[dict[str, Any]]:
        until_iso = to_iso(utc_now() + timedelta(hours=hours))
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE projects SET snoozed_until = ? WHERE id = ?",
                (until_iso, project_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_project(project_id)

    # ---- Follow-ups ----
    def list_follow_ups(self, include_done: bool = True) -> list[dict[str, Any]]:
        where = "" if include_done else "WHERE f.status = 'open'"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*,
                       c.name AS contact_name,
                       c.priority_tier AS contact_tier,
                       p.name AS project_name
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                LEFT JOIN projects p ON f.project_id = p.id
                {where}
                ORDER BY
                    CASE WHEN f.status = 'open' THEN 0 ELSE 1 END ASC,
                    f.priority_score DESC,
                    f.created_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def create_follow_up(
        self,
        title: str,
        context_snippet: str = "",
        source_platform: str = "manual",
        chat_title: str = "",
        contact_id: Optional[int] = None,
        project_id: Optional[int] = None,
        urgency: int = 2,
        due_hint: str = "",
        created_at: Optional[str] = None,
        source_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        created_iso = to_iso(parse_iso(created_at) or utc_now())
        clean_mid = (source_message_id or "").strip() or None
        tier: Optional[int] = None
        cname: Optional[str] = None
        with self.connect() as conn:
            if clean_mid:
                existing = conn.execute(
                    """
                    SELECT f.*, c.name AS contact_name, c.priority_tier AS contact_tier, p.name AS project_name
                    FROM follow_ups f
                    LEFT JOIN contacts c ON f.contact_id = c.id
                    LEFT JOIN projects p ON f.project_id = p.id
                    WHERE f.source_message_id = ?
                    """,
                    (clean_mid,),
                ).fetchone()
                if existing:
                    return dict(existing)
            if contact_id:
                crow = conn.execute(
                    "SELECT priority_tier, name FROM contacts WHERE id = ?", (contact_id,)
                ).fetchone()
                if crow:
                    tier, cname = crow["priority_tier"], crow["name"]
            score, reason = compute_priority_score(
                tier, urgency, source_platform, created_iso, cname
            )
            cur = conn.execute(
                """
                INSERT INTO follow_ups (
                    title, context_snippet, source_platform, chat_title, source_message_id,
                    contact_id, project_id, urgency, priority_score,
                    priority_reason, due_hint, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (
                    title.strip(),
                    context_snippet.strip(),
                    source_platform,
                    chat_title.strip(),
                    clean_mid,
                    contact_id,
                    project_id,
                    urgency,
                    score,
                    reason,
                    due_hint.strip(),
                    created_iso,
                ),
            )
            fid = cur.lastrowid
            row = conn.execute(
                """
                SELECT f.*, c.name AS contact_name, c.priority_tier AS contact_tier, p.name AS project_name
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                LEFT JOIN projects p ON f.project_id = p.id
                WHERE f.id = ?
                """,
                (fid,),
            ).fetchone()
            return dict(row)

    def patch_follow_up(
        self,
        followup_id: int,
        status: Optional[str] = None,
        urgency: Optional[int] = None,
        title: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT f.*, c.name AS contact_name, c.priority_tier AS contact_tier
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                WHERE f.id = ?
                """,
                (followup_id,),
            ).fetchone()
            if not existing:
                return None
            new_status = status or existing["status"]
            new_urg = urgency if urgency is not None else existing["urgency"]
            new_title = title.strip() if title else existing["title"]
            completed_at = (
                to_iso(utc_now()) if new_status == "done" and existing["status"] != "done"
                else (None if new_status == "open" else existing["completed_at"])
            )
            score, reason = compute_priority_score(
                existing["contact_tier"],
                new_urg,
                existing["source_platform"],
                existing["created_at"],
                existing["contact_name"],
            )
            conn.execute(
                """
                UPDATE follow_ups
                SET status = ?, urgency = ?, title = ?, completed_at = ?,
                    priority_score = ?, priority_reason = ?
                WHERE id = ?
                """,
                (new_status, new_urg, new_title, completed_at, score, reason, followup_id),
            )
            row = conn.execute(
                """
                SELECT f.*, c.name AS contact_name, c.priority_tier AS contact_tier, p.name AS project_name
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                LEFT JOIN projects p ON f.project_id = p.id
                WHERE f.id = ?
                """,
                (followup_id,),
            ).fetchone()
            return dict(row)

    # ---- Priority Chats ----
    def list_priority_chats(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT pc.*, c.name AS contact_name, c.priority_tier AS contact_tier
                FROM priority_chats pc
                LEFT JOIN contacts c ON pc.contact_id = c.id
                ORDER BY pc.priority_score DESC, pc.last_message_at DESC
                """
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["needs_reply"] = bool(d["needs_reply"])
                out.append(d)
            return out

    def upsert_priority_chat(
        self,
        chat_id: str,
        chat_title: str,
        platform: str,
        contact_id: Optional[int],
        unread_count: int,
        last_message_preview: str,
        last_message_at: str,
        needs_reply: bool,
    ) -> None:
        tier: Optional[int] = None
        with self.connect() as conn:
            if contact_id:
                row = conn.execute(
                    "SELECT priority_tier FROM contacts WHERE id = ?", (contact_id,)
                ).fetchone()
                if row:
                    tier = row["priority_tier"]
            score = compute_chat_priority_score(tier, unread_count, needs_reply, platform)
            conn.execute(
                """
                INSERT INTO priority_chats (
                    chat_id, chat_title, platform, contact_id, unread_count,
                    last_message_preview, last_message_at, needs_reply, priority_score
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_title = excluded.chat_title,
                    platform = excluded.platform,
                    contact_id = excluded.contact_id,
                    unread_count = excluded.unread_count,
                    last_message_preview = excluded.last_message_preview,
                    last_message_at = excluded.last_message_at,
                    needs_reply = excluded.needs_reply,
                    priority_score = excluded.priority_score
                """,
                (
                    chat_id,
                    chat_title,
                    platform,
                    contact_id,
                    unread_count,
                    last_message_preview[:240],
                    last_message_at,
                    1 if needs_reply else 0,
                    score,
                ),
            )

    # ---- Timeline ----
    def list_timeline(
        self,
        project_id: Optional[int] = None,
        source_platform: Optional[str] = None,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("t.project_id = ?")
            params.append(project_id)
        if source_platform:
            clauses.append("t.source_platform = ?")
            params.append(source_platform)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT t.*, p.name AS project_name, p.slug AS project_slug
                FROM timeline_events t
                JOIN projects p ON t.project_id = p.id
                {where_sql}
                ORDER BY t.occurred_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- Local Calendar Mirror / Fallback ----
    def list_local_calendar_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT ce.*, p.name AS project_name
                FROM calendar_events ce
                LEFT JOIN projects p ON ce.project_id = p.id
                ORDER BY ce.start_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def create_local_calendar_event(
        self,
        title: str,
        start_at: str,
        end_at: str,
        location: str = "",
        notes: str = "",
        project_id: Optional[int] = None,
        gcal_event_id: Optional[str] = None,
        sync_source: str = "local",
    ) -> dict[str, Any]:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO calendar_events (
                    gcal_event_id, title, start_at, end_at, location, notes, project_id, sync_source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gcal_event_id,
                    title.strip(),
                    start_at.strip(),
                    end_at.strip(),
                    location.strip(),
                    notes.strip(),
                    project_id,
                    sync_source,
                ),
            )
            row = conn.execute(
                """
                SELECT ce.*, p.name AS project_name
                FROM calendar_events ce
                LEFT JOIN projects p ON ce.project_id = p.id
                WHERE ce.id = ?
                """,
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def update_local_calendar_event(
        self,
        event_id: int,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        allowed = {"title", "start_at", "end_at", "location", "notes", "project_id"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM calendar_events WHERE id = ?", (event_id,)
            ).fetchone()
            if not existing:
                return None
            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                vals = list(updates.values()) + [event_id]
                conn.execute(
                    f"UPDATE calendar_events SET {set_clause} WHERE id = ?",
                    tuple(vals),
                )
            row = conn.execute(
                """
                SELECT ce.*, p.name AS project_name
                FROM calendar_events ce
                LEFT JOIN projects p ON ce.project_id = p.id
                WHERE ce.id = ?
                """,
                (event_id,),
            ).fetchone()
            return dict(row)

    def delete_local_calendar_event(self, event_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM calendar_events WHERE id = ?", (event_id,)
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
            return dict(row)

    # ---- Cursors & Sync Audit ----
    def get_sync_cursor(self, chat_id: str) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT last_message_id FROM sync_cursors WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            return row["last_message_id"] if row else None

    def set_sync_cursor(self, chat_id: str, last_message_id: str) -> None:
        self.set_sync_cursors_batch({chat_id: last_message_id})

    def set_sync_cursors_batch(self, cursors: dict[str, str]) -> None:
        """Atomically commit multiple chat cursors after consolidation persistence."""
        if not cursors:
            return
        now_iso = to_iso(utc_now())
        rows = [(cid, mid, now_iso) for cid, mid in cursors.items() if cid and mid]
        if not rows:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO sync_cursors (chat_id, last_message_id, last_synced_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    last_message_id = excluded.last_message_id,
                    last_synced_at = excluded.last_synced_at
                """,
                rows,
            )

    def search_local_messages(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Search timeline events, follow-ups, and chat previews locally."""
        clean = query.strip()
        if not clean:
            return []
        pattern = f"%{clean}%"
        results: list[dict[str, Any]] = []
        with self.connect() as conn:
            tl = conn.execute(
                """
                SELECT t.occurred_at AS timestamp, t.source_platform AS platform,
                       t.actor_name AS sender_name, p.name AS chat_title,
                       COALESCE(NULLIF(t.raw_excerpt, ''), t.summary) AS text
                FROM timeline_events t
                JOIN projects p ON t.project_id = p.id
                WHERE t.summary LIKE ? OR t.raw_excerpt LIKE ? OR t.actor_name LIKE ?
                ORDER BY t.occurred_at DESC
                LIMIT ?
                """,
                (pattern, pattern, pattern, limit),
            ).fetchall()
            results.extend(dict(r) for r in tl)

            fu = conn.execute(
                """
                SELECT f.created_at AS timestamp, f.source_platform AS platform,
                       COALESCE(c.name, f.chat_title) AS sender_name, f.chat_title AS chat_title,
                       COALESCE(NULLIF(f.context_snippet, ''), f.title) AS text
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                WHERE f.title LIKE ? OR f.context_snippet LIKE ?
                ORDER BY f.created_at DESC
                LIMIT ?
                """,
                (pattern, pattern, limit),
            ).fetchall()
            results.extend(dict(r) for r in fu)

            chats = conn.execute(
                """
                SELECT last_message_at AS timestamp, platform,
                       chat_title AS sender_name, chat_title,
                       last_message_preview AS text
                FROM priority_chats
                WHERE last_message_preview LIKE ? OR chat_title LIKE ?
                ORDER BY last_message_at DESC
                LIMIT ?
                """,
                (pattern, pattern, limit),
            ).fetchall()
            results.extend(dict(r) for r in chats)

        seen: set[tuple[str, str]] = set()
        deduped: list[dict[str, Any]] = []
        for item in sorted(results, key=lambda x: str(x.get("timestamp") or ""), reverse=True):
            key = (str(item.get("chat_title") or ""), str(item.get("text") or "")[:100])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
            if len(deduped) >= limit:
                break
        return deduped

    def record_sync_run(
        self,
        mode: str,
        messages_scanned: int,
        followups_added: int,
        timeline_added: int,
        ai_engine_used: str,
    ) -> dict[str, Any]:
        now_iso = to_iso(utc_now())
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_runs (
                    ran_at, mode, messages_scanned, followups_added, timeline_added, ai_engine_used
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_iso, mode, messages_scanned, followups_added, timeline_added, ai_engine_used),
            )
            row = conn.execute("SELECT * FROM sync_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def get_last_sync_run(self) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None
