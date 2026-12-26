from __future__ import annotations

import argparse
import json
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import (
    get_app_secret,
    get_data_dir,
    load_settings,
    set_app_secret,
)
from app.db import Database, parse_iso, to_iso, utc_now

GCAL_SCOPES = ["https://www.googleapis.com/auth/calendar"]


def _get_tz(tz_name: str) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc


def normalize_gcal_span(
    start_obj: dict[str, Any],
    end_obj: dict[str, Any],
    tz_name: str = "Asia/Singapore",
) -> tuple[str, str, bool]:
    """
    Normalize Google Calendar start/end dicts into UTC ISO half-open [start, end) + is_all_day.
    Handles RFC 5545 / Google Calendar v3 all-day `end.date` exclusivity accurately in the user's
    local timezone (a 1-day July 1 event with end.date='2026-07-02' spans [Jul 1 00:00, Jul 2 00:00)
    instead of stretching across 2 full days).
    """
    tz = _get_tz(tz_name)
    raw_start_dt = str(start_obj.get("dateTime") or "").strip()
    raw_start_date = str(start_obj.get("date") or "").strip()

    if raw_start_date and not raw_start_dt:
        s_date = date.fromisoformat(raw_start_date)
        raw_end_date = str(end_obj.get("date") or "").strip()
        if raw_end_date:
            e_date = date.fromisoformat(raw_end_date)
            # Google Calendar all-day end.date is exclusive; guard against equal dates
            if e_date <= s_date:
                e_date = s_date + timedelta(days=1)
        else:
            e_date = s_date + timedelta(days=1)
        start_local = datetime.combine(s_date, dt_time.min, tzinfo=tz)
        end_local = datetime.combine(e_date, dt_time.min, tzinfo=tz)
        return to_iso(start_local), to_iso(end_local), True

    raw_end_dt = str(end_obj.get("dateTime") or raw_start_dt).strip()
    parsed_s = parse_iso(raw_start_dt)
    parsed_e = parse_iso(raw_end_dt)
    s_iso = to_iso(parsed_s) if parsed_s else raw_start_dt
    e_iso = to_iso(parsed_e) if parsed_e else raw_end_dt
    return s_iso, e_iso, False


class CalendarService:
    """
    Google Calendar v3 connector with:
      - OS Vault OAuth token storage (`onelook-gcal-token`, chunk-safe on Windows) + legacy `data/token.json` fallback
      - Honest OAuth expiry diagnostics (flags Google Cloud 7-day Testing token expiry clearly)
      - Full `nextPageToken` pagination inside a bounded [today-7d, today+60d] window
      - TTL-cached background sync (decoupled from hot `/api/dashboard` reads)
      - Accurate all-day exclusive-end normalization + multi-calendar `freeBusy.query` conflict checks
    """

    def __init__(self, db: Database, data_dir: Optional[Path] = None) -> None:
        self.db = db
        self.data_dir = Path(data_dir) if data_dir else get_data_dir()
        self.creds_path = self.data_dir / "credentials.json"
        self.token_path = self.data_dir / "token.json"
        self._last_sync_mono: float = 0.0
        self._last_auth_error: str = ""
        self._last_sync_error: str = ""

    def _load_token_json(self) -> str:
        vault_val = get_app_secret("onelook-gcal-token")
        if vault_val:
            return vault_val
        if self.token_path.exists():
            try:
                return self.token_path.read_text(encoding="utf-8").strip()
            except Exception:
                return ""
        return ""

    def _save_token_json(self, token_json: str) -> None:
        if not set_app_secret("onelook-gcal-token", token_json):
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(token_json, encoding="utf-8")

    def status(self) -> dict[str, Any]:
        has_token = bool(self._load_token_json())
        has_creds = self.creds_path.exists()
        if self._last_auth_error:
            return {
                "connected": False,
                "needs_reauth": True,
                "provider": "google_calendar",
                "label": f"Google Calendar auth expired — {self._last_auth_error}",
                "error": self._last_auth_error,
            }
        if has_token:
            label = "Google Calendar (Live OAuth)"
            if self._last_sync_error:
                label = f"Google Calendar (sync warning: {self._last_sync_error})"
            return {
                "connected": True,
                "needs_reauth": False,
                "provider": "google_calendar",
                "label": label,
                "error": self._last_sync_error,
            }
        if has_creds:
            return {
                "connected": False,
                "needs_reauth": True,
                "provider": "local_preview",
                "label": "OAuth credentials found — run `python -m app.integrations.gcal --auth`",
                "error": "",
            }
        return {
            "connected": False,
            "needs_reauth": False,
            "provider": "local_preview",
            "label": "Local Preview Calendar (link Google OAuth when ready)",
            "error": "",
        }

    def _get_gcal_service(self) -> Any:
        token_raw = self._load_token_json()
        if not token_raw:
            return None
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            info = json.loads(token_raw)
            creds = Credentials.from_authorized_user_info(info, GCAL_SCOPES)
            if not creds.valid:
                if creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    self._save_token_json(creds.to_json())
                else:
                    self._last_auth_error = (
                        "Token expired without refresh_token; set Google Cloud OAuth Consent Screen to "
                        "'In Production' and re-run `--auth`."
                    )
                    return None
            self._last_auth_error = ""
            return build("calendar", "v3", credentials=creds, cache_discovery=False)
        except Exception as exc:
            err_msg = str(exc)
            if "invalid_grant" in err_msg.lower() or "expired" in err_msg.lower():
                self._last_auth_error = (
                    "OAuth refresh token expired (7-day Testing cap? Set Consent Screen to 'In Production' and re-run `--auth`)."
                )
            else:
                self._last_auth_error = f"OAuth error ({exc.__class__.__name__})"
            return None

    def sync_from_remote(self, force: bool = False) -> bool:
        """
        Pull events from all configured Google Calendars with full `nextPageToken` pagination
        inside a bounded [today-7d, today+60d] window. Respects TTL cache unless `force=True`.
        """
        settings = load_settings()
        ttl = max(30, int(settings.calendar_sync_ttl_seconds or 300))
        now_mono = time.monotonic()
        if not force and self._last_sync_mono > 0 and (now_mono - self._last_sync_mono) < ttl:
            return True

        svc = self._get_gcal_service()
        if svc is None:
            return False

        try:
            tz = _get_tz(settings.timezone)
            local_today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
            time_min = to_iso(local_today - timedelta(days=7))
            time_max = to_iso(local_today + timedelta(days=60))
            cal_ids = settings.calendar_ids or ["primary"]

            for cal_id in cal_ids:
                gcal_items: list[dict[str, Any]] = []
                page_token: Optional[str] = None
                for _ in range(20):
                    req_kwargs: dict[str, Any] = {
                        "calendarId": cal_id,
                        "timeMin": time_min,
                        "timeMax": time_max,
                        "maxResults": 100,
                        "singleEvents": True,
                        "orderBy": "startTime",
                    }
                    if page_token:
                        req_kwargs["pageToken"] = page_token
                    res = svc.events().list(**req_kwargs).execute()
                    gcal_items.extend(res.get("items", []))
                    page_token = res.get("nextPageToken")
                    if not page_token:
                        break
                self._sync_gcal_into_local(
                    gcal_items,
                    time_min_iso=time_min,
                    time_max_iso=time_max,
                    calendar_id=cal_id,
                    tz_name=settings.timezone,
                )

            self._last_sync_mono = now_mono
            self._last_sync_error = ""
            return True
        except Exception as exc:
            self._last_sync_error = exc.__class__.__name__
            return False

    def list_events(self, force_sync: bool = False) -> list[dict[str, Any]]:
        """Return local calendar events, refreshing from Google Calendar only when TTL expires or forced."""
        if force_sync:
            self.sync_from_remote(force=True)
        elif self._load_token_json():
            self.sync_from_remote(force=False)
        return self.db.list_local_calendar_events()

    def _sync_gcal_into_local(
        self,
        gcal_items: list[dict[str, Any]],
        time_min_iso: str,
        time_max_iso: Optional[str] = None,
        calendar_id: str = "primary",
        tz_name: str = "Asia/Singapore",
    ) -> None:
        existing_by_gid = {
            e["gcal_event_id"]: e
            for e in self.db.list_local_calendar_events()
            if e.get("gcal_event_id") and (e.get("calendar_id") or "primary") == calendar_id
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
            start, end, is_all_day = normalize_gcal_span(
                item.get("start") or {},
                item.get("end") or {},
                tz_name=tz_name,
            )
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
                    is_all_day=is_all_day,
                    calendar_id=calendar_id,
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
                    is_all_day=is_all_day,
                    calendar_id=calendar_id,
                )

        # Prune local GCal rows deleted remotely ONLY inside the fully-paginated [time_min, time_max) window
        time_min_dt = parse_iso(time_min_iso)
        time_max_dt = parse_iso(time_max_iso) if time_max_iso else None
        for gid, local_ev in existing_by_gid.items():
            if gid in seen_active_gids or local_ev.get("sync_source") != "gcal":
                continue
            ev_dt = parse_iso(local_ev.get("start_at"))
            if ev_dt is None:
                continue
            in_min = time_min_dt is None or ev_dt >= time_min_dt
            in_max = time_max_dt is None or ev_dt < time_max_dt
            if in_min and in_max:
                self.db.delete_local_calendar_event(local_ev["id"])

    def find_conflicts(
        self,
        start_at: str,
        end_at: str,
        exclude_event_id: Optional[int] = None,
        query_remote_freebusy: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Return existing calendar events overlapping [start_at, end_at).
        Optionally augments with Google Calendar `freeBusy.query` across all configured calendars.
        """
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
                        "is_all_day": bool(ev.get("is_all_day")),
                    }
                )

        if query_remote_freebusy and not conflicts:
            svc = self._get_gcal_service()
            if svc is not None:
                try:
                    settings = load_settings()
                    cal_ids = settings.calendar_ids or ["primary"]
                    fb = (
                        svc.freebusy()
                        .query(
                            body={
                                "timeMin": to_iso(new_start),
                                "timeMax": to_iso(new_end),
                                "items": [{"id": cid} for cid in cal_ids],
                            }
                        )
                        .execute()
                    )
                    for cid, info in (fb.get("calendars") or {}).items():
                        for block in info.get("busy") or []:
                            conflicts.append(
                                {
                                    "id": None,
                                    "title": f"Busy ({cid})",
                                    "start_at": block.get("start", ""),
                                    "end_at": block.get("end", ""),
                                    "is_all_day": False,
                                }
                            )
                except Exception:
                    pass
        return conflicts

    def create_event(
        self,
        title: str,
        start_at: str,
        end_at: str,
        location: str = "",
        notes: str = "",
        project_id: Optional[int] = None,
        is_all_day: bool = False,
    ) -> dict[str, Any]:
        start_iso = to_iso(parse_iso(start_at)) if parse_iso(start_at) else start_at
        end_iso = to_iso(parse_iso(end_at)) if parse_iso(end_at) else end_at
        conflicts = self.find_conflicts(start_iso, end_iso, query_remote_freebusy=True)

        gcal_id: Optional[str] = None
        sync_source = "local"
        svc = self._get_gcal_service()
        if svc is not None:
            try:
                body: dict[str, Any] = {
                    "summary": title,
                    "location": location,
                    "description": notes,
                    "start": {"dateTime": start_iso},
                    "end": {"dateTime": end_iso},
                }
                created = svc.events().insert(calendarId="primary", body=body).execute()
                gcal_id = created.get("id")
                sync_source = "gcal"
            except Exception as exc:
                self._last_sync_error = exc.__class__.__name__

        saved = self.db.create_local_calendar_event(
            title=title,
            start_at=start_iso,
            end_at=end_iso,
            location=location,
            notes=notes,
            project_id=project_id,
            gcal_event_id=gcal_id,
            sync_source=sync_source,
            is_all_day=is_all_day,
        )
        saved["conflicts"] = conflicts
        return saved

    def update_event(self, event_id: int, **fields: Any) -> Optional[dict[str, Any]]:
        normalized: dict[str, Any] = {}
        for k in ("title", "location", "notes", "project_id", "is_all_day"):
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
        cal_id = updated.get("calendar_id") or "primary"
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
                svc.events().patch(calendarId=cal_id, eventId=gid, body=body).execute()
            except Exception as exc:
                self._last_sync_error = exc.__class__.__name__
        updated["conflicts"] = self.find_conflicts(
            updated["start_at"], updated["end_at"], exclude_event_id=event_id
        )
        return updated

    def delete_event(self, event_id: int) -> Optional[dict[str, Any]]:
        removed = self.db.delete_local_calendar_event(event_id)
        if not removed:
            return None
        gid = removed.get("gcal_event_id")
        cal_id = removed.get("calendar_id") or "primary"
        svc = self._get_gcal_service()
        if svc is not None and gid:
            try:
                svc.events().delete(calendarId=cal_id, eventId=gid).execute()
            except Exception as exc:
                self._last_sync_error = exc.__class__.__name__
        return removed


def run_oauth_setup() -> int:
    """
    Interactive browser OAuth flow storing the refreshed Google Calendar token securely
    in the OS credential vault (`onelook-gcal-token`, chunk-safe on Windows).
    """
    from google_auth_oauthlib.flow import InstalledAppFlow

    data_dir = get_data_dir()
    creds_file = data_dir / "credentials.json"
    if not creds_file.exists():
        print(f"Missing {creds_file}. Download OAuth Desktop credentials from Google Cloud first.")
        print("Tip: Set Google Cloud OAuth Consent Screen Publishing Status to 'In Production' to avoid 7-day token expiry.")
        return 1
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), GCAL_SCOPES)
    creds = flow.run_local_server(port=0)
    token_json = creds.to_json()
    if set_app_secret("onelook-gcal-token", token_json):
        print("[OK] Saved Google Calendar OAuth token securely in OS credential vault (onelook-gcal-token).")
    else:
        token_file = data_dir / "token.json"
        token_file.write_text(token_json, encoding="utf-8")
        print(f"[OK] Saved Google Calendar OAuth token to {token_file} (vault unavailable fallback).")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OneLook Google Calendar helper")
    parser.add_argument("--auth", action="store_true", help="Run interactive Google Calendar OAuth login")
    ns = parser.parse_args()
    if ns.auth:
        raise SystemExit(run_oauth_setup())
