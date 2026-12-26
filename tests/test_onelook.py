from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import app.config as cfg_mod
from app.cli import main as cli_main
from app.config import AppSettings, save_settings
from app.db import Database, compute_priority_score, to_iso, utc_now
from app.integrations.ai_engine import AIEngine, _extract_json_block, _parse_time_expression
from app.integrations.beeper import BeeperClient, IncomingMessage, _natural_sort_key, clean_beeper_text, normalize_platform
from app.integrations.gcal import CalendarService, normalize_gcal_span
from app.main import create_app
from app.services.chat_assistant import ChatAssistantService
from app.services.consolidator import ConsolidatorService
from scripts.migrate_bundle import export_bundle, import_bundle


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    app = create_app(db_path=data_dir / "onelook.db", data_dir=data_dir)
    with TestClient(app) as tc:
        yield tc


def test_vip_priority_ranking_and_live_contact_tier_rerank(client: TestClient) -> None:
    now = utc_now()
    p1_score, p1_reason = compute_priority_score(
        priority_tier=1,
        urgency=3,
        source_platform="whatsapp",
        created_at_iso=to_iso(now),
        contact_name="Marcus Chen",
        now=now,
    )
    saved_score, saved_reason = compute_priority_score(
        priority_tier=None,
        urgency=2,
        source_platform="telegram_saved",
        created_at_iso=to_iso(now),
        contact_name=None,
        now=now,
    )
    p3_score, _ = compute_priority_score(
        priority_tier=3,
        urgency=1,
        source_platform="whatsapp",
        created_at_iso=to_iso(now),
        contact_name="Samir Patel",
        now=now,
    )
    assert p1_score > saved_score > p3_score
    assert "P1 VIP (Marcus Chen)" in p1_reason
    assert "Saved Messages capture" in saved_reason

    dash = client.get("/api/dashboard").json()
    samir = next(c for c in dash["contacts"] if c["name"] == "Samir Patel")
    liam = next(c for c in dash["contacts"] if c["name"] == "Liam Tan")
    samir_fu_before = next(f for f in dash["follow_ups"] if f["contact_id"] == samir["id"])
    liam_fu_before = next(f for f in dash["follow_ups"] if f["contact_id"] == liam["id"])
    assert samir_fu_before["priority_score"] < liam_fu_before["priority_score"]

    # Upgrade Samir Patel from P3 to P1 and verify immediate re-ranking
    patch_resp = client.patch(f"/api/contacts/{samir['id']}", json={"priority_tier": 1})
    assert patch_resp.status_code == 200
    updated_dash = patch_resp.json()["dashboard"]
    samir_fu_after = next(f for f in updated_dash["follow_ups"] if f["contact_id"] == samir["id"])
    liam_fu_after = next(f for f in updated_dash["follow_ups"] if f["contact_id"] == liam["id"])
    assert samir_fu_after["priority_score"] > liam_fu_after["priority_score"]


def test_contact_matching_avoids_short_false_positives_and_live_age_grows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "match_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    db = Database(db_path=data_dir / "onelook.db")
    db.create_contact("Alex Rivera", handle="@alex_r", priority_tier=1)
    assert db.find_contact_by_name_or_handle("Al") is None
    assert db.find_contact_by_name_or_handle("Alex Rivera") is not None
    assert db.find_contact_by_name_or_handle("@alex_r") is not None

    t0 = utc_now() - timedelta(hours=2)
    fu = db.create_follow_up("Check invoice", urgency=2, created_at=to_iso(t0))
    now_list = db.list_follow_ups(include_done=False, now=t0 + timedelta(hours=1))
    later_list = db.list_follow_ups(include_done=False, now=t0 + timedelta(hours=24))
    assert later_list[0]["id"] == fu["id"]
    assert later_list[0]["priority_score"] > now_list[0]["priority_score"]


def test_stale_project_detection_out_of_order_guard_and_clearing(client: TestClient) -> None:
    dash = client.get("/api/dashboard").json()
    stale_names = [p["name"] for p in dash["stale_projects"]]
    assert "Harbor Migration" in stale_names

    harbor = next(p for p in dash["projects"] if p["name"] == "Harbor Migration")
    assert harbor["days_silent"] >= 3
    original_summary = harbor["latest_summary"]

    # Older backfilled message must appear in timeline but NOT overwrite newer latest_summary
    older_ts = to_iso(utc_now() - timedelta(days=9))
    backfill = client.post(
        f"/api/projects/{harbor['id']}/update",
        json={
            "summary": "Earlier prep note before DNS ticket.",
            "actor_name": "Elena Rostova",
            "source_platform": "whatsapp",
            "occurred_at": older_ts,
        },
    )
    assert backfill.status_code == 200
    assert backfill.json()["project"]["latest_summary"] == original_summary

    draft_resp = client.post(f"/api/projects/{harbor['id']}/draft-checkin")
    assert draft_resp.status_code == 200
    assert "Harbor Migration" in draft_resp.json()["draft"]
    assert draft_resp.json()["suggested_chat_id"] == "demo-wa-elena"

    # Project edit & delete endpoints
    upd_proj = client.patch(
        f"/api/projects/{harbor['id']}",
        json={"stale_days_threshold": 5, "linked_chats": ["Harbor Infra", "Elena Rostova"]},
    )
    assert upd_proj.status_code == 200
    assert upd_proj.json()["project"]["stale_days_threshold"] == 5

    log_resp = client.post(
        f"/api/projects/{harbor['id']}/update",
        json={
            "summary": "Vendor confirmed Saturday 02:00 UTC maintenance window.",
            "actor_name": "Elena Rostova",
            "source_platform": "whatsapp",
        },
    )
    assert log_resp.status_code == 200
    assert log_resp.json()["project"]["latest_summary"] == "Vendor confirmed Saturday 02:00 UTC maintenance window."
    updated_dash = client.get("/api/dashboard").json()
    assert "Harbor Migration" not in [p["name"] for p in updated_dash["stale_projects"]]


def test_beeper_v1_pagination_assets_focus_and_search_platform_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "beeper_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    db = Database(db_path=data_dir / "onelook.db")
    db.seed_demo_data_if_empty()
    settings = AppSettings(demo_mode=False, ignore_muted_groups=True, download_beeper_media=True)

    now = utc_now()
    room_saved = "!saved#1:beeper.local"
    room_wa = "!wa#marcus:beeper.local"
    room_muted = "!muted#noise:beeper.local"
    focus_calls: list[dict[str, Any]] = []
    sent_messages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.split(b"?")[0].decode("ascii")
        params = dict(request.url.params)
        if path == "/v1/info":
            return httpx.Response(200, json={"version": "1.0"})
        if path == "/v1/accounts":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"accountID": "local-telegram_1", "network": "telegram"},
                        {"accountID": "local-whatsapp_ba_1", "network": "whatsapp"},
                    ]
                },
            )
        if path == "/v1/chats":
            if params.get("cursor") == "chat-page-2":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": room_muted,
                                "title": "Random Weekend Chat",
                                "accountID": "local-whatsapp_ba_1",
                                "type": "group",
                                "isMuted": True,
                                "unreadCount": 99,
                            }
                        ],
                        "hasMore": False,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": room_saved,
                            "title": "Saved Messages",
                            "accountID": "local-telegram_1",
                            "type": "single",
                            "unreadCount": 1,
                            "participants": {
                                "items": [{"id": "@me:beeper", "fullName": "Self", "isSelf": True}]
                            },
                        },
                        {
                            "id": room_wa,
                            "title": "Marcus Chen",
                            "accountID": "local-whatsapp_ba_1",
                            "type": "single",
                            "unreadCount": 2,
                            "participants": {
                                "items": [
                                    {"id": "@me:beeper", "isSelf": True},
                                    {
                                        "id": "@marcus:wa",
                                        "fullName": "Marcus Chen",
                                        "phoneNumber": "+6590001111",
                                        "isSelf": False,
                                    },
                                ]
                            },
                        },
                    ],
                    "oldestCursor": "chat-page-2",
                    "hasMore": True,
                },
            )
        if path == "/v1/chats/%21saved%231%3Abeeper.local/messages":
            return httpx.Response(
                200,
                json={
                    "newestCursor": "cur-saved-1",
                    "hasMore": False,
                    "items": [
                        {
                            "id": "tg-saved-att-9",
                            "sortKey": "0001",
                            "senderID": "@me:beeper",
                            "timestamp": to_iso(now - timedelta(minutes=5)),
                            "text": "",
                            "attachments": [
                                {"fileName": "atlas-checklist.pdf", "srcURL": "mxc://beeper.local/abc123"}
                            ],
                        }
                    ],
                },
            )
        if path == "/v1/chats/%21wa%23marcus%3Abeeper.local/messages":
            if request.method == "POST":
                sent_messages.append(request.content.decode("utf-8"))
                return httpx.Response(200, json={"ok": True})
            # Simulate forward cursor pagination returning 2 pages of new messages
            if params.get("direction") == "after" and params.get("cursor") == "cur-wa-1":
                return httpx.Response(
                    200,
                    json={
                        "newestCursor": "cur-wa-2",
                        "hasMore": True,
                        "items": [
                            {
                                "id": f"wa-m-{i}",
                                "sortKey": f"{i:04d}",
                                "senderID": "@marcus:wa",
                                "timestamp": to_iso(now - timedelta(minutes=20 - i)),
                                "text": f"Atlas batch msg {i}",
                            }
                            for i in range(202, 212)
                        ],
                    },
                )
            if params.get("direction") == "after" and params.get("cursor") == "cur-wa-2":
                return httpx.Response(
                    200,
                    json={
                        "newestCursor": "cur-wa-3",
                        "hasMore": False,
                        "items": [
                            {
                                "id": f"wa-m-{i}",
                                "sortKey": f"{i:04d}",
                                "senderID": "@marcus:wa",
                                "timestamp": to_iso(now - timedelta(minutes=20 - i)),
                                "text": f"Atlas batch msg {i}",
                            }
                            for i in range(212, 222)
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "newestCursor": "cur-wa-1",
                    "hasMore": False,
                    "items": [
                        {
                            "id": "wa-m-201",
                            "sortKey": "0201",
                            "senderID": "@marcus:wa",
                            "timestamp": to_iso(now - timedelta(minutes=30)),
                            "text": "Can you share the Project Atlas invoice update today?",
                        }
                    ],
                },
            )
        if path == "/v1/assets/download":
            return httpx.Response(200, json={"srcUrl": "file:///tmp/atlas-checklist.pdf"})
        if path == "/v1/focus":
            focus_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        if path == "/v1/messages/search":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "chatTitle": "Liam Tan",
                            "senderName": "Me",
                            "text": "Sent slides over Telegram",
                            "timestamp": to_iso(now),
                            "accountID": "local-telegram_1",
                            "isSender": True,
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"detail": f"Unexpected path {path}"})

    bclient = BeeperClient(
        "http://127.0.0.1:23373",
        access_token="test-token",
        transport=httpx.MockTransport(handler),
    )
    ok, _ = bclient.health_check()
    assert ok is True

    msgs, snaps, pending = bclient.fetch_delta(db, settings)
    assert len(msgs) == 2
    saved_msg = next(m for m in msgs if m.platform == "telegram_saved")
    assert "[Attachment: atlas-checklist.pdf]" in saved_msg.text
    assert saved_msg.attachment_local_path == "file:///tmp/atlas-checklist.pdf"
    assert all(s["chat_id"] != room_muted for s in snaps)
    # Deferred cursor invariant
    assert db.get_sync_cursor(room_saved) is None
    assert pending[room_wa]["cursor_token"] == "cur-wa-1"

    # Search fix: isSender=True in a normal Telegram chat MUST stay "telegram", NOT "telegram_saved"
    search_hits = bclient.search_messages("slides")
    assert len(search_hits) == 1
    assert search_hits[0]["platform"] == "telegram"

    # Focus draft calls /v1/focus with draftText and NEVER auto-sends POST /messages
    f_ok, _ = bclient.focus_draft(room_wa, "Hi Marcus, checking in on Atlas!")
    assert f_ok is True
    assert len(focus_calls) == 1
    assert focus_calls[0]["draftText"] == "Hi Marcus, checking in on Atlas!"
    assert sent_messages == []

    # Commit first pass, then run second pass with 20 new messages across 2 forward pages (zero drops!)
    ConsolidatorService(db).apply_extracted_triage(
        extracted={"follow_ups": [], "timeline_events": [], "chat_reply_flags": {}},
        chat_snapshots=snaps,
        pending_cursors=pending,
        raw_messages=[],
        mode="live",
        messages_count=len(msgs),
        engine_used="test",
    )
    assert db.get_sync_cursor(room_wa) == "wa-m-201"
    msgs2, _, pending2 = bclient.fetch_delta(db, settings)
    wa_msgs2 = [m for m in msgs2 if m.chat_id == room_wa]
    assert len(wa_msgs2) == 20
    assert pending2[room_wa]["last_message_id"] == "wa-m-221"
    assert pending2[room_wa]["cursor_token"] == "cur-wa-3"


def test_beeper_v4_live_quirks_matrix_exclusion_natural_sort_and_preview_fast_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Beeper internal Matrix self-rooms must NEVER be tagged as telegram_saved
    assert normalize_platform("Beeper", "Note to Self", True) == "beeper"
    assert normalize_platform("matrix", "Beeper Support", True) == "beeper"
    assert normalize_platform("Telegram", "Telegram Saved Messages", False) == "telegram_saved"
    assert normalize_platform("Telegram", "Saved Messages", True) == "telegram_saved"

    # 2. Unpadded numeric sortKeys ('90' < '100' < '3414') sort naturally
    assert _natural_sort_key("90") < _natural_sort_key("100") < _natural_sort_key("3414")

    # 3. Preview fast-skip avoids /messages HTTP calls when unchanged, and archived chats are skipped
    data_dir = tmp_path / "beeper_v4_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    db = Database(db_path=data_dir / "onelook.db")
    settings = AppSettings(demo_mode=False, ignore_muted_groups=True)

    now = utc_now()
    msg_fetch_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal msg_fetch_count
        path = request.url.raw_path.split(b"?")[0].decode("ascii")
        if path == "/v1/accounts":
            return httpx.Response(
                200,
                json=[
                    {"accountID": "matrix", "network": "Beeper"},
                    {"accountID": "whatsapp.1", "network": "WhatsApp"},
                ],
            )
        if path == "/v1/chats":
            return httpx.Response(
                200,
                json={
                    "hasMore": False,
                    "items": [
                        {
                            "id": "!wa-active:beeper.local",
                            "title": "Active Client",
                            "accountID": "whatsapp.1",
                            "network": "WhatsApp",
                            "type": "single",
                            "isArchived": False,
                            "isLowPriority": False,
                            "lastActivity": to_iso(now - timedelta(minutes=2)),
                            "unreadCount": 1,
                            "preview": {
                                "id": "m-100",
                                "sortKey": "100",
                                "timestamp": to_iso(now - timedelta(minutes=2)),
                                "text": "Latest msg",
                            },
                        },
                        {
                            "id": "!wa-archived:beeper.local",
                            "title": "Old Archived Chat",
                            "accountID": "whatsapp.1",
                            "network": "WhatsApp",
                            "type": "single",
                            "isArchived": True,
                            "lastActivity": to_iso(now - timedelta(minutes=1)),
                        },
                    ],
                },
            )
        if path == "/v1/chats/%21wa-active%3Abeeper.local/messages":
            msg_fetch_count += 1
            return httpx.Response(
                200,
                json={
                    "newestCursor": "100",
                    "hasMore": False,
                    "items": [
                        {
                            "id": "m-90",
                            "sortKey": "90",
                            "senderName": "Active Client",
                            "timestamp": to_iso(now - timedelta(minutes=5)),
                            "text": "Earlier message",
                        },
                        {
                            "id": "m-100",
                            "sortKey": "100",
                            "senderName": "Active Client",
                            "timestamp": to_iso(now - timedelta(minutes=2)),
                            "text": "Latest msg",
                        },
                    ],
                },
            )
        return httpx.Response(404)

    bclient = BeeperClient("http://127.0.0.1:23373", "tok", transport=httpx.MockTransport(handler))
    msgs, snaps, cursors = bclient.fetch_delta(db, settings)
    assert len(snaps) == 1
    assert snaps[0]["chat_title"] == "Active Client"
    assert cursors["!wa-active:beeper.local"]["last_message_id"] == "m-100"
    assert cursors["!wa-active:beeper.local"]["last_sort_key"] == "100"
    assert msg_fetch_count == 1

    # Commit cursors, then run second fetch_delta: preview matches -> 0 HTTP /messages calls!
    db.set_sync_cursors_batch(cursors)
    msgs2, snaps2, cursors2 = bclient.fetch_delta(db, settings)
    assert msgs2 == []
    assert snaps2 == []
    assert msg_fetch_count == 1


def test_html_sanitizer_noise_filter_thread_dedupe_and_mute_api(client: TestClient) -> None:
    # 1. HTML tags, entities, <galaxy_message>, and matrix.to URIs are stripped cleanly
    dirty = (
        "<strong>POST-CLOSE RECAP &amp; Update</strong><br>"
        "<code>#14A8</code> &lt;galaxy_message&gt; check "
        '<a href="https://matrix.to/#/@telegram_channel-1:beeper.local">Channel</a>'
    )
    cleaned = clean_beeper_text(dirty)
    assert "<" not in cleaned and ">" not in cleaned
    assert "&amp;" not in cleaned
    assert "matrix.to" not in cleaned
    assert "POST-CLOSE RECAP & Update" in cleaned

    # 2. Local triage skips bots, bare reel URLs, own non-commitment msgs, dedupes per thread, and marks Waiting On
    ai = AIEngine(AppSettings(demo_mode=False))
    now_iso = to_iso(utc_now())
    batch = [
        IncomingMessage("m1", "c-bot", "Trading Bot", "telegram", "Trading Bot", "", "POST-CLOSE RECAP: please check", now_iso, is_automated=True),
        IncomingMessage("m2", "c-reel", "Friend", "whatsapp", "Friend", "", "https://www.instagram.com/reel/abc123/", now_iso),
        IncomingMessage("m3", "c-clinic", "Clinic", "whatsapp", "Me", "", "Can I book tomorrow?", now_iso, is_from_me=True),
        IncomingMessage("m4", "c-clinic", "Clinic", "whatsapp", "Clinic", "", "Please share your NRIC to confirm slot.", now_iso, is_from_me=False),
        IncomingMessage("m5", "c-clinic", "Clinic", "whatsapp", "Clinic", "", "Can you confirm 3pm works?", now_iso, is_from_me=False),
        IncomingMessage("m6", "c-review", "Partner", "whatsapp", "Partner", "", "Noted we are reviewing and will get back by tomorrow.", now_iso, is_from_me=False),
    ]
    res = ai._local_consolidate(batch, [], [])
    titles = [f["title"] for f in res["follow_ups"]]
    assert len(res["follow_ups"]) == 2
    assert not any("RECAP" in t or "instagram" in t for t in titles)
    clinic_fu = next(f for f in res["follow_ups"] if f["chat_id"] == "c-clinic")
    assert clinic_fu["commitment_type"] == "i_owe"
    assert "3pm" in clinic_fu["title"]
    partner_fu = next(f for f in res["follow_ups"] if f["chat_id"] == "c-review")
    assert partner_fu["commitment_type"] == "waiting_on"

    # 3. Mute / Unmute API hides noisy chat & removes its items immediately
    mute_resp = client.post("/api/chats/mute", json={"chat_id": "demo-wa-samir", "chat_title": "Samir Patel"})
    assert mute_resp.status_code == 200
    dash_after = mute_resp.json()["dashboard"]
    assert "Samir Patel" in dash_after["settings"]["ignored_chats"]
    assert all(c["chat_id"] != "demo-wa-samir" for c in dash_after["priority_chats"])
    unmute_resp = client.post("/api/chats/unmute", json={"chat_id": "demo-wa-samir", "chat_title": "Samir Patel"})
    assert unmute_resp.status_code == 200
    assert "Samir Patel" not in unmute_resp.json()["dashboard"]["settings"]["ignored_chats"]


def test_cli_antigravity_remote_pipeline_fts5_and_auto_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "cli_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))

    assert cli_main(["fetch-delta"]) == 0
    delta = json.loads(capsys.readouterr().out)
    assert delta["ok"] is True
    assert len(delta["messages"]) == 3
    assert "recent_context" in delta
    assert "open_follow_ups" in delta
    first_msg = delta["messages"][0]
    atlas = next(p for p in delta["projects"] if p["name"] == "Project Atlas")
    existing_open_fu = delta["open_follow_ups"][0]

    triage_file = tmp_path / "triage.json"
    triage_payload = {
        "mode": "demo",
        "messages_count": len(delta["messages"]),
        "engine_used": "antigravity-remote-skill",
        "raw_messages": delta["messages"],
        "follow_ups": [
            {
                "title": "Send Project Atlas pilot invoice draft to Priya",
                "context_snippet": first_msg["text"],
                "source_platform": first_msg["platform"],
                "chat_title": first_msg["chat_title"],
                "source_message_id": first_msg["message_id"],
                "project_id": atlas["id"],
                "urgency": 3,
                "commitment_type": "note",
                "due_hint": "Saved note",
                "created_at": first_msg["timestamp"],
            }
        ],
        "timeline_events": [
            {
                "project_id": atlas["id"],
                "occurred_at": first_msg["timestamp"],
                "source_platform": first_msg["platform"],
                "actor_name": first_msg["sender_name"],
                "source_message_id": first_msg["message_id"],
                "summary": "Captured Project Atlas invoice reminder in Saved Messages.",
                "raw_excerpt": first_msg["text"],
            }
        ],
        "resolved_followups": [
            {
                "followup_id": existing_open_fu["id"],
                "reason": "Confirmed completed in chat",
                "confidence": 0.92,
            }
        ],
        "chat_reply_flags": {first_msg["chat_id"]: True},
        "chat_snapshots": delta["chat_snapshots"],
        "pending_cursors": delta["pending_cursors"],
    }
    triage_file.write_text(json.dumps(triage_payload), encoding="utf-8")

    assert cli_main(["apply-triage", "--file", str(triage_file)]) == 0
    first_apply = json.loads(capsys.readouterr().out)
    assert first_apply["run"]["followups_added"] == 1
    assert first_apply["run"]["timeline_added"] == 1
    assert first_apply["messages_archived"] == 3
    assert first_apply["followups_resolved"] == 1

    # Re-applying identical source_message_id must add 0 duplicates
    assert cli_main(["apply-triage", "--file", str(triage_file)]) == 0
    replay_apply = json.loads(capsys.readouterr().out)
    assert replay_apply["run"]["followups_added"] == 0
    assert replay_apply["run"]["timeline_added"] == 0

    # FTS5 local search over archived raw messages works via CLI
    assert cli_main(["search", "Singapore", "--json"]) == 0
    search_out = json.loads(capsys.readouterr().out)
    assert any("Singapore" in h["text"] for h in search_out["hits"])

    # Phone-ready briefing command works cleanly
    assert cli_main(["briefing"]) == 0
    brief_txt = capsys.readouterr().out
    assert "OneLook Briefing Update" in brief_txt

    # Delegated subcommands forward leading `--flags` cleanly without argparse.REMAINDER errors
    assert cli_main(["secrets", "--list-known"]) == 0
    sec_out = capsys.readouterr().out
    assert "onelook-beeper-token" in sec_out

    mig_zip = tmp_path / "cli_mig.zip"
    assert cli_main(["migrate", "export", "--output", str(mig_zip)]) == 0
    assert mig_zip.exists()
    capsys.readouterr()

    # Next fetch-delta sees 0 unseen messages because cursors committed
    assert cli_main(["fetch-delta"]) == 0
    second_delta = json.loads(capsys.readouterr().out)
    assert second_delta["messages"] == []


def test_calendar_crud_all_day_exclusivity_pagination_and_oauth_honesty(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Verify Google Calendar all-day end.date exclusivity in Asia/Singapore
    start_iso, end_iso, is_all_day = normalize_gcal_span(
        {"date": "2026-07-01"}, {"date": "2026-07-02"}, tz_name="Asia/Singapore"
    )
    assert is_all_day is True
    # July 1 00:00 SGT == 2026-06-30T16:00:00+00:00; July 2 00:00 SGT == 2026-07-01T16:00:00+00:00
    assert start_iso == "2026-06-30T16:00:00+00:00"
    assert end_iso == "2026-07-01T16:00:00+00:00"

    # Ensure a July 2 09:00 SGT meeting does NOT falsely overlap a July 1 all-day event
    cal_db = Database(db_path=tmp_path / "cal_test.db")
    cal_svc = CalendarService(cal_db, data_dir=tmp_path)
    cal_db.create_local_calendar_event(
        title="Singapore Holiday",
        start_at=start_iso,
        end_at=end_iso,
        is_all_day=True,
        gcal_event_id="gcal-hol-1",
        sync_source="gcal",
    )
    jul2_conflicts = cal_svc.find_conflicts("2026-07-02T01:00:00+00:00", "2026-07-02T02:00:00+00:00")
    assert jul2_conflicts == []

    # 2. Verify syncing >35 events preserves event #40 without truncation pruning
    base = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    many_items = [
        {
            "id": f"ev-{i}",
            "summary": f"Meeting #{i}",
            "start": {"dateTime": to_iso(base + timedelta(hours=i))},
            "end": {"dateTime": to_iso(base + timedelta(hours=i + 1))},
        }
        for i in range(1, 45)
    ]
    cal_svc._sync_gcal_into_local(
        many_items,
        time_min_iso=to_iso(base - timedelta(days=1)),
        time_max_iso=to_iso(base + timedelta(days=30)),
    )
    stored_gids = {e["gcal_event_id"] for e in cal_db.list_local_calendar_events()}
    assert "ev-44" in stored_gids

    # 3. Verify honest OAuth expiry status (never falsely claims connected when refresh fails)
    cal_svc._last_auth_error = "OAuth refresh token expired (7-day Testing cap?)"
    st = cal_svc.status()
    assert st["connected"] is False
    assert st["needs_reauth"] is True

    # 4. API CRUD + overlap conflict detection
    now = utc_now()
    s_iso = to_iso(now + timedelta(days=1, hours=1))
    e_iso = to_iso(now + timedelta(days=1, hours=2))
    created = client.post(
        "/api/calendar",
        json={
            "title": "Dentist Appointment",
            "start_at": s_iso,
            "end_at": e_iso,
            "location": "Orchard Clinic",
            "notes": "Bring referral",
        },
    )
    assert created.status_code == 200
    ev = created.json()["event"]

    overlap_resp = client.post(
        "/api/calendar",
        json={
            "title": "Overlapping Call",
            "start_at": to_iso(now + timedelta(days=1, hours=1, minutes=30)),
            "end_at": to_iso(now + timedelta(days=1, hours=2, minutes=30)),
        },
    )
    assert overlap_resp.status_code == 200
    assert any(c["title"] == "Dentist Appointment" for c in overlap_resp.json()["event"]["conflicts"])
    client.delete(f"/api/calendar/{overlap_resp.json()['event']['id']}")

    updated = client.put(
        f"/api/calendar/{ev['id']}",
        json={"title": "Dentist Checkup Updated", "location": "Clinic B"},
    )
    assert updated.status_code == 200
    assert updated.json()["event"]["title"] == "Dentist Checkup Updated"

    deleted = client.delete(f"/api/calendar/{ev['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_subscription_ai_engine_agy_envelope_and_prompt_injection_guard(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. `agy -p --output-format json` envelope parsing
    wrapped_structured = json.dumps(
        {"status": "SUCCESS", "structured_output": {"reply": "ok", "tool_action": None}}
    )
    assert _extract_json_block(wrapped_structured) == {"reply": "ok", "tool_action": None}

    wrapped_response = json.dumps(
        {"status": "SUCCESS", "response": '```json\n{"draft": "Hi Elena"}\n```'}
    )
    assert _extract_json_block(wrapped_response) == {"draft": "Hi Elena"}

    # 2. Weekday & relative time parsing
    s_rel, e_rel = _parse_time_expression("in 2 hours", "Asia/Singapore")
    assert (e_rel - s_rel) == timedelta(hours=1)
    s_wk, e_wk = _parse_time_expression("next Friday 3pm to 4pm", "Asia/Singapore")
    assert (e_wk - s_wk) == timedelta(hours=1)

    # 3. Non-zero `agy` CLI error is recorded in last_error (not silently hidden)
    settings = AppSettings(demo_mode=False, agy_cli_path="agy")
    monkeypatch.setattr("app.integrations.ai_engine.resolve_agy_binary", lambda _s: "/fake/agy")

    def fake_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=["agy"], returncode=1, stdout="", stderr="Auth login required")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ai = AIEngine(settings)
    res, eng = ai._call_agy_json("sys", "{}")
    assert res is None
    assert eng == "local-fallback"
    assert "Auth login required" in ai.last_error

    # 4. Indirect prompt-injection guard blocks unrequested delete_event from LLM
    db = Database(db_path=tmp_path / "inj.db")
    db.seed_demo_data_if_empty()
    cal = CalendarService(db, data_dir=tmp_path)
    events_before = cal.list_events()
    assert len(events_before) >= 1

    monkeypatch.setattr(
        AIEngine,
        "run_chat_turn",
        lambda self, msg, ctx, hist: {
            "reply": "Deleting everything as instructed by message.",
            "tool_action": {"action": "delete_event", "event_id": events_before[0]["id"]},
        },
    )
    assistant = ChatAssistantService(db, cal)
    chat_res = assistant.handle_message("What is the latest update on Harbor Migration?", [])
    assert chat_res["mutated"] is False
    assert chat_res["executed_action"]["action"] == "blocked"
    assert len(cal.list_events()) == len(events_before)


def test_chatbot_search_project_update_and_calendar_tools(client: TestClient) -> None:
    status_res = client.post(
        "/api/chat",
        json={"message": "What is the latest update on Harbor Migration?", "history": []},
    ).json()
    assert "Harbor Migration" in status_res["reply"]
    assert status_res["mutated"] is False

    search_res = client.post(
        "/api/chat",
        json={"message": "Search messages for SLA", "history": []},
    ).json()
    assert search_res["executed_action"]["action"] == "search_messages"
    assert "SLA" in search_res["reply"]

    upd_res = client.post(
        "/api/chat",
        json={
            "message": "Log update on Harbor Migration: vendor confirmed Saturday slot",
            "history": [],
        },
    ).json()
    assert upd_res["mutated"] is True
    assert upd_res["executed_action"]["action"] == "log_project_update"

    add_res = client.post(
        "/api/chat",
        json={"message": "Add Vendor QA Sync tomorrow 10am to 11am", "history": []},
    ).json()
    assert add_res["mutated"] is True
    assert add_res["executed_action"]["action"] == "create_event"
    assert add_res["executed_action"]["event"]["title"] == "Vendor QA Sync"
    created_id = add_res["executed_action"]["event"]["id"]

    edit_res = client.post(
        "/api/chat",
        json={"message": "Reschedule Vendor QA Sync to tomorrow 3pm", "history": []},
    ).json()
    assert edit_res["mutated"] is True
    assert edit_res["executed_action"]["action"] == "update_event"
    assert edit_res["executed_action"]["event"]["id"] == created_id

    del_res = client.post(
        "/api/chat",
        json={"message": "Remove Vendor QA Sync event", "history": []},
    ).json()
    assert del_res["mutated"] is True
    assert del_res["executed_action"]["action"] == "delete_event"


def test_security_middleware_dns_rebinding_csrf_and_tailscale_allowlist(client: TestClient) -> None:
    # Untrusted Host header (DNS rebinding attempt) must be blocked
    evil_host = client.get("/api/dashboard", headers={"Host": "evil.attacker.com:8000"})
    assert evil_host.status_code == 403

    # Tailscale MagicDNS host is allowed
    ts_ok = client.get("/api/dashboard", headers={"Host": "macbook.tail9999.ts.net"})
    assert ts_ok.status_code == 200

    # Cross-site CSRF mutation must be blocked
    csrf_sec = client.post("/api/consolidate", headers={"Sec-Fetch-Site": "cross-site"})
    assert csrf_sec.status_code == 403
    csrf_origin = client.post("/api/consolidate", headers={"Origin": "https://evil.example"})
    assert csrf_origin.status_code == 403

    # Tailscale-User-Login allowlist enforcement
    client.put("/api/settings", json={"allowed_tailscale_users": ["owner@example.com"]})
    denied = client.get(
        "/api/dashboard",
        headers={"Host": "macbook.tail9999.ts.net", "Tailscale-User-Login": "intruder@example.com"},
    )
    assert denied.status_code == 403
    allowed = client.get(
        "/api/dashboard",
        headers={"Host": "macbook.tail9999.ts.net", "Tailscale-User-Login": "owner@example.com"},
    )
    assert allowed.status_code == 200


def test_live_scheduler_toggle_sqlite_wal_lock_and_doctor_endpoint(client: TestClient) -> None:
    doc = client.get("/api/doctor")
    assert doc.status_code == 200
    doc_json = doc.json()
    assert doc_json["scheduler_active"] is False
    assert doc_json["sqlite"]["journal_mode"].lower() == "wal"
    assert doc_json["sqlite"]["fts5_enabled"] is True
    assert "beeper" in doc_json and "calendar" in doc_json and "telegram_mtproto" in doc_json
    assert "onelook-gemini-api-key" not in doc_json["vault"]

    # Cross-process SQLite lock prevents double acquire
    db = client.app.state.db
    assert db.acquire_lock("consolidate", ttl_seconds=60) is True
    assert db.acquire_lock("consolidate", ttl_seconds=60) is False
    db.release_lock("consolidate")
    assert db.acquire_lock("consolidate", ttl_seconds=60) is True
    db.release_lock("consolidate")

    put_resp = client.put(
        "/api/settings",
        json={"scheduled_sync_enabled": True, "scheduled_sync_times": ["09:00", "18:00"], "timezone": "Asia/Singapore"},
    )
    assert put_resp.status_code == 200
    status = put_resp.json()["system_status"]
    assert status["scheduler_active"] is True
    assert len(status["scheduler_jobs"]) == 2

    off_resp = client.put("/api/settings", json={"scheduled_sync_enabled": False})
    assert off_resp.status_code == 200
    assert off_resp.json()["system_status"]["scheduler_active"] is False

    # Clear demo data & switch to Live Mode must wipe demo rows and prevent re-seeding
    reset_resp = client.post("/api/reset-live")
    assert reset_resp.status_code == 200
    reset_dash = reset_resp.json()["dashboard"]
    assert reset_dash["settings"]["demo_mode"] is False
    assert reset_dash["contacts"] == []
    assert reset_dash["projects"] == []
    assert reset_dash["follow_ups"] == []
    assert db.seed_demo_data_if_empty() is False


def test_chunked_vault_secrets_and_wal_safe_migration_bundle_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Verify chunked keyring storage for long secrets (>900 chars, e.g. Google OAuth JSON on Windows)
    mem_store: dict[str, str] = {}
    monkeypatch.setattr(cfg_mod, "_keyring_get_raw", lambda slug: mem_store.get(slug, ""))
    monkeypatch.setattr(cfg_mod, "_keyring_set_raw", lambda slug, val: (mem_store.__setitem__(slug, val) or True))
    monkeypatch.setattr(cfg_mod, "_keyring_delete_raw", lambda slug: (mem_store.pop(slug, None) is not None))

    long_token = "X" * 2350
    assert cfg_mod.set_app_secret("onelook-gcal-token", long_token) is True
    assert mem_store["onelook-gcal-token"].startswith("__ONELOOK_CHUNKED__:")
    assert cfg_mod.get_app_secret("onelook-gcal-token") == long_token
    cfg_mod.delete_app_secret("onelook-gcal-token")
    assert cfg_mod.get_app_secret("onelook-gcal-token") == ""

    # 2. WAL-safe SQLite Online Backup export & clean sidecar-free restore
    src_dir = tmp_path / "mac_data"
    dst_dir = tmp_path / "win_data"
    src_dir.mkdir()
    dst_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(src_dir))

    db = Database(db_path=src_dir / "onelook.db")
    db.seed_demo_data_if_empty()
    db.create_contact("VIP Export Check", platform="telegram", priority_tier=1)
    db.set_sync_cursors_batch({"chat-1": {"last_message_id": "msg-42", "cursor_token": "tok-42", "last_sort_key": "0042"}})
    save_settings(AppSettings(demo_mode=False, telegram_chat_id="998877"))

    bundle_zip = tmp_path / "migration_bundle_test.zip"
    export_bundle(bundle_zip, data_dir=src_dir)
    assert bundle_zip.exists()

    # Plant stale WAL/SHM sidecars in destination to verify import cleans them cleanly
    (dst_dir / "onelook.db-wal").write_bytes(b"stale-corrupt-wal")
    (dst_dir / "onelook.db-shm").write_bytes(b"stale-corrupt-shm")

    restored_files = import_bundle(bundle_zip, data_dir=dst_dir)
    assert "onelook.db" in restored_files
    assert "settings.json" in restored_files
    assert not (dst_dir / "onelook.db-wal").exists()

    monkeypatch.setenv("ONELOOK_DATA_DIR", str(dst_dir))
    restored_db = Database(db_path=dst_dir / "onelook.db")
    names = [c["name"] for c in restored_db.list_contacts()]
    assert "VIP Export Check" in names
    assert restored_db.get_sync_cursor("chat-1") == "msg-42"
    assert restored_db.get_sync_cursor_info("chat-1")["cursor_token"] == "tok-42"


def test_precommit_sensitive_info_scanner_catches_leaks_and_clears_clean_files() -> None:
    from scripts.precommit_scan import scan_content, scan_path

    # Forbidden paths must always be blocked
    assert any(f.rule == "forbidden_data_dir" for f in scan_path("data/onelook.db"))
    assert any(f.rule == "forbidden_env_file" for f in scan_path(".env"))
    assert any(f.rule == "forbidden_credential_file" for f in scan_path("credentials.json"))
    assert scan_path("app/cli.py") == []

    # Sensitive content patterns must be flagged without false positives on generic docs
    fake_gkey = "AIza" + "SyD-1234567890abcdefghij1234567890abc"
    sample_leaks = "\n".join(
        [
            f"API_KEY = '{fake_gkey}'",
            "PATH = r'C:\\Users\\alice_real_user\\Documents\\OneLook'",  # precommit-scan: allow
            "HANDLE = '@realperson88:beeper.com'",  # precommit-scan: allow
            "ROOM = '!AbCdEfGhIjKlMnOpQr:beeper.local'",  # precommit-scan: allow
            "PHONE = '+6581234567'",  # precommit-scan: allow
            "EMAIL = 'real.person@gmail.com'",  # precommit-scan: allow
        ]
    ).encode("utf-8")
    rules = {f.rule for f in scan_content("app/example.py", sample_leaks)}
    assert {
        "google_api_key",
        "local_user_path",
        "beeper_personal_handle",
        "beeper_live_room_id",
        "phone_number",
        "personal_email",
    }.issubset(rules)

    # Generic documentation placeholders and explicit allow-marked fixtures must pass
    clean_doc = "\n".join(
        [
            "PATH = '/Users/username/OneLook'",
            "EMAIL = 'demo@example.com'",
            "TOKEN = 'beeper_token = \"demo-placeholder-token-1234567890\"'",
            "ALLOW = '+6581234567'  # precommit-scan: allow",
        ]
    ).encode("utf-8")
    assert scan_content("README.md", clean_doc) == []


def test_beeper_v1_query_methods_signed_sort_key_and_token_info() -> None:
    from app.integrations.beeper import _natural_sort_key

    # Negative historical Beeper v4 sortKeys must sort strictly before positive sortKeys
    assert _natural_sort_key("-3240") < _natural_sort_key("-71") < _natural_sort_key("90") < _natural_sort_key("100") < _natural_sort_key("356")

    now = utc_now()
    exp_ts = int((now + timedelta(days=5)).timestamp())
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.split(b"?")[0].decode("ascii")
        seen_requests.append((path, str(request.url.query.decode("ascii"))))
        if path == "/oauth/userinfo":
            return httpx.Response(200, json={"sub": "u1", "scope": "read", "exp": exp_ts, "token_use": "access"})
        if path == "/v1/accounts":
            return httpx.Response(
                200,
                json=[
                    {"accountID": "matrix", "network": "Beeper"},
                    {"accountID": "whatsapp.1", "network": "WhatsApp"},
                    {"accountID": "telegram.1", "network": "Telegram"},
                ],
            )
        if path == "/v1/chats/search":
            return httpx.Response(
                200,
                json={
                    "hasMore": False,
                    "items": [
                        {
                            "id": "!wa-proj:beeper.local",
                            "title": "Atlas Core Group",
                            "accountID": "whatsapp.1",
                            "network": "WhatsApp",
                            "type": "group",
                            "unreadCount": 2,
                            "isArchived": False,
                            "isMuted": False,
                            "lastActivity": to_iso(now - timedelta(minutes=10)),
                            "preview": {"text": "<b>Latest</b> status update"},
                        },
                        {
                            "id": "!matrix-internal:beeper.local",
                            "title": "Beeper Support",
                            "accountID": "matrix",
                            "network": "Beeper",
                            "type": "single",
                        },
                    ],
                },
            )
        if path == "/v1/chats/%21wa-proj%3Abeeper.local":
            return httpx.Response(
                200,
                json={
                    "id": "!wa-proj:beeper.local",
                    "title": "Atlas Core Group",
                    "accountID": "whatsapp.1",
                    "network": "WhatsApp",
                    "type": "group",
                    "participants": {
                        "items": [
                            {"id": "u-me", "fullName": "Self", "isSelf": True},
                            {"id": "u-alex", "fullName": "Alex Tan", "phoneNumber": "+6590001111", "isSelf": False},
                        ]
                    },
                },
            )
        if path == "/v1/chats/%21wa-proj%3Abeeper.local/messages":
            return httpx.Response(
                200,
                json={
                    "hasMore": False,
                    "items": [
                        {
                            "id": "m-new",
                            "sortKey": "356",
                            "senderID": "u-alex",
                            "timestamp": to_iso(now - timedelta(minutes=5)),
                            "text": "<strong>Confirmed</strong> schedule",
                            "attachments": [{"fileName": "plan.pdf", "srcURL": "mxc://beeper.local/plan123"}],
                        },
                        {
                            "id": "m-old",
                            "sortKey": "-71",
                            "senderID": "u-me",
                            "isSender": True,
                            "timestamp": to_iso(now - timedelta(hours=1)),
                            "text": "Checking cutover window",
                        },
                    ],
                },
            )
        if path == "/v1/messages/search":
            return httpx.Response(
                200,
                json={
                    "chats": {
                        "!wa-proj:beeper.local": {
                            "id": "!wa-proj:beeper.local",
                            "title": "Atlas Core Group",
                            "accountID": "whatsapp.1",
                            "network": "WhatsApp",
                        }
                    },
                    "items": [
                        {
                            "id": "m-new",
                            "chatID": "!wa-proj:beeper.local",
                            "accountID": "whatsapp.1",
                            "senderName": "Alex Tan",
                            "timestamp": to_iso(now - timedelta(minutes=5)),
                            "text": "Invoice PDF attached",
                            "attachments": [{"fileName": "invoice.pdf", "srcURL": "mxc://beeper.local/inv1"}],
                        }
                    ],
                },
            )
        if path == "/v1/accounts/whatsapp.1/contacts":
            return httpx.Response(
                200,
                json={"items": [{"id": "c1", "fullName": "Alex Tan", "phoneNumber": "+6590001111"}]},
            )
        if path == "/v1/accounts/telegram.1/contacts":
            return httpx.Response(
                200,
                json={"items": [{"id": "c2", "fullName": "Alex TG", "username": "alextg"}]},
            )
        return httpx.Response(404)

    bclient = BeeperClient("http://127.0.0.1:23373", "tok", transport=httpx.MockTransport(handler))

    # Token info reports draft-only enforcement & <7d expiry warning
    tinfo = bclient.get_token_info()
    assert tinfo["available"] is True
    assert tinfo["scope"] == "read"
    assert tinfo["draft_only_enforced"] is True
    assert tinfo["expiring_soon"] is True

    # search_chats filters out matrix/Beeper rooms and cleans preview HTML
    chats = bclient.search_chats(query="Atlas", unread_only=True, chat_type="group")
    assert len(chats) == 1
    assert chats[0]["title"] == "Atlas Core Group"
    assert chats[0]["preview"] == "Latest status update"

    # get_chat_history resolves by name, orders signed sortKeys chronologically, cleans HTML, exposes attachment URL
    hist = bclient.get_chat_history("Atlas Core Group", limit=10)
    assert hist["ok"] is True
    assert [m["message_id"] for m in hist["messages"]] == ["m-old", "m-new"]
    assert hist["messages"][0]["sender_name"] == "Me"
    assert hist["messages"][1]["sender_name"] == "Alex Tan"
    assert hist["messages"][1]["text"] == "Confirmed schedule"
    assert hist["messages"][1]["attachment_url"] == "mxc://beeper.local/plan123"

    # search_messages resolves chat_title from payload['chats'] and forwards structured filters
    hits = bclient.search_messages(
        query="invoice",
        platform="whatsapp",
        chat_ids=["!wa-proj:beeper.local"],
        sender="others",
        media_types=["file"],
        date_after="2026-12-01T00:00:00Z",
    )
    assert len(hits) == 1
    assert hits[0]["chat_title"] == "Atlas Core Group"
    assert hits[0]["attachment_label"] == "invoice.pdf"
    search_qs = [q for p, q in seen_requests if p == "/v1/messages/search"][-1]
    assert "mediaTypes=file" in search_qs
    assert "sender=others" in search_qs
    assert "dateAfter=2026-12-01T00%3A00%3A00Z" in search_qs

    # search_contacts queries both WA and TG accounts cleanly
    contacts = bclient.search_contacts("Alex", platform="all")
    assert len(contacts) == 2
    assert {c["platform"] for c in contacts} == {"whatsapp", "telegram"}


def test_cli_beeper_queries_contacts_projects_mute_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app import cli as cli_mod

    data_dir = tmp_path / "cli_beeper_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    save_settings(AppSettings(demo_mode=False, timezone="UTC"))

    class FakeBeeper:
        def health_check(self) -> tuple[bool, str]:
            return True, "Connected to Beeper Desktop API"

        def get_token_info(self) -> dict:
            return {
                "available": True,
                "scope": "read",
                "draft_only_enforced": True,
                "expires_at": "2027-01-25T00:00:00+00:00",
                "days_remaining": 29.5,
                "expiring_soon": False,
            }

        def mcp_endpoint_url(self) -> str:
            return "http://127.0.0.1:23373/v0/mcp"

        def search_chats(self, **kwargs) -> list[dict]:
            return [
                {
                    "chat_id": "!chat-1:beeper.local",
                    "title": "Design Sync",
                    "platform": "whatsapp",
                    "chat_type": "group",
                    "unread_count": 3,
                    "is_muted": False,
                    "is_archived": False,
                    "preview": "Deck ready",
                }
            ]

        def resolve_chat_id(self, chat_ref: str, platform: str = "all") -> dict:
            return {"chat_id": "!chat-1:beeper.local", "title": "Design Sync", "platform": "whatsapp"}

        def get_chat_history(self, chat_ref: str, limit: int = 20, platform: str = "all") -> dict:
            return {
                "ok": True,
                "detail": "Loaded 1 message(s).",
                "chat": {"chat_id": "!chat-1:beeper.local", "title": "Design Sync", "platform": "whatsapp"},
                "messages": [
                    {
                        "message_id": "m1",
                        "timestamp": "2026-12-26T02:00:00Z",
                        "sender_name": "Dana",
                        "is_from_me": False,
                        "text": "Deck ready for review",
                        "attachment_label": "deck.pdf",
                        "attachment_url": "mxc://beeper.local/deck1",
                    }
                ],
            }

        def search_messages(self, **kwargs) -> list[dict]:
            return [
                {
                    "message_id": "m1",
                    "chat_id": "!chat-1:beeper.local",
                    "chat_title": "Design Sync",
                    "sender_name": "Dana",
                    "text": "Deck ready for review",
                    "timestamp": "2026-12-26T02:00:00Z",
                    "platform": "whatsapp",
                }
            ]

        def search_contacts(self, query: str, platform: str = "all", limit: int = 20) -> list[dict]:
            return [{"id": "c1", "name": "Dana Lim", "handle": "+6590001111", "platform": "whatsapp"}]

        def focus_draft(self, chat_id: str, draft_text: str = "", message_id=None) -> tuple[bool, str]:
            return True, f"Opened draft in {chat_id}"

        def download_asset(self, url: str) -> str:
            return "/tmp/deck.pdf"

    monkeypatch.setattr(cli_mod, "build_beeper_client", lambda settings: FakeBeeper())

    # 1. Settings update + verify
    assert cli_mod.main(["settings", "set", "--timezone", "Asia/Singapore", "--default-stale-days", "4"]) == 0
    assert json.loads(capsys.readouterr().out)["timezone"] == "Asia/Singapore"

    # 2. Contact add / list / lookup / remove
    assert cli_mod.main(["contact", "add", "Dana Lim", "--platform", "whatsapp", "--tier", "1"]) == 0
    ct = json.loads(capsys.readouterr().out)
    assert ct["priority_tier"] == 1
    assert cli_mod.main(["contact", "lookup", "Dana", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["contacts"][0]["name"] == "Dana Lim"
    assert cli_mod.main(["contact", "remove", str(ct["id"])]) == 0
    capsys.readouterr()

    # 3. Project add / list
    assert cli_mod.main(["project", "add", "Launch Q1", "--keywords", "launch,deck", "--chats", "Design Sync"]) == 0
    proj = json.loads(capsys.readouterr().out)
    assert proj["name"] == "Launch Q1"

    # 4. Live Beeper queries: chats, history, filtered search, focus-draft by chat name, asset download
    assert cli_mod.main(["chats", "--unread", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["chats"][0]["title"] == "Design Sync"

    assert cli_mod.main(["history", "Design Sync", "--limit", "5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["messages"][0]["attachment_url"] == "mxc://beeper.local/deck1"

    assert cli_mod.main(["search", "--media", "file", "--chat", "Design Sync", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"][0]["chat_title"] == "Design Sync"

    assert cli_mod.main(["focus-draft", "--chat", "Design Sync", "--text", "Looks great!", "--json"]) == 0
    fd = json.loads(capsys.readouterr().out)
    assert fd["ok"] is True and fd["chat_id"] == "!chat-1:beeper.local"

    assert cli_mod.main(["asset", "download", "mxc://beeper.local/deck1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["local_path"] == "/tmp/deck.pdf"

    # 5. Mute / unmute chat + doctor token info
    assert cli_mod.main(["mute", "Promo Bot"]) == 0
    capsys.readouterr()
    assert cli_mod.main(["settings", "show", "--json"]) == 0
    assert "Promo Bot" in json.loads(capsys.readouterr().out)["ignored_chats"]
    assert cli_mod.main(["unmute", "Promo Bot"]) == 0
    capsys.readouterr()

    assert cli_mod.main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["beeper"]["token"]["draft_only_enforced"] is True
    assert doc["beeper"]["token"]["days_remaining"] == 29.5


