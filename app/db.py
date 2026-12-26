from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from app.config import get_db_path

TIER_WEIGHTS = {1: 30.0, 2: 18.0, 3: 8.0}
TIER_LABELS = {1: "P1 VIP", 2: "P2 Priority", 3: "P3 Standard"}
COMMITMENT_TYPES = {"i_owe", "waiting_on", "note"}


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


def _normalize_commitment_type(value: Optional[str], source_platform: str = "manual") -> str:
    low = (value or "").strip().lower()
    if low in COMMITMENT_TYPES:
        return low
    if source_platform == "telegram_saved":
        return "note"
    return "i_owe"


def _match_contact_record(text_hint: str, contacts: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """
    Safely match a contact by exact handle, exact name, or word-bounded full name.
    Avoids false-positive short reverse-substring matches (e.g. 'Al' matching 'Alex').
    """
    raw = (text_hint or "").strip().lower()
    if not raw:
        return None

    # Pass 1: exact handle or exact full name match
    for c in contacts:
        cname = c["name"].strip().lower()
        chandle = (c.get("handle") or "").strip().lower()
        if raw == cname or (chandle and raw == chandle):
            return c

    # Pass 2: word-bounded full contact name or explicit handle contained inside text_hint
    for c in contacts:
        cname = c["name"].strip().lower()
        chandle = (c.get("handle") or "").strip().lower()
        if len(cname) >= 3 and re.search(rf"(?<!\w){re.escape(cname)}(?!\w)", raw):
            return c
        if chandle and len(chandle) >= 3 and chandle in raw:
            return c

    # Pass 3: full query matches a distinctive name token (>= 4 chars) only when query itself is >= 4 chars
    if len(raw) >= 4:
        for c in contacts:
            cname = c["name"].strip().lower()
            if re.search(rf"(?<!\w){re.escape(raw)}(?!\w)", cname):
                return c
    return None


def compute_priority_score(
    priority_tier: Optional[int],
    urgency: int,
    source_platform: str,
    created_at_iso: Optional[str],
    contact_name: Optional[str] = None,
    now: Optional[datetime] = None,
    commitment_type: str = "i_owe",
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
    ctype = _normalize_commitment_type(commitment_type, source_platform)
    if ctype == "waiting_on":
        parts.append("Waiting on")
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


def _build_fts5_query(raw_query: str) -> str:
    """Sanitize freeform user search text into a safe FTS5 prefix query."""
    tokens = re.findall(r"[A-Za-z0-9_]+", raw_query)
    if not tokens:
        return ""
    return " AND ".join(f'"{tok}"*' for tok in tokens[:8])


class Database:
    """SQLite WAL + FTS5 persistence layer for OneLook."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.fts5_enabled = False
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA synchronous = NORMAL")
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
            conn.execute("PRAGMA journal_mode = WAL")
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
                    chat_id TEXT NOT NULL DEFAULT '',
                    chat_title TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT,
                    contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                    urgency INTEGER NOT NULL DEFAULT 2,
                    commitment_type TEXT NOT NULL DEFAULT 'i_owe',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    resolution_note TEXT NOT NULL DEFAULT '',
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
                    sync_source TEXT NOT NULL DEFAULT 'local',
                    is_all_day INTEGER NOT NULL DEFAULT 0,
                    calendar_id TEXT NOT NULL DEFAULT 'primary'
                );

                CREATE TABLE IF NOT EXISTS sync_cursors (
                    chat_id TEXT PRIMARY KEY,
                    last_message_id TEXT NOT NULL,
                    cursor_token TEXT NOT NULL DEFAULT '',
                    last_sort_key TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL UNIQUE,
                    chat_id TEXT NOT NULL,
                    chat_title TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    sender_handle TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    timestamp TEXT NOT NULL,
                    sort_key TEXT NOT NULL DEFAULT '',
                    is_from_me INTEGER NOT NULL DEFAULT 0,
                    forwarded_from TEXT NOT NULL DEFAULT '',
                    attachment_label TEXT NOT NULL DEFAULT '',
                    attachment_local_path TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
                ON messages(chat_id, timestamp DESC);

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ran_at TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    messages_scanned INTEGER NOT NULL DEFAULT 0,
                    followups_added INTEGER NOT NULL DEFAULT 0,
                    timeline_added INTEGER NOT NULL DEFAULT 0,
                    ai_engine_used TEXT NOT NULL DEFAULT 'local-fallback'
                );

                CREATE TABLE IF NOT EXISTS sync_locks (
                    lock_name TEXT PRIMARY KEY,
                    owner_pid INTEGER NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )

            # Backward-compatible ALTER TABLE migrations for existing databases
            migrations: list[tuple[str, str, str]] = [
                ("follow_ups", "chat_id", "TEXT NOT NULL DEFAULT ''"),
                ("follow_ups", "source_message_id", "TEXT"),
                ("follow_ups", "commitment_type", "TEXT NOT NULL DEFAULT 'i_owe'"),
                ("follow_ups", "confidence", "REAL NOT NULL DEFAULT 1.0"),
                ("follow_ups", "resolution_note", "TEXT NOT NULL DEFAULT ''"),
                ("timeline_events", "source_message_id", "TEXT"),
                ("calendar_events", "is_all_day", "INTEGER NOT NULL DEFAULT 0"),
                ("calendar_events", "calendar_id", "TEXT NOT NULL DEFAULT 'primary'"),
                ("sync_cursors", "cursor_token", "TEXT NOT NULL DEFAULT ''"),
                ("sync_cursors", "last_sort_key", "TEXT NOT NULL DEFAULT ''"),
            ]
            col_cache: dict[str, set[str]] = {}
            for tbl, col, ddl in migrations:
                if tbl not in col_cache:
                    col_cache[tbl] = {
                        r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                    }
                if col not in col_cache[tbl]:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
                    col_cache[tbl].add(col)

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

            # Optional FTS5 full-text search index over archived messages
            try:
                conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                        chat_title,
                        sender_name,
                        text,
                        forwarded_from,
                        content='messages',
                        content_rowid='id'
                    );

                    CREATE TRIGGER IF NOT EXISTS trg_messages_ai AFTER INSERT ON messages BEGIN
                        INSERT INTO messages_fts(rowid, chat_title, sender_name, text, forwarded_from)
                        VALUES (new.id, new.chat_title, new.sender_name, new.text, new.forwarded_from);
                    END;

                    CREATE TRIGGER IF NOT EXISTS trg_messages_ad AFTER DELETE ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, chat_title, sender_name, text, forwarded_from)
                        VALUES ('delete', old.id, old.chat_title, old.sender_name, old.text, old.forwarded_from);
                    END;

                    CREATE TRIGGER IF NOT EXISTS trg_messages_au AFTER UPDATE ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, chat_title, sender_name, text, forwarded_from)
                        VALUES ('delete', old.id, old.chat_title, old.sender_name, old.text, old.forwarded_from);
                        INSERT INTO messages_fts(rowid, chat_title, sender_name, text, forwarded_from)
                        VALUES (new.id, new.chat_title, new.sender_name, new.text, new.forwarded_from);
                    END;
                    """
                )
                self.fts5_enabled = True
            except sqlite3.OperationalError:
                self.fts5_enabled = False

    def get_health_info(self) -> dict[str, Any]:
        """Return SQLite journal mode, FTS5 status, and archived message count."""
        with self.connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        return {
            "journal_mode": str(journal_mode),
            "fts5_enabled": self.fts5_enabled,
            "archived_messages": int(msg_count),
        }

    # ---- Cross-Process Lease Lock ----
    def acquire_lock(self, lock_name: str = "consolidate", ttl_seconds: int = 300) -> bool:
        """Acquire a cross-process SQLite lease lock atomically using BEGIN IMMEDIATE."""
        now = utc_now()
        now_iso = to_iso(now)
        exp_iso = to_iso(now + timedelta(seconds=ttl_seconds))
        pid = os.getpid()

        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner_pid, expires_at FROM sync_locks WHERE lock_name = ?",
                (lock_name,),
            ).fetchone()
            if row is not None:
                exp_dt = parse_iso(row["expires_at"])
                if exp_dt is not None and exp_dt > now:
                    conn.execute("ROLLBACK")
                    return False
                conn.execute("DELETE FROM sync_locks WHERE lock_name = ?", (lock_name,))
            conn.execute(
                """
                INSERT INTO sync_locks (lock_name, owner_pid, acquired_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (lock_name, pid, now_iso, exp_iso),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return False
        finally:
            conn.close()

    def release_lock(self, lock_name: str = "consolidate") -> None:
        """Release the cross-process lease lock if owned by this process."""
        pid = os.getpid()
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sync_locks WHERE lock_name = ? AND owner_pid = ?",
                (lock_name, pid),
            )

    def delete_chat_and_items(self, chat_id: str = "", chat_title: str = "") -> dict[str, int]:
        """Remove a muted/ignored chat from priority_chats and dismiss its open follow-ups."""
        cid = (chat_id or "").strip()
        ctitle = (chat_title or "").strip()
        chats_removed = 0
        followups_removed = 0
        with self.connect() as conn:
            if cid:
                chats_removed += conn.execute(
                    "DELETE FROM priority_chats WHERE chat_id = ?", (cid,)
                ).rowcount
                followups_removed += conn.execute(
                    "DELETE FROM follow_ups WHERE status = 'open' AND chat_id = ?", (cid,)
                ).rowcount
            if ctitle:
                chats_removed += conn.execute(
                    "DELETE FROM priority_chats WHERE LOWER(chat_title) = LOWER(?)", (ctitle,)
                ).rowcount
                followups_removed += conn.execute(
                    "DELETE FROM follow_ups WHERE status = 'open' AND LOWER(chat_title) = LOWER(?)",
                    (ctitle,),
                ).rowcount
        return {"chats_removed": chats_removed, "followups_removed": followups_removed}

    def clear_all_data(self) -> None:
        """Remove all seeded demo or runtime records cleanly so the user can start fresh in Live Mode."""
        with self.connect() as conn:
            for tbl in (
                "follow_ups",
                "timeline_events",
                "priority_chats",
                "calendar_events",
                "messages",
                "sync_cursors",
                "sync_runs",
                "projects",
                "contacts",
            ):
                conn.execute(f"DELETE FROM {tbl}")

    def seed_demo_data_if_empty(self, force: bool = False) -> bool:
        """Populate realistic WhatsApp + Telegram Saved Messages + Project + Calendar data once (Demo Mode only)."""
        if not force:
            from app.config import load_settings

            if not load_settings().demo_mode:
                return False
        with self.connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            runs = conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
            if count > 0 or runs > 0:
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
                    "i_owe",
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
                    "note",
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
                    "waiting_on",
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
                    "i_owe",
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
                    "note",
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
                    "i_owe",
                    "Low priority",
                    t_1d,
                ),
            ]
            for title, snippet, plat, chat_t, cid, pid, urg, ctype, due, created in raw_followups:
                tier = None
                cname = None
                if cid:
                    row = conn.execute(
                        "SELECT priority_tier, name FROM contacts WHERE id = ?", (cid,)
                    ).fetchone()
                    if row:
                        tier, cname = row["priority_tier"], row["name"]
                score, reason = compute_priority_score(
                    tier, urg, plat, created, cname, now=now, commitment_type=ctype
                )
                conn.execute(
                    """
                    INSERT INTO follow_ups (
                        title, context_snippet, source_platform, chat_title,
                        contact_id, project_id, urgency, commitment_type, priority_score,
                        priority_reason, due_hint, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                    """,
                    (
                        title,
                        snippet,
                        plat,
                        chat_t,
                        cid,
                        pid,
                        urg,
                        ctype,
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

            # Seed sample archived messages so FTS5 search works immediately in Demo Mode
            messages_seed = [
                ("demo-seed-1", "demo-wa-marcus", "Marcus Chen", "whatsapp", "Marcus Chen", "@marcus_c", "Can you confirm the revised Atlas SLA wording before Thursday noon?", t_2h, "0001", 0, "", "", ""),
                ("demo-seed-2", "demo-tg-saved", "Saved Messages", "telegram_saved", "Saved Messages", "@self", "Check Harbor DNS rollback steps before Friday freeze", t_5h, "0002", 1, "Harbor Infra", "", ""),
                ("demo-seed-3", "demo-wa-elena", "Elena Rostova", "whatsapp", "Elena Rostova", "@elena_r", "Waiting on cloud vendor to lock our maintenance window.", t_5d, "0003", 0, "", "", ""),
                ("demo-seed-4", "demo-tg-liam", "Liam Tan", "telegram", "Liam Tan", "@liamtan", "Dropped v3 board slides in Figma, let me know if metric cards look crisp.", t_1d, "0004", 0, "", "", ""),
            ]
            conn.executemany(
                """
                INSERT OR IGNORE INTO messages (
                    message_id, chat_id, chat_title, platform, sender_name, sender_handle,
                    text, timestamp, sort_key, is_from_me, forwarded_from, attachment_label, attachment_local_path
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                messages_seed,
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
                    0,
                    "primary",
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
                    0,
                    "primary",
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
                    0,
                    "primary",
                ),
            ]
            conn.executemany(
                """
                INSERT INTO calendar_events (
                    gcal_event_id, title, start_at, end_at, location, notes, project_id, sync_source, is_all_day, calendar_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

            fu_rows = conn.execute("SELECT * FROM follow_ups WHERE status = 'open'").fetchall()
            for r in fu_rows:
                cid = r["contact_id"]
                matched = by_id.get(cid) if cid else None
                if matched is None and r["source_platform"] != "telegram_saved":
                    matched = _match_contact_record(r["chat_title"], contacts) or _match_contact_record(
                        r["context_snippet"], contacts
                    )
                    if matched:
                        cid = matched["id"]
                tier = matched["priority_tier"] if matched else None
                cname = matched["name"] if matched else None
                ctype = r["commitment_type"] if "commitment_type" in r.keys() else "i_owe"
                score, reason = compute_priority_score(
                    tier,
                    r["urgency"],
                    r["source_platform"],
                    r["created_at"],
                    cname,
                    now=now,
                    commitment_type=ctype,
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
                    matched = _match_contact_record(r["chat_title"], contacts)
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
        return _match_contact_record(query, self.list_contacts())

    # ---- Projects & Zero-Token Staleness ----
    def list_projects(self, now: Optional[datetime] = None, include_archived: bool = False) -> list[dict[str, Any]]:
        ref_now = now or utc_now()
        where_sql = "" if include_archived else "WHERE p.status != 'archived'"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.name AS owner_name, c.priority_tier AS owner_tier
                FROM projects p
                LEFT JOIN contacts c ON p.owner_contact_id = c.id
                {where_sql}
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
        for p in self.list_projects(now=now, include_archived=True):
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

    def update_project(self, project_id: int, **fields: Any) -> Optional[dict[str, Any]]:
        updates: dict[str, Any] = {}
        if "name" in fields and fields["name"] is not None:
            updates["name"] = str(fields["name"]).strip()
        if "owner_contact_id" in fields:
            updates["owner_contact_id"] = fields["owner_contact_id"]
        if "keywords" in fields and fields["keywords"] is not None:
            updates["keywords_json"] = json.dumps([str(k).strip() for k in fields["keywords"] if str(k).strip()])
        if "linked_chats" in fields and fields["linked_chats"] is not None:
            updates["linked_chats_json"] = json.dumps([str(c).strip() for c in fields["linked_chats"] if str(c).strip()])
        if "stale_days_threshold" in fields and fields["stale_days_threshold"] is not None:
            updates["stale_days_threshold"] = max(1, min(60, int(fields["stale_days_threshold"])))
        if "latest_summary" in fields and fields["latest_summary"] is not None:
            updates["latest_summary"] = str(fields["latest_summary"]).strip()
        if "status" in fields and fields["status"] in ("active", "archived"):
            updates["status"] = fields["status"]

        with self.connect() as conn:
            existing = conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not existing:
                return None
            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE projects SET {set_clause} WHERE id = ?",
                    tuple(list(updates.values()) + [project_id]),
                )
        return self.get_project(project_id)

    def delete_project(self, project_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            return cur.rowcount > 0

    def _insert_timeline_conn(
        self,
        conn: sqlite3.Connection,
        project_id: int,
        summary: str,
        actor_name: str = "Manual update",
        source_platform: str = "manual",
        occurred_at: Optional[str] = None,
        raw_excerpt: str = "",
        source_message_id: Optional[str] = None,
    ) -> tuple[bool, bool]:
        """Insert a timeline event inside an existing connection. Returns (project_found, inserted)."""
        ts_dt = parse_iso(occurred_at) or utc_now()
        ts = to_iso(ts_dt)
        clean_mid = (source_message_id or "").strip() or None
        proj = conn.execute(
            "SELECT id, last_update_at FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if not proj:
            return False, False
        if clean_mid:
            dup = conn.execute(
                "SELECT id FROM timeline_events WHERE project_id = ? AND source_message_id = ?",
                (project_id, clean_mid),
            ).fetchone()
            if dup:
                return True, False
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
        return True, True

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
        with self.connect() as conn:
            found, _ = self._insert_timeline_conn(
                conn,
                project_id=project_id,
                summary=summary,
                actor_name=actor_name,
                source_platform=source_platform,
                occurred_at=occurred_at,
                raw_excerpt=raw_excerpt,
                source_message_id=source_message_id,
            )
            if not found:
                return None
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

    def find_best_chat_for_project(self, project: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Find the best known priority_chat for a project (linked chats first, then owner contact)."""
        chats = self.list_priority_chats()
        linked = {lc.strip().lower() for lc in project.get("linked_chats", []) if lc.strip()}
        for ch in chats:
            if ch["chat_title"].strip().lower() in linked:
                return ch
        owner_id = project.get("owner_contact_id")
        if owner_id:
            for ch in chats:
                if ch.get("contact_id") == owner_id:
                    return ch
        owner_name = (project.get("owner_name") or "").strip().lower()
        if owner_name:
            for ch in chats:
                if owner_name in ch["chat_title"].strip().lower():
                    return ch
        return None

    # ---- Follow-ups ----
    def list_follow_ups(self, include_done: bool = True, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        where = "" if include_done else "WHERE f.status = 'open'"
        ref_now = now or utc_now()
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*,
                       c.name AS contact_name,
                       c.priority_tier AS contact_tier,
                       p.name AS project_name,
                       COALESCE(NULLIF(f.chat_id, ''), (
                           SELECT pc.chat_id FROM priority_chats pc
                           WHERE LOWER(pc.chat_title) = LOWER(f.chat_title)
                           LIMIT 1
                       ), '') AS resolved_chat_id
                FROM follow_ups f
                LEFT JOIN contacts c ON f.contact_id = c.id
                LEFT JOIN projects p ON f.project_id = p.id
                {where}
                """
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["chat_id"] = item.pop("resolved_chat_id", "") or item.get("chat_id") or ""
            item["commitment_type"] = _normalize_commitment_type(
                item.get("commitment_type"), item.get("source_platform", "manual")
            )
            if item["status"] == "open":
                # Live age-aware score so aging follow-ups rise automatically over time
                live_score, live_reason = compute_priority_score(
                    item.get("contact_tier"),
                    int(item.get("urgency") or 2),
                    str(item.get("source_platform") or "manual"),
                    item.get("created_at"),
                    item.get("contact_name"),
                    now=ref_now,
                    commitment_type=item["commitment_type"],
                )
                item["priority_score"] = live_score
                item["priority_reason"] = live_reason
            items.append(item)

        items.sort(
            key=lambda x: (
                0 if x["status"] == "open" else 1,
                -float(x.get("priority_score") or 0.0),
                -(parse_iso(x.get("created_at")).timestamp() if parse_iso(x.get("created_at")) else 0.0),
            )
        )
        return items

    def _create_follow_up_conn(
        self,
        conn: sqlite3.Connection,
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
        commitment_type: str = "i_owe",
        confidence: float = 1.0,
        chat_id: str = "",
    ) -> tuple[dict[str, Any], bool]:
        created_iso = to_iso(parse_iso(created_at) or utc_now())
        clean_mid = (source_message_id or "").strip() or None
        ctype = _normalize_commitment_type(commitment_type, source_platform)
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
                return dict(existing), False

        tier: Optional[int] = None
        cname: Optional[str] = None
        if contact_id:
            crow = conn.execute(
                "SELECT priority_tier, name FROM contacts WHERE id = ?", (contact_id,)
            ).fetchone()
            if crow:
                tier, cname = crow["priority_tier"], crow["name"]
            else:
                contact_id = None

        if project_id:
            prow = conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not prow:
                project_id = None

        score, reason = compute_priority_score(
            tier, urgency, source_platform, created_iso, cname, commitment_type=ctype
        )
        cur = conn.execute(
            """
            INSERT INTO follow_ups (
                title, context_snippet, source_platform, chat_id, chat_title, source_message_id,
                contact_id, project_id, urgency, commitment_type, confidence, priority_score,
                priority_reason, due_hint, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (
                title.strip(),
                context_snippet.strip(),
                source_platform,
                chat_id.strip(),
                chat_title.strip(),
                clean_mid,
                contact_id,
                project_id,
                max(1, min(3, int(urgency or 2))),
                ctype,
                max(0.0, min(1.0, float(confidence))),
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
        return dict(row), True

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
        commitment_type: str = "i_owe",
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            item, _ = self._create_follow_up_conn(
                conn,
                title=title,
                context_snippet=context_snippet,
                source_platform=source_platform,
                chat_title=chat_title,
                contact_id=contact_id,
                project_id=project_id,
                urgency=urgency,
                due_hint=due_hint,
                created_at=created_at,
                source_message_id=source_message_id,
                commitment_type=commitment_type,
                confidence=confidence,
            )
            return item

    def patch_follow_up(
        self,
        followup_id: int,
        status: Optional[str] = None,
        urgency: Optional[int] = None,
        title: Optional[str] = None,
        commitment_type: Optional[str] = None,
        resolution_note: Optional[str] = None,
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
            new_ctype = (
                _normalize_commitment_type(commitment_type, existing["source_platform"])
                if commitment_type
                else existing["commitment_type"]
            )
            new_note = resolution_note.strip() if resolution_note is not None else existing["resolution_note"]
            completed_at = (
                to_iso(utc_now())
                if new_status == "done" and existing["status"] != "done"
                else (None if new_status == "open" else existing["completed_at"])
            )
            score, reason = compute_priority_score(
                existing["contact_tier"],
                new_urg,
                existing["source_platform"],
                existing["created_at"],
                existing["contact_name"],
                commitment_type=new_ctype,
            )
            conn.execute(
                """
                UPDATE follow_ups
                SET status = ?, urgency = ?, title = ?, commitment_type = ?, resolution_note = ?,
                    completed_at = ?, priority_score = ?, priority_reason = ?
                WHERE id = ?
                """,
                (new_status, new_urg, new_title, new_ctype, new_note, completed_at, score, reason, followup_id),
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

    def delete_follow_up(self, followup_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM follow_ups WHERE id = ?", (followup_id,))
            return cur.rowcount > 0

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

    def _upsert_priority_chat_conn(
        self,
        conn: sqlite3.Connection,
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
        if contact_id:
            row = conn.execute(
                "SELECT priority_tier FROM contacts WHERE id = ?", (contact_id,)
            ).fetchone()
            if row:
                tier = row["priority_tier"]
            else:
                contact_id = None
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
        with self.connect() as conn:
            self._upsert_priority_chat_conn(
                conn,
                chat_id=chat_id,
                chat_title=chat_title,
                platform=platform,
                contact_id=contact_id,
                unread_count=unread_count,
                last_message_preview=last_message_preview,
                last_message_at=last_message_at,
                needs_reply=needs_reply,
            )

    # ---- Raw Message Archive & Sliding Context ----
    def _archive_messages_conn(self, conn: sqlite3.Connection, raw_messages: list[dict[str, Any]]) -> int:
        inserted = 0
        for m in raw_messages:
            mid = str(m.get("message_id") or "").strip()
            cid = str(m.get("chat_id") or "").strip()
            if not mid or not cid:
                continue
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    message_id, chat_id, chat_title, platform, sender_name, sender_handle,
                    text, timestamp, sort_key, is_from_me, forwarded_from,
                    attachment_label, attachment_local_path
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    cid,
                    str(m.get("chat_title") or "Chat"),
                    str(m.get("platform") or "whatsapp"),
                    str(m.get("sender_name") or ""),
                    str(m.get("sender_handle") or ""),
                    str(m.get("text") or ""),
                    str(m.get("timestamp") or to_iso(utc_now())),
                    str(m.get("sort_key") or ""),
                    1 if m.get("is_from_me") else 0,
                    str(m.get("forwarded_from") or ""),
                    str(m.get("attachment_label") or ""),
                    str(m.get("attachment_local_path") or ""),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
        return inserted

    def get_recent_messages_for_chats(self, chat_ids: list[str], per_chat: int = 5) -> dict[str, list[dict[str, Any]]]:
        """Return the last N archived messages per chat for sliding-window thread context."""
        out: dict[str, list[dict[str, Any]]] = {}
        if not chat_ids:
            return out
        with self.connect() as conn:
            for cid in chat_ids:
                rows = conn.execute(
                    """
                    SELECT message_id, chat_id, chat_title, platform, sender_name, text,
                           timestamp, is_from_me, forwarded_from
                    FROM messages
                    WHERE chat_id = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT ?
                    """,
                    (cid, per_chat),
                ).fetchall()
                if rows:
                    out[cid] = [dict(r) for r in reversed(rows)]
        return out

    # ---- Atomic Triage Persistence ----
    def apply_triage_batch(
        self,
        *,
        follow_ups: list[dict[str, Any]],
        timeline_events: list[dict[str, Any]],
        chat_snapshots: list[dict[str, Any]],
        chat_reply_flags: dict[str, bool],
        pending_cursors: dict[str, Any],
        raw_messages: list[dict[str, Any]],
        resolved_followups: list[dict[str, Any]],
        mode: str,
        messages_count: int,
        engine_used: str,
    ) -> dict[str, Any]:
        """
        Persist raw messages, follow-ups, timeline events, optional resolution notes,
        priority chats, sync cursors, and sync run record in ONE atomic SQLite transaction.
        """
        now_iso = to_iso(utc_now())
        followups_added = 0
        timeline_added = 0
        messages_archived = 0
        followups_resolved = 0

        with self.connect() as conn:
            contacts = [dict(r) for r in conn.execute("SELECT * FROM contacts").fetchall()]
            messages_archived = self._archive_messages_conn(conn, raw_messages)

            existing_titles = {
                str(r["title"]).lower()
                for r in conn.execute("SELECT title FROM follow_ups").fetchall()
            }

            for item in follow_ups:
                title = str(item.get("title") or "").strip()
                src_mid = str(item.get("source_message_id") or "").strip() or None
                if not title:
                    continue
                if not src_mid and title.lower() in existing_titles:
                    continue
                created, inserted = self._create_follow_up_conn(
                    conn,
                    title=title,
                    context_snippet=str(item.get("context_snippet") or ""),
                    source_platform=str(item.get("source_platform") or "whatsapp"),
                    chat_id=str(item.get("chat_id") or ""),
                    chat_title=str(item.get("chat_title") or ""),
                    contact_id=item.get("contact_id"),
                    project_id=item.get("project_id"),
                    urgency=int(item.get("urgency") or 2),
                    due_hint=str(item.get("due_hint") or ""),
                    created_at=item.get("created_at"),
                    source_message_id=src_mid,
                    commitment_type=str(item.get("commitment_type") or "i_owe"),
                    confidence=float(item.get("confidence", 1.0) or 1.0),
                )
                existing_titles.add(created["title"].lower())
                if inserted:
                    followups_added += 1

            for ev in timeline_events:
                pid = ev.get("project_id")
                summary = str(ev.get("summary") or "").strip()
                if not pid or not summary:
                    continue
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    continue
                src_mid = str(ev.get("source_message_id") or "").strip() or None
                _, inserted = self._insert_timeline_conn(
                    conn,
                    project_id=pid_int,
                    summary=summary,
                    actor_name=str(ev.get("actor_name") or "Chat update"),
                    source_platform=str(ev.get("source_platform") or "whatsapp"),
                    occurred_at=ev.get("occurred_at"),
                    raw_excerpt=str(ev.get("raw_excerpt") or ""),
                    source_message_id=src_mid,
                )
                if inserted:
                    timeline_added += 1

            # Soft-close or annotate high-confidence semantic resolutions
            for res in resolved_followups:
                try:
                    fid = int(res.get("followup_id"))
                    conf = float(res.get("confidence", 0.0))
                except (TypeError, ValueError):
                    continue
                reason = str(res.get("reason") or "Resolved in chat").strip()
                if conf >= 0.85:
                    cur = conn.execute(
                        """
                        UPDATE follow_ups
                        SET status = 'done', completed_at = ?, resolution_note = ?
                        WHERE id = ? AND status = 'open'
                        """,
                        (now_iso, reason, fid),
                    )
                    if cur.rowcount > 0:
                        followups_resolved += 1
                elif conf >= 0.55:
                    conn.execute(
                        """
                        UPDATE follow_ups
                        SET resolution_note = ?
                        WHERE id = ? AND status = 'open'
                        """,
                        (f"Possible resolution: {reason}", fid),
                    )

            for snap in chat_snapshots:
                matched = _match_contact_record(
                    str(snap.get("chat_title") or ""), contacts
                ) or _match_contact_record(str(snap.get("sender_handle") or ""), contacts)
                self._upsert_priority_chat_conn(
                    conn,
                    chat_id=snap["chat_id"],
                    chat_title=snap["chat_title"],
                    platform=snap["platform"],
                    contact_id=matched["id"] if matched else None,
                    unread_count=int(snap.get("unread_count") or 0),
                    last_message_preview=str(snap.get("last_message_preview") or ""),
                    last_message_at=str(snap.get("last_message_at") or now_iso),
                    needs_reply=bool(chat_reply_flags.get(snap["chat_id"], True)),
                )

            self._set_sync_cursors_conn(conn, pending_cursors, now_iso)

            cur = conn.execute(
                """
                INSERT INTO sync_runs (
                    ran_at, mode, messages_scanned, followups_added, timeline_added, ai_engine_used
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_iso, mode, messages_count, followups_added, timeline_added, engine_used),
            )
            run = dict(conn.execute("SELECT * FROM sync_runs WHERE id = ?", (cur.lastrowid,)).fetchone())

        return {
            "run": run,
            "followups_added": followups_added,
            "timeline_added": timeline_added,
            "messages_archived": messages_archived,
            "followups_resolved": followups_resolved,
        }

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
            out: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["is_all_day"] = bool(item.get("is_all_day"))
                out.append(item)
            return out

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
        is_all_day: bool = False,
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO calendar_events (
                    gcal_event_id, title, start_at, end_at, location, notes, project_id,
                    sync_source, is_all_day, calendar_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if is_all_day else 0,
                    calendar_id.strip() or "primary",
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
            item = dict(row)
            item["is_all_day"] = bool(item.get("is_all_day"))
            return item

    def update_local_calendar_event(
        self,
        event_id: int,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        allowed = {"title", "start_at", "end_at", "location", "notes", "project_id", "is_all_day", "calendar_id"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            updates[k] = (1 if v else 0) if k == "is_all_day" else v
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
            item = dict(row)
            item["is_all_day"] = bool(item.get("is_all_day"))
            return item

    def delete_local_calendar_event(self, event_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM calendar_events WHERE id = ?", (event_id,)
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
            item = dict(row)
            item["is_all_day"] = bool(item.get("is_all_day"))
            return item

    # ---- Cursors & Sync Audit ----
    def get_sync_cursor(self, chat_id: str) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT last_message_id FROM sync_cursors WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            return row["last_message_id"] if row else None

    def get_sync_cursor_info(self, chat_id: str) -> Optional[dict[str, str]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT chat_id, last_message_id, cursor_token, last_sort_key, last_synced_at "
                "FROM sync_cursors WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            return dict(row) if row else None

    def set_sync_cursor(
        self,
        chat_id: str,
        last_message_id: str,
        cursor_token: str = "",
        last_sort_key: str = "",
    ) -> None:
        self.set_sync_cursors_batch(
            {
                chat_id: {
                    "last_message_id": last_message_id,
                    "cursor_token": cursor_token,
                    "last_sort_key": last_sort_key,
                }
            }
        )

    def _set_sync_cursors_conn(
        self, conn: sqlite3.Connection, cursors: dict[str, Any], now_iso: str
    ) -> None:
        if not cursors:
            return
        rows: list[tuple[str, str, str, str, str]] = []
        for cid, val in cursors.items():
            if not cid or not val:
                continue
            if isinstance(val, dict):
                mid = str(val.get("last_message_id") or val.get("message_id") or "").strip()
                ctok = str(val.get("cursor_token") or val.get("cursor") or "").strip()
                skey = str(val.get("last_sort_key") or val.get("sort_key") or "").strip()
            else:
                mid = str(val).strip()
                ctok = ""
                skey = ""
            if mid:
                rows.append((cid, mid, ctok, skey, now_iso))
        if not rows:
            return
        conn.executemany(
            """
            INSERT INTO sync_cursors (chat_id, last_message_id, cursor_token, last_sort_key, last_synced_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                last_message_id = excluded.last_message_id,
                cursor_token = CASE WHEN excluded.cursor_token != '' THEN excluded.cursor_token ELSE sync_cursors.cursor_token END,
                last_sort_key = CASE WHEN excluded.last_sort_key != '' THEN excluded.last_sort_key ELSE sync_cursors.last_sort_key END,
                last_synced_at = excluded.last_synced_at
            """,
            rows,
        )

    def set_sync_cursors_batch(self, cursors: dict[str, Any]) -> None:
        """Atomically commit multiple chat cursors after consolidation persistence."""
        if not cursors:
            return
        now_iso = to_iso(utc_now())
        with self.connect() as conn:
            self._set_sync_cursors_conn(conn, cursors, now_iso)

    def search_local_messages(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Search archived messages (FTS5 BM25), timeline events, follow-ups, and chat previews locally."""
        clean = query.strip()
        if not clean:
            return []
        pattern = f"%{clean}%"
        results: list[dict[str, Any]] = []
        with self.connect() as conn:
            # 1. FTS5 BM25 ranked archive search (with LIKE fallback)
            fts_q = _build_fts5_query(clean)
            if self.fts5_enabled and fts_q:
                try:
                    archived = conn.execute(
                        """
                        SELECT m.timestamp, m.platform, m.sender_name, m.chat_title,
                               m.text, m.forwarded_from, m.attachment_local_path
                        FROM messages_fts
                        JOIN messages m ON m.id = messages_fts.rowid
                        WHERE messages_fts MATCH ?
                        ORDER BY bm25(messages_fts), m.timestamp DESC
                        LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                    results.extend(dict(r) for r in archived)
                except sqlite3.OperationalError:
                    pass
            if not results:
                archived_like = conn.execute(
                    """
                    SELECT timestamp, platform, sender_name, chat_title,
                           text, forwarded_from, attachment_local_path
                    FROM messages
                    WHERE text LIKE ? OR chat_title LIKE ? OR sender_name LIKE ? OR forwarded_from LIKE ?
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, pattern, pattern, limit),
                ).fetchall()
                results.extend(dict(r) for r in archived_like)

            # 2. Timeline, follow-ups, and chat previews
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
        for item in results:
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
