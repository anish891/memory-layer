"""memory-layer-gmail: import chosen Gmail threads into memory_layer.

    memory-layer-gmail auth --client-secret client_secret.json
    memory-layer-gmail sync --people people.csv --query "label:customers" --our-domain acme.com
    memory-layer-gmail sync ... --dry-run

The memory_layer API and key come from MEMORY_LAYER_API_URL and MEMORY_LAYER_API_KEY.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from memory_layer_gmail.auth import (
    CONFIG_DIR,
    AuthError,
    ClientSecret,
    Credentials,
    Token,
    authorize,
)
from memory_layer_gmail.gmail import Gmail, GmailError
from memory_layer_gmail.sync import State, account_hash, load_people, sync

DEFAULT_TOKEN = CONFIG_DIR / "token.json"


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except (AuthError, GmailError, ValueError, OSError) as exc:
        print(f"memory-layer-gmail: {exc}", file=sys.stderr)
        return 1


def _auth(args: argparse.Namespace) -> int:
    token = authorize(ClientSecret.load(args.client_secret), open_browser=not args.no_browser)
    token.save(args.token)
    print(f"Saved the refresh token to {args.token} (readable by you only).")
    return 0


def _sync(args: argparse.Namespace) -> int:
    people = load_people(args.people)
    gmail = Gmail(Credentials(Token.load(args.token)))
    state_path = args.state or CONFIG_DIR / f"state-{account_hash(gmail.account())}.json"
    memory = None
    if not args.dry_run:
        from memory_layer_client import MemoryLayer  # only needed when sending

        memory = MemoryLayer(timeout=120)
    summary = sync(
        gmail,
        memory,
        query=args.query,
        people=people,
        our_domains=args.our_domain,
        state=State.load(state_path),
        limit=args.limit,
        include_others=args.include_others,
    )
    print(("Dry run, nothing sent. " if args.dry_run else "") + summary.line())
    return 1 if summary.failed else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-layer-gmail", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(required=True)

    auth = commands.add_parser("auth", help="Sign in to Google (read-only Gmail access)")
    auth.add_argument(
        "--client-secret",
        type=Path,
        required=True,
        help="The JSON of your own Desktop app OAuth client",
    )
    auth.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    auth.add_argument("--no-browser", action="store_true", help="Print the link only")
    auth.set_defaults(run=_auth)

    run = commands.add_parser("sync", help="Import matching threads for listed people")
    run.add_argument(
        "--people",
        type=Path,
        required=True,
        help="CSV with columns email,user_id: only these people are imported",
    )
    run.add_argument(
        "--query", required=True, help='A Gmail search, e.g. "label:customers newer_than:90d"'
    )
    run.add_argument(
        "--our-domain",
        action="append",
        default=[],
        help="Your organisation's mail domain; its messages are your side",
    )
    run.add_argument(
        "--include-others",
        action="store_true",
        help="Also send messages from anyone else in a thread, as external",
    )
    run.add_argument("--limit", type=int, default=200, help="At most this many threads")
    run.add_argument("--dry-run", action="store_true", help="Show what would be imported")
    run.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    run.add_argument("--state", type=Path, help="Where to remember synced thread versions")
    run.set_defaults(run=_sync)
    return parser


if __name__ == "__main__":
    sys.exit(main())
