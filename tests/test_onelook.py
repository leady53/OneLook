from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.cli import main as cli_main
from app.config import AppSettings, save_settings
from app.db import Database, compute_priority_score, to_iso, utc_now
from app.integrations.beeper import BeeperClient
from app.main import create_app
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


def test_beeper_v1_connector_and_deferred_cursor_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "beeper_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    db = Database(db_path=data_dir / "onelook.db")
    db.seed_demo_data_if_empty()
    settings = AppSettings(demo_mode=False, ignore_muted_groups=True)

    now = utc_now()
    room_saved = "!saved#1:beeper.local"
    room_wa = "!wa#marcus:beeper.local"
    room_muted = "!muted#noise:beeper.local"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.split(b"?")[0].decode("ascii")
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
                        {
                            "id": room_muted,
                            "title": "Random Weekend Chat",
                            "accountID": "local-whatsapp_ba_1",
                            "type": "group",
                            "isMuted": True,
                            "unreadCount": 99,
                        },
                    ]
                },
            )
        if path == "/v1/chats/%21saved%231%3Abeeper.local/messages":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "tg-saved-att-9",
                            "sortKey": "0001",
                            "senderID": "@me:beeper",
                            "timestamp": to_iso(now - timedelta(minutes=5)),
                            "text": "",
                            "attachments": [{"fileName": "atlas-checklist.pdf"}],
                        }
                    ]
                },
            )
        if path == "/v1/chats/%21wa%23marcus%3Abeeper.local/messages":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "wa-m-201",
                            "sortKey": "0002",
                            "senderID": "@marcus:wa",
                            "timestamp": to_iso(now - timedelta(minutes=3)),
                            "text": "Can you share the Project Atlas invoice update today?",
                        }
                    ]
                },
            )
        if path == "/v1/messages/search":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "chatTitle": "Marcus Chen",
                            "senderName": "Marcus Chen",
                            "text": "Atlas invoice query",
                            "timestamp": to_iso(now),
                            "accountID": "local-whatsapp_ba_1",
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
    assert any(m.platform == "telegram_saved" and "[Attachment: atlas-checklist.pdf]" in m.text for m in msgs)
    assert any(m.sender_name == "Marcus Chen" and m.sender_handle == "+6590001111" for m in msgs)
    # Muted group was filtered out
    assert all(s["chat_id"] != room_muted for s in snaps)
    # Deferred cursor invariant: cursors MUST NOT advance during fetch_delta
    assert db.get_sync_cursor(room_saved) is None
    assert db.get_sync_cursor(room_wa) is None
    assert pending[room_saved] == "tg-saved-att-9"
    assert pending[room_wa] == "wa-m-201"

    search_hits = bclient.search_messages("invoice")
    assert len(search_hits) == 1
    assert search_hits[0]["platform"] == "whatsapp"

    # Commit via ConsolidatorService and confirm cursors advance atomically
    ConsolidatorService(db).apply_extracted_triage(
        extracted={"follow_ups": [], "timeline_events": [], "chat_reply_flags": {}},
        chat_snapshots=snaps,
        pending_cursors=pending,
        mode="live",
        messages_count=len(msgs),
        engine_used="test",
    )
    assert db.get_sync_cursor(room_saved) == "tg-saved-att-9"
    assert db.get_sync_cursor(room_wa) == "wa-m-201"


def test_cli_antigravity_skill_pipeline_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "cli_data"
    data_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))

    assert cli_main(["fetch-delta"]) == 0
    captured = capsys.readouterr().out
    delta = json.loads(captured)
    assert delta["ok"] is True
    assert len(delta["messages"]) == 3
    first_msg = delta["messages"][0]
    atlas = next(p for p in delta["projects"] if p["name"] == "Project Atlas")

    triage_file = tmp_path / "triage.json"
    triage_payload = {
        "mode": "demo",
        "messages_count": len(delta["messages"]),
        "engine_used": "antigravity-skill",
        "follow_ups": [
            {
                "title": "Send Project Atlas pilot invoice draft to Priya",
                "context_snippet": first_msg["text"],
                "source_platform": first_msg["platform"],
                "chat_title": first_msg["chat_title"],
                "source_message_id": first_msg["message_id"],
                "project_id": atlas["id"],
                "urgency": 3,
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
        "chat_reply_flags": {first_msg["chat_id"]: True},
        "chat_snapshots": delta["chat_snapshots"],
        "pending_cursors": delta["pending_cursors"],
    }
    triage_file.write_text(json.dumps(triage_payload), encoding="utf-8")

    assert cli_main(["apply-triage", "--file", str(triage_file)]) == 0
    first_apply = json.loads(capsys.readouterr().out)
    assert first_apply["run"]["followups_added"] == 1
    assert first_apply["run"]["timeline_added"] == 1

    # Re-applying identical source_message_id must add 0 duplicates
    assert cli_main(["apply-triage", "--file", str(triage_file)]) == 0
    replay_apply = json.loads(capsys.readouterr().out)
    assert replay_apply["run"]["followups_added"] == 0
    assert replay_apply["run"]["timeline_added"] == 0

    # Next fetch-delta sees 0 unseen messages because cursors committed
    assert cli_main(["fetch-delta"]) == 0
    second_delta = json.loads(capsys.readouterr().out)
    assert second_delta["messages"] == []


def test_calendar_crud_and_overlap_conflict_detection(client: TestClient) -> None:
    now = utc_now()
    start_iso = to_iso(now + timedelta(days=1, hours=1))
    end_iso = to_iso(now + timedelta(days=1, hours=2))

    created = client.post(
        "/api/calendar",
        json={
            "title": "Dentist Appointment",
            "start_at": start_iso,
            "end_at": end_iso,
            "location": "Orchard Clinic",
            "notes": "Bring referral",
        },
    )
    assert created.status_code == 200
    ev = created.json()["event"]
    assert ev["title"] == "Dentist Appointment"

    overlap_resp = client.post(
        "/api/calendar",
        json={
            "title": "Overlapping Call",
            "start_at": to_iso(now + timedelta(days=1, hours=1, minutes=30)),
            "end_at": to_iso(now + timedelta(days=1, hours=2, minutes=30)),
        },
    )
    assert overlap_resp.status_code == 200
    conflicts = overlap_resp.json()["event"]["conflicts"]
    assert any(c["title"] == "Dentist Appointment" for c in conflicts)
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
        json={"message": "Add Vendor Sync tomorrow 10am to 11am", "history": []},
    ).json()
    assert add_res["mutated"] is True
    assert add_res["executed_action"]["action"] == "create_event"
    created_id = add_res["executed_action"]["event"]["id"]

    edit_res = client.post(
        "/api/chat",
        json={"message": "Reschedule Vendor Sync to tomorrow 3pm", "history": []},
    ).json()
    assert edit_res["mutated"] is True
    assert edit_res["executed_action"]["action"] == "update_event"
    assert edit_res["executed_action"]["event"]["id"] == created_id

    del_res = client.post(
        "/api/chat",
        json={"message": "Remove Vendor Sync event", "history": []},
    ).json()
    assert del_res["mutated"] is True
    assert del_res["executed_action"]["action"] == "delete_event"


def test_live_scheduler_toggle_and_doctor_endpoint(client: TestClient) -> None:
    doc = client.get("/api/doctor")
    assert doc.status_code == 200
    doc_json = doc.json()
    assert doc_json["scheduler_active"] is False
    assert "beeper" in doc_json and "calendar" in doc_json

    put_resp = client.put(
        "/api/settings",
        json={"scheduled_sync_enabled": True, "scheduled_sync_times": ["09:00", "18:00"]},
    )
    assert put_resp.status_code == 200
    status = put_resp.json()["system_status"]
    assert status["scheduler_active"] is True
    assert len(status["scheduler_jobs"]) == 2

    off_resp = client.put("/api/settings", json={"scheduled_sync_enabled": False})
    assert off_resp.status_code == 200
    assert off_resp.json()["system_status"]["scheduler_active"] is False


def test_migration_bundle_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_dir = tmp_path / "mac_data"
    dst_dir = tmp_path / "win_data"
    src_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(src_dir))

    db = Database(db_path=src_dir / "onelook.db")
    db.seed_demo_data_if_empty()
    db.create_contact("VIP Export Check", platform="telegram", priority_tier=1)
    db.set_sync_cursors_batch({"chat-1": "msg-42"})
    save_settings(AppSettings(demo_mode=False, telegram_chat_id="998877"))

    bundle_zip = tmp_path / "migration_bundle_test.zip"
    export_bundle(bundle_zip, data_dir=src_dir)
    assert bundle_zip.exists()

    restored_files = import_bundle(bundle_zip, data_dir=dst_dir)
    assert "onelook.db" in restored_files
    assert "settings.json" in restored_files

    monkeypatch.setenv("ONELOOK_DATA_DIR", str(dst_dir))
    restored_db = Database(db_path=dst_dir / "onelook.db")
    names = [c["name"] for c in restored_db.list_contacts()]
    assert "VIP Export Check" in names
    assert restored_db.get_sync_cursor("chat-1") == "msg-42"
