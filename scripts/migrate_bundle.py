from __future__ import annotations

import argparse
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_data_dir

BUNDLE_FILES = ("onelook.db", "settings.json")


def _snapshot_sqlite_db(src_db: Path, dest_db: Path) -> None:
    """Create a crash-consistent, WAL-safe snapshot using SQLite's Online Backup API."""
    src_conn = sqlite3.connect(str(src_db), timeout=15.0)
    dst_conn = sqlite3.connect(str(dest_db))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def export_bundle(output_path: Path, data_dir: Path | None = None) -> Path:
    """Pack a WAL-safe OneLook SQLite snapshot and non-secret settings into a portable zip archive."""
    src_dir = Path(data_dir) if data_dir else get_data_dir()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            db_src = src_dir / "onelook.db"
            if db_src.exists():
                snap_path = tmp_root / "onelook.db"
                _snapshot_sqlite_db(db_src, snap_path)
                zf.write(snap_path, arcname="onelook.db")
            settings_src = src_dir / "settings.json"
            if settings_src.exists():
                zf.write(settings_src, arcname="settings.json")
    return output_path


def import_bundle(bundle_path: Path, data_dir: Path | None = None) -> list[str]:
    """
    Restore OneLook SQLite DB and non-secret settings from a migration zip archive.
    Cleans up any stale -wal/-shm sidecars before atomic replacement to prevent corruption.
    """
    dest_dir = Path(data_dir) if data_dir else get_data_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []
    with zipfile.ZipFile(bundle_path, "r") as zf:
        for member in zf.namelist():
            if member not in BUNDLE_FILES:
                continue
            target = dest_dir / member
            if member == "onelook.db":
                for sidecar in ("onelook.db-wal", "onelook.db-shm"):
                    sc_path = dest_dir / sidecar
                    if sc_path.exists():
                        sc_path.unlink()
            tmp_target = dest_dir / f".{member}.restore.tmp"
            tmp_target.write_bytes(zf.read(member))
            os.replace(tmp_target, target)
            restored.append(member)
    return restored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export or import OneLook state cleanly between macOS and Windows."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    exp = sub.add_parser("export", help="Create a portable WAL-safe migration zip (excludes OS vault secrets)")
    exp.add_argument(
        "--output",
        default="",
        help="Destination zip path (defaults to migration_bundle_<date>.zip)",
    )

    imp = sub.add_parser("import", help="Restore state from a migration zip")
    imp.add_argument("bundle", help="Path to migration_bundle_*.zip")

    args = parser.parse_args(argv)
    if args.cmd == "export":
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out = Path(args.output) if args.output else Path(f"migration_bundle_{stamp}.zip")
        export_bundle(out)
        print(f"[OK] Exported WAL-safe OneLook migration bundle to {out.resolve()}")
        print(
            "Reminder: Vault secrets (Beeper token, Google Calendar OAuth token, optional Telegram keys) "
            "remain in OS vaults and must be re-added locally via `python -m app.cli secrets --set ...`."
        )
        return 0

    restored = import_bundle(Path(args.bundle))
    print(f"[OK] Restored files into {get_data_dir()}: {', '.join(restored)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
