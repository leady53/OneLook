from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Optional

from app.config import get_data_dir
from app.db import Database, parse_iso, to_iso

GCAL_SCOPES = ["https://www.googleapis.com/auth/calendar"]


def _normalize_gcal_dt(raw: str, is_end: bool = False) -> str:
    """Normalize Google Calendar dateTime or all-day YYYY-MM-DD strings into UTC ISO."""
    val = (raw or "").strip()
    if len(val) == 10 and val[4] == "-" and val[7] == "-":
        suffix = "T23:59:59+00:00" if is_end else "T00:00:00+00:00"
        return val + suffix
    parsed = parse_iso(val)
    return to_iso(parsed) if parsed else val


class CalendarService:
    """
    Google Calendar v3 connector with seamless SQLite fallback preview mode.
    When data/credentials.json + data/token.json exist, all Add/Edit/Remove actions
    mirror to the user's primary Google Calendar (synced automatically to iPhone).
    """

    def __init__(self, db: Database, data_dir: Optional[Path] = None) -> None:
        self.db = db
        self.data_dir = Path(data_dir) if data_dir else get_data_dir()
        self.creds_path = self.data_dir / "credentials.json"
        self.token_path = self.data_dir / "token.json"

    def status(self) -> dict[str, Any]:
        if self.token_path.exists() and self.creds_path.exists():
            return {
                "connected": True,
                "provider": "google_calendar",
                "label": "Google Calendar (Live OAuth)",
            }
        if self.creds_path.exists():
            return {
                "connected": False,
                "provider": "local_preview",
                "label": "OAuth credentials found — run one-time sign-in",
            }
        return {
            "connected": False,
            "provider": "local_preview",
            "label": "Local Preview Calendar (link Google OAuth when ready)",
        }

    def _get_gcal_service(self) -> Any:
        if not (self.token_path.exists() and self.creds_path.exists()):
            return None
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            creds = Credentials.from_authorized_user_file(str(self.token_path), GCAL_SCOPES)
            if not creds.valid:
                if creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    self.token_path.write_text(creds.to_json(), encoding="utf-8")
                else:
                    return None
            return build("calendar", "v3", credentials=creds, cache_discovery=False)
        except Exception:
            return None

    def list_events(self) -> list[dict[str, Any]]:
        svc = self._get_gcal_service()
        if svc is not None:
            try:
                from app.db import utc_now

                day_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
                time_min = to_iso(day_start)
                res = (
                    svc.events()
                    .list(
                        calendarId="primary",
                        timeMin=time_min,
                        maxResults=35,
                        singleEvents=True,
                        orderBy="startTime",
                    )
                    .execute()
                )
                gcal_items = res.get("items", [])
                self._sync_gcal_into_local(gcal_items, time_min)
            except Exception:
                pass
        return self.db.list_local_calendar_events()

    def _sync_gcal_into_local(self, gcal_items: list[dict[str, Any]], time_min_iso: str) -> None:
        existing_by_gid = {
            e["gcal_event_id"]: e
            for e in self.db.list_local_calendar_events()
            if e.get("gcal_event_id")
        }
        seen_active_gids: set[str] = set()
        for item in gcal_items:
            gid = item.get("id")
            if not gid:
                continue
            if item.get("status") == "cancelled":
                if gid in existing_by_gid:
                    self.db.delete_local_calendar_event(existing_by_gid[gid]["id"])
                continue
            seen_active_gids.add(gid)
            raw_start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date", "")
            raw_end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date", raw_start)
            start = _normalize_gcal_dt(raw_start, is_end=False)
            end = _normalize_gcal_dt(raw_end, is_end=True)
            summary = item.get("summary") or "Untitled event"
            location = item.get("location") or ""
            notes = item.get("description") or ""
            if gid in existing_by_gid:
                self.db.update_local_calendar_event(
                    existing_by_gid[gid]["id"],
                    title=summary,
                    start_at=start,
                    end_at=end,
                    location=location,
                    notes=notes,
                )
            else:
                self.db.create_local_calendar_event(
                    title=summary,
                    start_at=start,
                    end_at=end,
                    location=location,
                    notes=notes,
                    gcal_event_id=gid,
                    sync_source="gcal",
                )

        # Prune local GCal-synced rows deleted remotely on iPhone/Google Calendar
        time_min_dt = parse_iso(time_min_iso)
        for gid, local_ev in existing_by_gid.items():
            if gid in seen_active_gids or local_ev.get("sync_source") != "gcal":
                continue
            ev_dt = parse_iso(local_ev.get("start_at"))
            if time_min_dt is None or (ev_dt is not None and ev_dt >= time_min_dt):
                self.db.delete_local_calendar_event(local_ev["id"])

    def find_conflicts(
        self,
        start_at: str,
        end_at: str,
        exclude_event_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Return existing calendar events overlapping [start_at, end_at)."""
        new_start = parse_iso(start_at)
        new_end = parse_iso(end_at)
        if not new_start or not new_end:
            return []
        conflicts: list[dict[str, Any]] = []
        for ev in self.db.list_local_calendar_events():
            if exclude_event_id is not None and ev["id"] == exclude_event_id:
                continue
            ex_start = parse_iso(ev.get("start_at"))
            ex_end = parse_iso(ev.get("end_at"))
            if not ex_start or not ex_end:
                continue
            if ex_start < new_end and ex_end > new_start:
                conflicts.append(
                    {
                        "id": ev["id"],
                        "title": ev["title"],
                        "start_at": ev["start_at"],
                        "end_at": ev["end_at"],
                    }
                )
        return conflicts

    def create_event(
        self,
        title: str,
        start_at: str,
        end_at: str,
        location: str = "",
        notes: str = "",
        project_id: Optional[int] = None,
    ) -> dict[str, Any]:
        start_iso = to_iso(parse_iso(start_at)) if parse_iso(start_at) else start_at
        end_iso = to_iso(parse_iso(end_at)) if parse_iso(end_at) else end_at
        conflicts = self.find_conflicts(start_iso, end_iso)

        gcal_id: Optional[str] = None
        sync_source = "local"
        svc = self._get_gcal_service()
        if svc is not None:
            try:
                body = {
                    "summary": title,
                    "location": location,
                    "description": notes,
                    "start": {"dateTime": start_iso},
                    "end": {"dateTime": end_iso},
                }
                created = svc.events().insert(calendarId="primary", body=body).execute()
                gcal_id = created.get("id")
                sync_source = "gcal"
            except Exception:
                pass

        saved = self.db.create_local_calendar_event(
            title=title,
            start_at=start_iso,
            end_at=end_iso,
            location=location,
            notes=notes,
            project_id=project_id,
            gcal_event_id=gcal_id,
            sync_source=sync_source,
        )
        saved["conflicts"] = conflicts
        return saved

    def update_event(self, event_id: int, **fields: Any) -> Optional[dict[str, Any]]:
        normalized: dict[str, Any] = {}
        for k in ("title", "location", "notes", "project_id"):
            if k in fields and fields[k] is not None:
                normalized[k] = fields[k]
        for tk in ("start_at", "end_at"):
            if tk in fields and fields[tk] is not None:
                parsed = parse_iso(fields[tk])
                normalized[tk] = to_iso(parsed) if parsed else fields[tk]

        updated = self.db.update_local_calendar_event(event_id, **normalized)
        if not updated:
            return None

        gid = updated.get("gcal_event_id")
        svc = self._get_gcal_service()
        if svc is not None and gid:
            try:
                body = {
                    "summary": updated["title"],
                    "location": updated.get("location", ""),
                    "description": updated.get("notes", ""),
                    "start": {"dateTime": updated["start_at"]},
                    "end": {"dateTime": updated["end_at"]},
                }
                svc.events().patch(calendarId="primary", eventId=gid, body=body).execute()
            except Exception:
                pass
        updated["conflicts"] = self.find_conflicts(
            updated["start_at"], updated["end_at"], exclude_event_id=event_id
        )
        return updated

    def delete_event(self, event_id: int) -> Optional[dict[str, Any]]:
        removed = self.db.delete_local_calendar_event(event_id)
        if not removed:
            return None
        gid = removed.get("gcal_event_id")
        svc = self._get_gcal_service()
        if svc is not None and gid:
            try:
                svc.events().delete(calendarId="primary", eventId=gid).execute()
            except Exception:
                pass
        return removed


def run_oauth_setup() -> int:
    """Interactive browser OAuth flow to create data/token.json from data/credentials.json."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    data_dir = get_data_dir()
    creds_file = data_dir / "credentials.json"
    token_file = data_dir / "token.json"
    if not creds_file.exists():
        print(f"Missing {creds_file}. Download OAuth Desktop credentials from Google Cloud first.")
        return 1
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), GCAL_SCOPES)
    creds = flow.run_local_server(port=0)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    print(f"[OK] Saved Google Calendar OAuth token to {token_file}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OneLook Google Calendar helper")
    parser.add_argument("--auth", action="store_true", help="Run interactive Google Calendar OAuth login")
    ns = parser.parse_args()
    if ns.auth:
        raise SystemExit(run_oauth_setup())
