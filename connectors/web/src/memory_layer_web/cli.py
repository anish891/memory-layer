"""memory-layer-web: read chosen web pages into memory_layer.

    memory-layer-web connect --user-id acme:asha --name "Help centre"
    memory-layer-web sync --connector-id <id> --user-id acme:asha --seed https://help.acme.com/
    memory-layer-web disconnect --connector-id <id> --reason "ticket 42" --forget

The memory_layer API and key come from MEMORY_LAYER_API_URL and MEMORY_LAYER_API_KEY. Pages
are fetched from where you run this, never by the memory_layer server.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from memory_layer_client import MemoryLayerError

from memory_layer_web import USER_AGENT
from memory_layer_web.crawl import Crawler
from memory_layer_web.fetch import DEFAULT_MAX_BYTES, Fetcher, guarded_client
from memory_layer_web.robots import Robots
from memory_layer_web.sync import ConnectorNotActive, State, sync

DEFAULT_STATE = Path.home() / ".config" / "memory-layer-web"


def main(argv: list[str] | None = None, memory=None) -> int:
    """memory: a memory_layer client (tests pass a fake); by default one from the
    environment."""
    args = _parser().parse_args(argv)
    try:
        if memory is None:
            from memory_layer_client import MemoryLayer

            memory = MemoryLayer(timeout=120)
        return args.run(args, memory)
    except (ConnectorNotActive, MemoryLayerError, ValueError, OSError) as exc:
        print(f"memory-layer-web: {exc}", file=sys.stderr)
        return 1


def _connect(args: argparse.Namespace, memory) -> int:
    connector = memory.create_connector("url", args.name, user_id=args.user_id)
    print(f"Created connector {connector.id}. Sync with --connector-id {connector.id}.")
    return 0


def _sync(args: argparse.Namespace, memory) -> int:
    client = guarded_client(proxy=args.proxy)
    fetcher = Fetcher(client, max_bytes=args.max_bytes)
    crawler = Crawler(
        fetcher,
        Robots(fetcher, USER_AGENT),
        max_depth=args.max_depth,
        max_pages=args.max_pages,
        delay=args.delay,
        allow_hosts=args.allow_host,
    )
    state = State.load(args.state or DEFAULT_STATE / f"state-{args.connector_id}.json")
    try:
        summary = sync(
            crawler,
            fetcher,
            memory,
            state,
            connector_id=args.connector_id,
            user_id=args.user_id,
            seeds=args.seed,
            extract_facts=not args.no_facts,
        )
    finally:
        client.close()
    for error in summary.errors:
        print(f"  {error}", file=sys.stderr)
    print(summary.line())
    return 1 if summary.failed else 0


def _disconnect(args: argparse.Namespace, memory) -> int:
    receipt = memory.disconnect_connector(
        args.connector_id, reason=args.reason, forget=args.forget, dry_run=args.dry_run
    )
    if args.forget and not args.dry_run:
        # The connector's own record of what it read goes too.
        (args.state or DEFAULT_STATE / f"state-{args.connector_id}.json").unlink(missing_ok=True)
    verb = "Would forget" if args.dry_run else "Forgot" if args.forget else "Disconnected"
    print(
        f"{verb}: {receipt.documents_forgotten} documents, "
        f"{len(receipt.memories_forgotten)} memories erased, "
        f"{len(receipt.memories_restored)} restored. Receipt {receipt.receipt_id}, "
        f"audit seq {receipt.audit_seq}, chain head {receipt.chain_head}."
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-layer-web", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    connect = commands.add_parser("connect", help="record this connector in memory_layer")
    connect.add_argument("--user-id", required=True)
    connect.add_argument("--name", required=True, help="a label; no personal details")
    connect.set_defaults(run=_connect)

    run = commands.add_parser("sync", help="crawl the seeds and send what changed")
    run.add_argument("--connector-id", required=True)
    run.add_argument("--user-id", required=True, help="the connector's user id")
    run.add_argument("--seed", action="append", required=True, help="a start URL (repeatable)")
    run.add_argument("--max-depth", type=int, default=2, help="links from a seed (default 2)")
    run.add_argument("--max-pages", type=int, default=100, help="pages per run (default 100)")
    run.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    run.add_argument(
        "--allow-host", action="append", default=[], help="another host to follow (repeatable)"
    )
    run.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    run.add_argument("--state", type=Path, help="state file (default under ~/.config)")
    run.add_argument("--no-facts", action="store_true", help="store and index only")
    run.add_argument(
        "--proxy",
        help="send requests through this proxy; it then decides where they go, so the "
        "address checks apply to it alone",
    )
    run.set_defaults(run=_sync)

    stop = commands.add_parser("disconnect", help="stop the connector")
    stop.add_argument("--connector-id", required=True)
    stop.add_argument("--reason", required=True, help="kept in the audit log: no personal details")
    stop.add_argument("--forget", action="store_true", help="also erase everything it taught")
    stop.add_argument("--dry-run", action="store_true")
    stop.add_argument("--state", type=Path)
    stop.set_defaults(run=_disconnect)
    return parser
