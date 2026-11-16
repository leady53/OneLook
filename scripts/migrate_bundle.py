from __future__ import annotations

import argparse
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_data_dir

BUNDLE_FILES = ("onelook.db", "settings.json")


def export_bundle(output_path: Path, data_dir: Path | None = None) -> Path:
    """Pack OneLook SQLite DB and non-secret settings into a portable zip archive."""
    src_dir = Path(data_dir) if data_dir else get_data_dir()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in BUNDLE_FILES:
            target = src_dir / fname
            if target.exists():
                zf.write(target, arcname=fname)
    return output_path


def import_bundle(bundle_path: Path, data_dir: Path | None = None) -> list[str]:
    """Restore OneLook SQLite DB and non-secret settings from a migration zip archive."""
    dest_dir = Path(data_dir) if data_dir else get_data_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []
    with zipfile.ZipFile(bundle_path, "r") as zf:
        for member in zf.namelist():
            if member not in BUNDLE_FILES:
                continue
            target = dest_dir / member
            target.write_bytes(zf.read(member))
            restored.append(member)
    return restored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export or import OneLook state between Phase 1 (MacBook) and Phase 2 (Windows)."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    exp = sub.add_parser("export", help="Create a portable migration zip (excludes OS vault secrets)")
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
        print(f"[OK] Exported OneLook migration bundle to {out.resolve()}")
        print("Reminder: Secrets (Beeper token, Telegram token) remain in OS vaults and must be re-added via `python -m app.cli_secrets --set ...` on the target Windows machine.")
        return 0

    restored = import_bundle(Path(args.bundle))
    print(f"[OK] Restored files into {get_data_dir()}: {', '.join(restored)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
