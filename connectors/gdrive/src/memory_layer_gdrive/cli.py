"""memory-layer-gdrive: read a chosen Google Drive folder into memory_layer.

    memory-layer-gdrive auth --client-secret client_secret.json
    memory-layer-gdrive connect --user-id acme:asha --name "Support drive"
    memory-layer-gdrive sync --connector-id <id> --user-id acme:asha --folder-id <folder id>
    memory-layer-gdrive disconnect --connector-id <id> --reason "ticket 42" --forget --revoke

The memory_layer API and key come from MEMORY_LAYER_API_URL and MEMORY_LAYER_API_KEY. Drive
is read from where you run this; the memory_layer server never holds the Google token.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from memory_layer_client import MemoryLayerError

from memory_layer_gdrive.auth import (
    CONFIG_DIR,
    AuthError,
    ClientSecret,
    Credentials,
    Token,
    authorize,
    revoke,
)
from memory_layer_gdrive.drive import Drive, DriveError
from memory_layer_gdrive.sync import (
    DEFAULT_MAX_BYTES,
    ConnectorNotActive,
    FolderGone,
    State,
    sync,
)

DEFAULT_TOKEN = CONFIG_DIR / "token.json"


def main(argv: list[str] | None = None, memory=None, drive=None) -> int:
    """memory and drive: tests pass fakes; by default they come from the environment and
    the saved token."""
    args = _parser().parse_args(argv)
    try:
        if memory is None and args.run is not _auth:
            from memory_layer_client import MemoryLayer

            memory = MemoryLayer(timeout=120)
        return args.run(args, memory, drive)
    except (
        AuthError,
        DriveError,
        ConnectorNotActive,
        FolderGone,
        MemoryLayerError,
        ValueError,
        OSError,
    ) as exc:
        print(f"memory-layer-gdrive: {exc}", file=sys.stderr)
        return 1


def _state_path(args: argparse.Namespace) -> Path:
    return args.state or CONFIG_DIR / f"state-{args.connector_id}.json"


def _auth(args: argparse.Namespace, memory, drive) -> int:
    token = authorize(ClientSecret.load(args.client_secret), open_browser=not args.no_browser)
    token.save(args.token)
    print(f"Saved the refresh token to {args.token} (readable by you only).")
    return 0


def _connect(args: argparse.Namespace, memory, drive) -> int:
    connector = memory.create_connector("gdrive", args.name, user_id=args.user_id)
    print(f"Created connector {connector.id}. Sync with --connector-id {connector.id}.")
    return 0


def _sync(args: argparse.Namespace, memory, drive) -> int:
    drive = drive or Drive(Credentials(Token.load(args.token)))
    summary = sync(
        drive,
        memory,
        State.load(_state_path(args)),
        connector_id=args.connector_id,
        user_id=args.user_id,
        folder_id=args.folder_id,
        subfolders=not args.no_subfolders,
        extract_facts=not args.no_facts,
        max_bytes=args.max_bytes,
    )
    for error in summary.errors:
        print(f"  {error}", file=sys.stderr)
    print(summary.line())
    return 1 if summary.failed else 0


def _disconnect(args: argparse.Namespace, memory, drive) -> int:
    receipt = memory.disconnect_connector(
        args.connector_id, reason=args.reason, forget=args.forget, dry_run=args.dry_run
    )
    verb = "Would forget" if args.dry_run else "Forgot" if args.forget else "Disconnected"
    print(
        f"{verb}: {receipt.documents_forgotten} documents, "
        f"{len(receipt.memories_forgotten)} memories erased, "
        f"{len(receipt.memories_restored)} restored. Receipt {receipt.receipt_id}, "
        f"audit seq {receipt.audit_seq}, chain head {receipt.chain_head}."
    )
    if args.dry_run:
        return 0
    if args.forget:
        _state_path(args).unlink(missing_ok=True)  # its own record of what it read
    if args.revoke:
        if args.token.exists():
            revoke(Token.load(args.token))
            args.token.unlink()
        print("Revoked the Google token and deleted it.")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-layer-gdrive", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    auth = commands.add_parser("auth", help="sign in to Google (read-only Drive access)")
    auth.add_argument(
        "--client-secret",
        type=Path,
        required=True,
        help="the JSON of your own Desktop app OAuth client",
    )
    auth.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    auth.add_argument("--no-browser", action="store_true", help="print the link only")
    auth.set_defaults(run=_auth)

    connect = commands.add_parser("connect", help="record this connector in memory_layer")
    connect.add_argument("--user-id", required=True)
    connect.add_argument("--name", required=True, help="a label; no personal details")
    connect.set_defaults(run=_connect)

    run = commands.add_parser("sync", help="send what changed in the folder")
    run.add_argument("--connector-id", required=True)
    run.add_argument("--user-id", required=True, help="the connector's user id")
    run.add_argument("--folder-id", required=True, help="the folder's id, from its Drive URL")
    run.add_argument("--no-subfolders", action="store_true", help="the folder itself only")
    run.add_argument("--no-facts", action="store_true", help="store and index only")
    run.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    run.add_argument("--state", type=Path, help="state file (default under ~/.config)")
    run.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    run.set_defaults(run=_sync)

    stop = commands.add_parser("disconnect", help="stop the connector")
    stop.add_argument("--connector-id", required=True)
    stop.add_argument("--reason", required=True, help="kept in the audit log: no personal details")
    stop.add_argument("--forget", action="store_true", help="also erase everything it taught")
    stop.add_argument(
        "--revoke", action="store_true", help="also withdraw access at Google, delete the token"
    )
    stop.add_argument("--dry-run", action="store_true")
    stop.add_argument("--state", type=Path)
    stop.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    stop.set_defaults(run=_disconnect)
    return parser
