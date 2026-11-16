from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database, compute_priority_score, to_iso, utc_now
from app.main import create_app
from scripts.migrate_bundle import export_bundle, import_bundle


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(data_dir))
    app = create_app(db_path=data_dir / "onelook.db", data_dir=data_dir)
    with TestClient(app) as tc:
        yield tc


def test_vip_priority_ranking_and_saved_messages_boost() -> None:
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


def test_stale_project_detection_and_clearing(client: TestClient) -> None:
    dash = client.get("/api/dashboard").json()
    stale_names = [p["name"] for p in dash["stale_projects"]]
    assert "Harbor Migration" in stale_names

    harbor = next(p for p in dash["projects"] if p["name"] == "Harbor Migration")
    assert harbor["days_silent"] >= 3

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
    updated_dash = client.get("/api/dashboard").json()
    updated_stale_names = [p["name"] for p in updated_dash["stale_projects"]]
    assert "Harbor Migration" not in updated_stale_names


def test_consolidation_delta_cursors_prevent_duplicates(client: TestClient) -> None:
    first = client.post("/api/consolidate").json()
    assert first["result"]["ok"] is True
    assert first["result"]["run"]["messages_scanned"] == 3
    assert first["result"]["run"]["followups_added"] >= 2
    assert first["result"]["run"]["timeline_added"] >= 2

    second = client.post("/api/consolidate").json()
    assert second["result"]["ok"] is True
    assert second["result"]["run"]["messages_scanned"] == 0
    assert second["result"]["run"]["ai_engine_used"] == "skipped-no-delta"


def test_calendar_crud_api(client: TestClient) -> None:
    now = utc_now()
    start_iso = to_iso(now + timedelta(days=1))
    end_iso = to_iso(now + timedelta(days=1, hours=1))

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

    updated = client.put(
        f"/api/calendar/{ev['id']}",
        json={"title": "Dentist Checkup Updated", "location": "Clinic B"},
    )
    assert updated.status_code == 200
    assert updated.json()["event"]["title"] == "Dentist Checkup Updated"

    deleted = client.delete(f"/api/calendar/{ev['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    all_events = client.get("/api/calendar").json()["calendar_events"]
    assert all(item["id"] != ev["id"] for item in all_events)


def test_chatbot_project_status_and_calendar_mutations(client: TestClient) -> None:
    status_res = client.post(
        "/api/chat",
        json={"message": "What is the latest update on Harbor Migration?", "history": []},
    ).json()
    assert "Harbor Migration" in status_res["reply"]
    assert status_res["mutated"] is False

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


def test_migration_bundle_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_dir = tmp_path / "mac_data"
    dst_dir = tmp_path / "win_data"
    src_dir.mkdir()
    monkeypatch.setenv("ONELOOK_DATA_DIR", str(src_dir))

    db = Database(db_path=src_dir / "onelook.db")
    db.seed_demo_data_if_empty()
    db.create_contact("VIP Export Check", platform="telegram", priority_tier=1)
    from app.config import AppSettings, save_settings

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
