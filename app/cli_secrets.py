from __future__ import annotations

import argparse
import getpass

from app.config import SECRET_ENV_MAP, check_app_secret, delete_app_secret, set_app_secret


def main(argv: list[str] | None = None) -> int:
    """Zero-leak CLI for storing, verifying, and removing OneLook credentials in the OS vault."""
    parser = argparse.ArgumentParser(
        description="Manage OneLook secrets securely in macOS Keychain or Windows Credential Manager."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--set",
        metavar="SERVICE",
        help="Store a secret interactively with hidden input (e.g. onelook-beeper-token).",
    )
    group.add_argument(
        "--delete",
        metavar="SERVICE",
        help="Delete a stored secret from the OS vault.",
    )
    group.add_argument(
        "--check",
        nargs="+",
        metavar="SERVICE",
        help="Check whether secrets exist without printing values.",
    )
    group.add_argument(
        "--list-known",
        action="store_true",
        help="Check status of all standard OneLook secret slots.",
    )
    args = parser.parse_args(argv)

    if args.list_known:
        for slug in SECRET_ENV_MAP:
            ok, length = check_app_secret(slug)
            status = f"OK (len={length})" if ok else "MISSING"
            print(f"[Vault] {slug}: {status}")
        return 0

    if args.check:
        missing = 0
        for slug in args.check:
            ok, length = check_app_secret(slug)
            status = f"OK (len={length})" if ok else "MISSING"
            print(f"[Vault] {slug}: {status}")
            if not ok:
                missing += 1
        return 0 if missing == 0 else 1

    if args.delete:
        service = args.delete.strip()
        delete_app_secret(service)
        print(f"[OK] Removed '{service}' from OS vault (if present).")
        return 0

    service = args.set.strip()
    try:
        secret = getpass.getpass(
            f"Enter secret for '{service}' (input hidden): "
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 1

    if not secret:
        print("[ERROR] Empty secret ignored.")
        return 1

    if set_app_secret(service, secret):
        ok, length = check_app_secret(service)
        if ok:
            print(f"[OK] Stored '{service}' securely in OS vault (len={length}).")
            return 0
    print(f"[ERROR] Failed to store '{service}'.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
