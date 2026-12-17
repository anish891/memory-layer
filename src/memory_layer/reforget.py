"""Keep a ledger of forgets outside the database, and re-apply them after a restore.
See docs/operations.md.

    # on a schedule, next to each backup (append; --after-seq makes it incremental)
    uv run python -m memory_layer.reforget ledger --after-seq 0 >> forget-ledger.jsonl

    # after restoring a backup, before the API serves anyone
    uv run python -m memory_layer.reforget replay forget-ledger.jsonl --dry-run
    uv run python -m memory_layer.reforget replay forget-ledger.jsonl > new-receipts.jsonl

Both read and write ForgetReceipt JSON, one per line: the ledger's lines, and the
receipts the API returned, can be replayed alike. The ledger holds user ids and
reasons, like the receipts: keep it as carefully as the backups.
"""

import argparse
import sys

from memory_layer.audit.log import verify_log
from memory_layer.config import get_settings
from memory_layer.graph_rebuild import graph_from_settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.reforget import forget_ledger, parse_receipt, replay
from memory_layer.storage import script_session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    ledger = commands.add_parser("ledger", help="print every forget's receipt as JSON Lines")
    ledger.add_argument("--after-seq", type=int, default=0, help="only forgets after this seq")
    again = commands.add_parser("replay", help="forget again whoever a restore brought back")
    again.add_argument("receipts", help="a file of receipts, one JSON object per line")
    again.add_argument("--dry-run", action="store_true", help="report, change nothing")
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.command == "ledger":
        with script_session(settings) as session:
            for receipt in forget_ledger(session, after_seq=args.after_seq):
                print(receipt.model_dump_json())
        return 0

    with open(args.receipts, encoding="utf-8") as lines:
        receipts = [parse_receipt(line) for line in lines if line.strip()]
    graph = graph_from_settings(settings) if settings.graph_enabled else NoGraph()
    try:
        with script_session(settings) as session:
            results = replay(
                session, receipts, actor="restore-replay", graph=graph, dry_run=args.dry_run
            )
            report = verify_log(session)
    finally:
        graph.close()
    for result in results:
        if result.new_receipt is not None:
            print(result.new_receipt.model_dump_json())
    counts: dict[str, int] = {}
    for result in results:
        counts[result.outcome] = counts.get(result.outcome, 0) + 1
    summary = ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items())) or "nothing"
    print(f"{len(results)} receipts: {summary}", file=sys.stderr)
    for result in results:
        if result.outcome == "log_differs":
            print(
                f"seq {result.audit_seq} ({result.receipt_id}) holds another entry: the API "
                "wrote before the replay ran; forgotten again to be safe",
                file=sys.stderr,
            )
    head = f"{report.head_seq} {report.head_hash}" if report.ok else "BROKEN"
    print(f"audit chain: {'ok' if report.ok else 'BROKEN'}; head {head}", file=sys.stderr)
    if not args.dry_run:
        print("republish the head wherever you anchor it: the restore changed it", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
