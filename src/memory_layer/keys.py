"""Manage API keys. Keys are only managed here, never over HTTP.

    uv run python -m memory_layer.keys create --name me --admin
    uv run python -m memory_layer.keys create --name supportbot --user-prefix supportbot:
    uv run python -m memory_layer.keys create --name dashboard --user-prefix acme: \
        --access read --expires-in 90
    uv run python -m memory_layer.keys create --name dsr-bot --user-prefix acme: --access erase
    uv run python -m memory_layer.keys create --name billing --user-prefix acme: \
        --deny-sensitivity health
    uv run python -m memory_layer.keys create --name mailbot --user-prefix acme: \
        --trust-ceiling external
    uv run python -m memory_layer.keys list
    uv run python -m memory_layer.keys revoke <key id>

In Docker: docker compose exec api python -m memory_layer.keys ...
A new key is printed once; only its hash is stored, so it can't be shown again.

--access: read (search and list only), write (also add and review memories, documents,
imports, connectors; the default for agent keys), or erase (also forget, revert,
delete; admin keys always have it). --expires-in: days until the key stops working.
--trust-ceiling: the highest trust the key's writes may claim. Without it, role "user"
is taken as the person's own words; give a key that relays text it doesn't vouch for
(email, tool output) "agent" or "external".
"""

import argparse
import getpass
from datetime import UTC, datetime, timedelta

from memory_layer.auth import check_user_prefix, create_key, revoke_key
from memory_layer.config import get_settings
from memory_layer.memory.sensitive import CATEGORIES
from memory_layer.storage import Session, script_session


def main() -> None:
    args = _parse_args()
    # Recorded as the actor for key changes: whoever ran the command, on this machine.
    actor = f"keys-cli:{getpass.getuser()}"
    with script_session(get_settings()) as session:
        if args.command == "create":
            role = "admin" if args.admin else "agent"
            if role == "admin" and args.access not in (None, "erase"):
                raise SystemExit("not created: admin keys can do everything; leave out --access")
            expires = (
                datetime.now(UTC) + timedelta(days=args.expires_in) if args.expires_in else None
            )
            try:
                new = create_key(
                    session,
                    name=args.name,
                    role=role,
                    user_prefix=args.user_prefix,
                    actor=actor,
                    deny_sensitivity=args.deny_sensitivity,
                    access=args.access,
                    expires_at=expires,
                    trust_ceiling=args.trust_ceiling,
                )
            except ValueError as exc:
                raise SystemExit(f"not created: {exc}") from exc
            scope = "every user" if role == "admin" else f"user ids starting {args.user_prefix!r}"
            denied = (
                f", never reading {', '.join(sorted(set(args.deny_sensitivity)))}"
                if args.deny_sensitivity
                else ""
            )
            level = args.access or ("erase" if role == "admin" else "write")
            until = f", until {expires:%Y-%m-%d}" if expires else ""
            capped = f", trust at most {args.trust_ceiling}" if args.trust_ceiling else ""
            print(
                f"created {role} key {new.name!r} (id {new.id}) for {scope}, "
                f"access {level}{denied}{until}{capped}"
            )
            print(f"\n    {new.key}\n")
            print("Store it now: it won't be shown again.")
        elif args.command == "list":
            _list(session)
        elif args.command == "revoke":
            done = revoke_key(session, args.key_id, actor=actor)
            print(f"revoked {args.key_id}" if done else f"no active key with id {args.key_id}")


def _list(session: Session) -> None:
    keys = session.keys.list_keys()
    if not keys:
        print("no keys")
    for k in keys:
        key_id, name, role, prefix = k.id, k.name, k.role, k.user_prefix
        created, used, revoked, denied = (
            k.created_at,
            k.last_used_at,
            k.revoked_at,
            k.deny_sensitivity,
        )
        expires = k.expires_at
        if revoked:
            state = f"revoked {revoked:%Y-%m-%d}"
        elif expires and expires <= datetime.now(UTC):
            state = f"expired {expires:%Y-%m-%d}"
        elif expires:
            state = f"until {expires:%Y-%m-%d}"
        else:
            state = "active"
        last = f"{used:%Y-%m-%d %H:%M}" if used else "never"
        print(
            f"{key_id}  {name:20} {role:6} {k.access:5} users {prefix:15} "
            f"created {created:%Y-%m-%d}  "
            f"{state:18} last used {last}"
            f"{'  denies ' + ','.join(denied) if denied else ''}"
            f"{'  trust <= ' + k.trust_ceiling if k.trust_ceiling else ''}"
            f"{_loose(role, prefix, revoked)}"
        )


def _loose(role: str, prefix: str, revoked) -> str:
    """Keys made before prefixes were checked may cover more than meant."""
    if role != "agent" or revoked:
        return ""
    try:
        check_user_prefix(prefix)
    except ValueError:
        return "  WARNING: prefix too broad, replace this key"
    return ""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="make a new key")
    create.add_argument("--name", required=True, help="who it's for; shown in the audit log")
    which = create.add_mutually_exclusive_group(required=True)
    which.add_argument("--admin", action="store_true", help="may do everything")
    which.add_argument("--user-prefix", help="may only touch user ids starting with this")
    create.add_argument(
        "--deny-sensitivity",
        type=lambda text: [c.strip() for c in text.split(",") if c.strip()],
        default=[],
        metavar=",".join(CATEGORIES),
        help="sensitive-data categories this key may never read (comma separated)",
    )
    create.add_argument(
        "--access",
        choices=["read", "write", "erase"],
        help="what it may do (agent keys: write unless given; admin keys: erase)",
    )
    create.add_argument(
        "--expires-in", type=int, metavar="DAYS", help="stop working after this many days"
    )
    create.add_argument(
        "--trust-ceiling",
        choices=["user", "agent", "external"],
        help="the highest trust its writes may claim (default: whatever the caller says)",
    )
    commands.add_parser("list", help="show keys (never their secrets)")
    revoke = commands.add_parser("revoke", help="stop a key working")
    revoke.add_argument("key_id")
    return parser.parse_args()


if __name__ == "__main__":
    main()
