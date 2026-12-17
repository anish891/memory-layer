"""Turn Gmail threads into memory_layer imports.

- Only threads matching your Gmail search are read, and only for people listed in your
  people file (email address -> memory_layer user id). Everyone else is ignored.
- In each thread, the person's messages are theirs (role "user"), messages from your
  mailbox or your domains are yours ("assistant"), and anyone else's are left out
  unless include_others is set, and then sent as external, so what they claim about
  the person is held for confirmation.
- A From address is believed only if Gmail authenticated it (DMARC, or DKIM from the
  sender's domain), or the message was sent from your mailbox. Anyone can put the
  person's address, or one at your domain, in From: such a message is sent as
  external, so what it claims is held for confirmation like anyone else's.
- Ids sent to memory_layer are opaque: the mailbox is hashed, and Gmail's thread and
  message ids carry no personal data. Subjects and addresses are never sent.
- A thread whose historyId hasn't changed since the last sync isn't fetched again;
  memory_layer also skips a version it already has, and extracts only new messages.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from memory_layer_gmail.parse import EmailMessage, parse_message

MAX_CHARS = 20_000  # the API's limit per message


class Mailbox(Protocol):
    def account(self) -> str: ...
    def threads(self, query: str, limit: int) -> Iterable[dict]: ...
    def thread(self, thread_id: str) -> dict: ...


class Memory(Protocol):
    """What sync needs from memory_layer_client.MemoryLayer."""

    def import_source(
        self, user_id: str, *, source_id: str, kind: str, version: str, messages: list[dict]
    ) -> Any: ...


def load_people(path: Path) -> dict[str, str]:
    """A CSV with columns email,user_id. Addresses are matched case-insensitively."""
    people: dict[str, str] = {}
    with path.open(newline="") as file:
        for row in csv.DictReader(file):
            email = (row.get("email") or "").strip().lower()
            user_id = (row.get("user_id") or "").strip()
            if not email or not user_id:
                raise ValueError(f"{path}: every row needs email and user_id")
            if email in people and people[email] != user_id:
                raise ValueError(f"{path}: {email} is listed with two user ids")
            people[email] = user_id
    return people


def account_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Planned:
    user_id: str
    source_id: str
    version: str
    messages: list[dict]


def plan_thread(
    thread: dict,
    *,
    mailbox: str,
    people: dict[str, str],
    our_domains: frozenset[str],
    include_others: bool = False,
) -> list[Planned]:
    """One import per listed person who wrote in the thread."""
    parsed = [parse_message(m) for m in thread.get("messages", [])]
    mailbox = mailbox.lower()

    def ours(address: str) -> bool:
        return address == mailbox or address.rsplit("@", 1)[-1] in our_domains

    writers = [m.sender for m in parsed]
    persons = [a for a in dict.fromkeys(writers) if a in people and not ours(a)]
    plans = []
    for person in persons:
        messages = [
            _message(m, person, ours, include_others)
            for m in parsed
            if m.text and (m.sender == person or ours(m.sender) or include_others)
        ]
        if not messages:
            continue
        plans.append(
            Planned(
                user_id=people[person],
                source_id=f"gmail:{account_hash(mailbox)}:{thread['id']}",
                version=str(thread["historyId"]),
                messages=messages,
            )
        )
    return plans


def _message(m: EmailMessage, person: str, ours: Callable[[str], bool], others: bool) -> dict:
    if m.sender == person and m.authenticated:
        role, source = "user", "user"
    elif ours(m.sender) and (m.from_mailbox or m.authenticated):
        role, source = "assistant", "agent"
    else:  # someone else, or a From address Gmail couldn't vouch for
        role, source = "other", "external"
    message = {"id": m.id, "role": role, "content": m.text[:MAX_CHARS], "source": source}
    if m.sent_at is not None:
        message["timestamp"] = m.sent_at.isoformat()
    return message


@dataclass
class State:
    """Which version of each thread was last imported, per mailbox."""

    path: Path
    threads: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> State:
        if path.exists():
            return cls(path, json.loads(path.read_text()).get("threads", {}))
        return cls(path)

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump({"threads": self.threads}, file)
        tmp.replace(self.path)


@dataclass
class Summary:
    threads: int = 0
    unchanged: int = 0
    without_people: int = 0
    imports: Counter[str] = field(default_factory=Counter)  # by status
    facts: int = 0
    failed: int = 0

    def line(self) -> str:
        done = ", ".join(f"{n} {status}" for status, n in sorted(self.imports.items())) or "none"
        return (
            f"{self.threads} threads: {self.unchanged} unchanged since the last sync, "
            f"{self.without_people} with no listed person, imports: {done}, "
            f"{self.facts} facts extracted, {self.failed} failed"
        )


def sync(
    gmail: Mailbox,
    memory: Memory | None,
    *,
    query: str,
    people: dict[str, str],
    our_domains: Iterable[str],
    state: State,
    limit: int,
    include_others: bool = False,
    log: Callable[[str], None] = print,
) -> Summary:
    """memory=None is a dry run: what would be imported is logged, nothing is sent."""
    mailbox = gmail.account()
    domains = frozenset(d.lower().lstrip("@") for d in our_domains)
    summary = Summary()
    for listed in gmail.threads(query, limit):
        summary.threads += 1
        if state.threads.get(listed["id"]) == str(listed["historyId"]):
            summary.unchanged += 1
            continue
        plans = plan_thread(
            gmail.thread(listed["id"]),
            mailbox=mailbox,
            people=people,
            our_domains=domains,
            include_others=include_others,
        )
        if not plans:
            summary.without_people += 1
        ok = True
        for plan in plans:
            if memory is None:
                roles = Counter(m["role"] for m in plan.messages)
                log(f"would import thread {listed['id']} for {plan.user_id}: {dict(roles)}")
                continue
            try:
                result = _send(memory, plan)
            except Exception as exc:  # one bad thread mustn't stop the rest
                ok = False
                summary.failed += 1
                log(f"thread {listed['id']} for {plan.user_id}: {type(exc).__name__}: {exc}")
                continue
            summary.imports[result.status] += 1
            summary.facts += result.result.facts_extracted if result.result else 0
        if memory is not None and ok:
            state.threads[listed["id"]] = str(listed["historyId"])
            state.save()  # after every thread, so a stopped sync resumes where it was
    return summary


def _send(memory: Memory, plan: Planned):
    def send():
        return memory.import_source(
            plan.user_id,
            source_id=plan.source_id,
            kind="gmail",
            version=plan.version,
            messages=plan.messages,
        )

    try:
        return send()
    except Exception as exc:
        wait = getattr(exc, "retry_after", None)
        if wait is None:
            raise
        time.sleep(float(wait))  # rate limited: wait as told, then try once more
        return send()
