"""Screen what was stored before sensitive-data screening existed, or under an older policy.

    uv run python -m memory_layer.screen --rescan --dry-run        # report only
    uv run python -m memory_layer.screen --rescan                  # change it
    uv run python -m memory_layer.screen --rescan --user asha      # one user

New adds are screened as they arrive (memory/sensitive.py). This applies the current
policy (MEMORY_LAYER_SENSITIVE_DATA__*) to everything already stored and not forgotten:
memories of every version, their entities and metadata, provenance
excerpts and extras, conversation turns, and profile lines.

- Values the policy redacts or blocks are cut out in place, and text that changed is
  embedded again, so the old wording isn't recoverable from the vector either.
- Labels are added (never removed), so filtered searches and keys created with
  --deny-sensitivity cover old data too.
- A memory that blocked health details would now refuse is reported, not changed: it
  was believed until now, and deleting it is a decision (forget or revert).

Each user's changes are one transaction with one SCREEN audit entry (counts and memory
ids, never values). --dry-run writes nothing. In Docker:
docker compose exec api python -m memory_layer.screen --rescan --dry-run
"""

import argparse
import getpass
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.config import get_settings
from memory_layer.embeddings import Embedder
from memory_layer.memory.models import Message
from memory_layer.memory.sensitive import Screened, SensitiveDataPolicy, screen_text, screen_value
from memory_layer.memory.write import turn_text
from memory_layer.storage import Session, script_session


@dataclass
class UserReport:
    user_id: str | None
    memories_changed: list[UUID] = field(default_factory=list)
    turns_changed: int = 0
    excerpts_changed: int = 0
    profile_lines_changed: int = 0
    values_removed: Counter[str] = field(default_factory=Counter)
    labels_added: Counter[str] = field(default_factory=Counter)
    would_refuse: list[UUID] = field(default_factory=list)  # blocked now, left as they are

    @property
    def changed(self) -> bool:
        return bool(
            self.memories_changed
            or self.turns_changed
            or self.excerpts_changed
            or self.profile_lines_changed
        )

    def summary(self) -> str:
        who = self.user_id if self.user_id is not None else "(no user id)"
        parts = [
            f"{len(self.memories_changed)} memories",
            f"{self.turns_changed} turns",
            f"{self.excerpts_changed} excerpts",
            f"{self.profile_lines_changed} profile lines",
        ]
        line = f"{who}: {', '.join(parts)}"
        if self.values_removed:
            line += f"; values removed {dict(sorted(self.values_removed.items()))}"
        if self.labels_added:
            line += f"; labels added {dict(sorted(self.labels_added.items()))}"
        if self.would_refuse:
            ids = ", ".join(str(i) for i in self.would_refuse)
            line += f"; now blocked, left for you to forget or revert: {ids}"
        return line


def rescan(
    session: Session,
    policy: SensitiveDataPolicy,
    embedder: Embedder | None,
    *,
    actor: str,
    user_id: str | None = None,
    dry_run: bool = False,
) -> list[UserReport]:
    """Screen stored data user by user. embedder is needed unless dry_run (changed text
    is embedded again)."""
    if not dry_run and embedder is None:
        raise ValueError("an embedder is needed to re-embed changed text")
    reports = []
    for who in _users(session, user_id):
        report = UserReport(who)
        plan = _plan(session, policy, who, report)
        if report.changed and not dry_run and embedder is not None:  # None refused above
            _apply(session, plan, report, embedder, actor=actor)
        reports.append(report)
    return reports


def _users(session: Session, user_id: str | None) -> list[str | None]:
    if user_id is not None:
        return [user_id]
    users = session.memories.users_to_rescan()
    return sorted(users, key=lambda u: (u is None, u or ""))


@dataclass
class _Plan:
    memories: list[dict[str, Any]] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)
    excerpts: list[dict[str, Any]] = field(default_factory=list)
    profile: list[dict] | None = None


def _plan(
    session: Session, policy: SensitiveDataPolicy, who: str | None, report: UserReport
) -> _Plan:
    plan = _Plan()
    memories = session.memories.rescan_rows(who)
    turns = session.turns.rescan_rows(who)
    excerpts = session.memories.excerpts_for_rescan(who)

    labels_by_memory: dict[UUID, set[str]] = {}
    for row in memories:
        found = screen_text(row["text"], policy)
        entities = [screen_value(e, policy, found) for e in row["entities"]]
        metadata = screen_value(row["metadata"], policy, found)
        labels = set(row["sensitivity"]) | found.labels
        labels_by_memory[row["id"]] = labels
        if found.blocked - {"payment_card", "aadhaar", "pan"}:
            report.would_refuse.append(row["id"])
        new = {"text": found.text, "entities": entities}
        old = {k: row[k] for k in new}
        if new == old and metadata == row["metadata"] and labels == set(row["sensitivity"]):
            continue
        report.memories_changed.append(row["id"])
        report.values_removed.update(found.removed)
        report.labels_added.update(labels - set(row["sensitivity"]))
        plan.memories.append(
            {
                **new,
                "id": row["id"],
                "metadata": metadata,
                "sensitivity": sorted(labels),
                "reembed": found.text != row["text"],
            }
        )

    for row in turns:
        found = screen_text(row["content"], policy, whole_message=True)
        labels = set(row["sensitivity"]) | found.labels
        if found.text == row["content"] and labels == set(row["sensitivity"]):
            continue
        report.turns_changed += 1
        report.values_removed.update(found.removed)
        message = Message(id="", role=row["role"], content=found.text, timestamp=row["said_at"])
        plan.turns.append(
            {
                "id": row["id"],
                "content": found.text,
                "sensitivity": sorted(labels),
                "embed_as": turn_text(message) if found.text != row["content"] else None,
            }
        )

    for row in excerpts:
        found = Screened("")
        excerpt = screen_value(row["source_excerpt"], policy, found)
        extra = screen_value(row["extra"], policy, found)
        if excerpt == row["source_excerpt"] and extra == row["extra"]:
            continue
        report.excerpts_changed += 1
        report.values_removed.update(found.removed)
        plan.excerpts.append({"id": row["id"], "excerpt": excerpt, "extra": extra})

    if who is not None:
        plan.profile = _plan_profile(session, policy, who, labels_by_memory, report)
    return plan


def _plan_profile(
    session: Session, policy, who: str, labels_by_memory, report: UserReport
) -> list | None:
    stored = session.profiles.lines(who)
    if stored is None:
        return None
    lines, changed = [], 0
    for line in stored:
        found = screen_text(line["text"], policy)
        cited = set().union(*(labels_by_memory.get(UUID(i), set()) for i in line["memory_ids"]))
        labels = sorted(set(line.get("sensitivity", [])) | found.labels | cited)
        updated = {**line, "text": found.text, "sensitivity": labels}
        # A line with no labels and an unchanged text needs nothing: reading a profile
        # works out labels for lines written before they existed.
        if found.text != line["text"] or labels != sorted(line.get("sensitivity", [])):
            changed += 1
            report.values_removed.update(found.removed)
        lines.append(updated)
    report.profile_lines_changed = changed
    return lines if changed else None


def _apply(
    session: Session, plan: _Plan, report: UserReport, embedder: Embedder, *, actor: str
) -> None:
    # Embed before the transaction: the model can take a while on a big user.
    memory_texts = [m["text"] for m in plan.memories if m["reembed"]]
    turn_texts = [t["embed_as"] for t in plan.turns if t["embed_as"] is not None]
    vectors = iter(embedder.embed(memory_texts + turn_texts) if memory_texts or turn_texts else [])

    with session.transaction():
        for m in plan.memories:
            session.memories.rewrite_screened(
                m["id"],
                text=m["text"],
                entities=m["entities"],
                metadata=m["metadata"],
                sensitivity=m["sensitivity"],
                embedding=next(vectors) if m["reembed"] else None,
            )
        for t in plan.turns:
            session.turns.rewrite_screened(
                t["id"],
                content=t["content"],
                sensitivity=t["sensitivity"],
                embedding=next(vectors) if t["embed_as"] is not None else None,
            )
        for e in plan.excerpts:
            session.memories.rewrite_excerpt(e["id"], excerpt=e["excerpt"], extra=e["extra"])
        if plan.profile is not None and report.user_id is not None:
            session.profiles.rewrite_lines(report.user_id, plan.profile)
        append_entry(
            session,
            action=AuditAction.SCREEN,
            actor=actor,
            user_id=report.user_id,
            reason="stored data rescreened",
            payload={
                "rescan": True,
                "memory_ids": [str(i) for i in report.memories_changed],
                "turns_changed": report.turns_changed,
                "excerpts_changed": report.excerpts_changed,
                "profile_lines_changed": report.profile_lines_changed,
                "values_removed": dict(sorted(report.values_removed.items())),
                "labels_added": dict(sorted(report.labels_added.items())),
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--rescan", action="store_true", required=True, help="screen stored data")
    parser.add_argument("--user", help="only this user id")
    parser.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    args = parser.parse_args()

    settings = get_settings()
    embedder = None
    if not args.dry_run:
        from memory_layer.embeddings import SentenceTransformerEmbedder

        embedder = SentenceTransformerEmbedder(
            settings.embedding_model, settings.embedding_revision
        )
    with script_session(settings) as session:
        reports = rescan(
            session,
            settings.sensitive_data,
            embedder,
            actor=f"screen-cli:{getpass.getuser()}",
            user_id=args.user,
            dry_run=args.dry_run,
        )

    changed = [r for r in reports if r.changed or r.would_refuse]
    verb = "would change" if args.dry_run else "changed"
    totals: defaultdict[str, int] = defaultdict(int)
    for report in changed:
        print(report.summary())
        totals["memories"] += len(report.memories_changed)
        totals["turns"] += report.turns_changed
        totals["excerpts"] += report.excerpts_changed
        totals["profile lines"] += report.profile_lines_changed
    summary = ", ".join(f"{n} {what}" for what, n in totals.items()) or "nothing"
    print(f"\n{len(reports)} users screened; {verb}: {summary}.")
    if not args.dry_run and settings.graph_enabled and totals["memories"]:
        print("The entity graph still holds the old text: python -m memory_layer.graph_rebuild")


if __name__ == "__main__":
    main()
