"""API keys: who is calling, and which users' memories they may touch.

A key looks like mr_<id>_<secret>. The id is public and finds the row; only a SHA-256
of the secret is stored, and it's compared in constant time.

admin keys can do everything. agent keys may only touch user ids that start with
their prefix, both for requests naming a user and for requests naming a memory (the
memory's owner is checked). A memory a key may not touch answers 404, not 403, so a
key can't learn which memory ids exist.

Each key also has an access level, checked for every request before the route runs
(db.get_principal, with the route table in ROUTE_ACCESS): read (search, list, explain),
write (also add and review memories, documents, imports, connectors, events), or erase
(also forget, revert, delete documents, disconnect connectors). An agent key that may
write can't erase unless it was made to, so one that leaks can't wipe the users it
reads. A key may also expire, after which it is refused as a revoked one is.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from fastapi import HTTPException

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.memory.policy import Trust
from memory_layer.memory.sensitive import CATEGORIES
from memory_layer.storage import Session

KEY_PREFIX = "mr"

Role = Literal["admin", "agent"]
Access = Literal["read", "write", "erase"]
_LEVEL: dict[str, int] = {"read": 0, "write": 1, "erase": 2}

# What each route needs, by method and path as declared. Every GET needs read; every
# other method needs write unless it is listed here, so a new route is safe by default.
ROUTE_ACCESS: dict[tuple[str, str], Access] = {
    # Reads sent as POST (a body carries the query).
    ("POST", "/memories/search"): "read",
    ("POST", "/memories/batch-search"): "read",
    ("POST", "/hooks/session-start"): "read",
    ("POST", "/hooks/prompt"): "read",
    # MCP tool calls are checked again when they reach the API, one by one.
    ("POST", "/mcp"): "read",
    ("GET", "/mcp"): "read",
    ("DELETE", "/mcp"): "read",
    # Taking things away.
    ("POST", "/scopes/{user_id:path}/forget"): "erase",
    ("POST", "/memories/{memory_id}/forget"): "erase",
    ("POST", "/sessions/{session_id:path}/forget"): "erase",
    ("POST", "/scopes/{user_id:path}/revert"): "erase",
    ("POST", "/imports/revert"): "erase",
    ("DELETE", "/documents/{document_id}"): "erase",
    ("POST", "/connectors/{connector_id}/disconnect"): "erase",
}


def access_needed(method: str, route_path: str | None) -> Access:
    if route_path is not None and (method, route_path) in ROUTE_ACCESS:
        return ROUTE_ACCESS[(method, route_path)]
    return "read" if method in ("GET", "HEAD", "OPTIONS") else "write"


@dataclass(frozen=True)
class Principal:
    name: str  # recorded as the actor in the audit log
    role: Role
    user_prefix: str | None = None
    # Sensitive-data categories this key may never read (memory/sensitive.py).
    deny_sensitivity: frozenset[str] = frozenset()
    access: Access = "erase"
    # The highest trust this key's writes may claim (None: whatever the caller says).
    trust_ceiling: Trust | None = None

    def require_access(self, needed: Access) -> None:
        if _LEVEL[self.access] >= _LEVEL[needed]:
            return
        what = {"write": "change anything", "erase": "forget, revert or delete"}[needed]
        raise HTTPException(
            403,
            f"this key may {self.access} only, not {what}; make one with "
            f"--access {needed} (python -m memory_layer.keys)",
        )

    def denies(self, labels: Iterable[str] | None) -> bool:
        """Whether something with these sensitivity labels is hidden from this key."""
        return bool(self.deny_sensitivity.intersection(labels or ()))

    def actor(self, detail: str | None = None) -> str:
        """The audit actor: the key's name, plus the caller's own label if it gave one
        (e.g. which agent inside the service)."""
        return f"{self.name}/{detail}" if detail and detail != "api" else self.name

    def may_touch(self, user_id: str | None) -> bool:
        if self.role == "admin":
            return True
        return user_id is not None and user_id.startswith(self.user_prefix or "\0")

    def require_user(self, user_id: str | None) -> None:
        if not self.may_touch(user_id):
            raise HTTPException(
                403, f"this key may only use user ids starting with {self.user_prefix!r}"
            )

    def read_limit(self, user_id: str | None) -> str | None:
        """For reads: check a named user, or, when none is named, return the user-id
        prefix the results must be limited to (None means no limit: an admin key)."""
        if user_id is not None:
            self.require_user(user_id)
            return None
        return None if self.role == "admin" else self.user_prefix

    def require_memory(self, session: Session, memory_id: UUID) -> None:
        memory = session.memories.get_memory(memory_id)
        # A memory with a denied label looks like it doesn't exist, as another user's
        # does; so does a quarantined one to any key but an admin's (reviewers decide).
        if (
            memory is None
            or not self.may_touch(memory.user_id)
            or self.denies(memory.sensitivity)
            or (memory.status == "quarantined" and self.role != "admin")
        ):
            raise HTTPException(404, "memory not found")

    def require_admin(self) -> None:
        if self.role != "admin":
            raise HTTPException(403, "this needs an admin key")


# Used when MEMORY_LAYER_AUTH_REQUIRED=false (local development only).
UNAUTHENTICATED = Principal(name="api", role="admin")


@dataclass(frozen=True)
class NewKey:
    id: str
    name: str
    key: str  # shown once; only its hash is stored


_PREFIX_ENDS = (":", "-", "_", "/")


def check_user_prefix(prefix: str | None) -> None:
    """An agent key's prefix must end at a separator, so "acme:" can't also cover
    "acmecorp", and must not look like the start of a UUID (hex digits and dashes
    only), which callers first seen before "caller:" ids existed still use."""
    if not prefix:
        raise ValueError("an agent key needs a user prefix")
    if not prefix.endswith(_PREFIX_ENDS):
        raise ValueError(
            f"end the prefix with one of {' '.join(_PREFIX_ENDS)} (e.g. {prefix + ':'!r}), "
            "so it can't also cover longer names"
        )
    if re.fullmatch(r"[0-9a-fA-F-]+", prefix):
        raise ValueError(
            "a prefix of only hex digits and dashes could match a caller's UUID user id"
        )


def check_deny_sensitivity(categories: Iterable[str]) -> list[str]:
    """The categories, checked and sorted. Unknown names are refused, not ignored: a
    typo must not leave health details readable."""
    chosen = sorted(set(categories))
    unknown = [c for c in chosen if c not in CATEGORIES]
    if unknown:
        raise ValueError(f"unknown sensitive-data categories {unknown}; use {list(CATEGORIES)}")
    return chosen


def create_key(
    session: Session,
    *,
    name: str,
    role: Role,
    user_prefix: str | None,
    actor: str,
    deny_sensitivity: Iterable[str] = (),
    access: Access | None = None,
    expires_at: datetime | None = None,
    trust_ceiling: Trust | None = None,
) -> NewKey:
    """access: None gives an admin key erase and an agent key write (it may add and
    review, not forget or delete, unless made with access="erase"). trust_ceiling: the
    highest trust its writes may claim, for a key that relays text it doesn't vouch for;
    None takes the caller's word."""
    if role == "agent":
        check_user_prefix(user_prefix)
    if access is None:
        access = "erase" if role == "admin" else "write"
    if access not in _LEVEL:
        raise ValueError(f"access must be one of {list(_LEVEL)}")
    if trust_ceiling not in (None, "user", "agent", "external"):
        raise ValueError("trust ceiling must be user, agent or external")
    denied = check_deny_sensitivity(deny_sensitivity)
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    with session.transaction():
        session.keys.insert(
            key_id=key_id,
            name=name,
            secret_hash=_hash(secret),
            role=role,
            user_prefix=user_prefix if role == "agent" else None,
            deny_sensitivity=denied,
            access=access,
            expires_at=expires_at,
            trust_ceiling=trust_ceiling,
        )
        append_entry(
            session,
            action=AuditAction.KEY_CREATE,
            actor=actor,
            reason="api key created",
            payload={
                "key_id": key_id,
                "name": name,
                "role": role,
                "user_prefix": user_prefix,
                "deny_sensitivity": denied,
                "access": access,
                "expires_at": expires_at.isoformat() if expires_at else None,
                "trust_ceiling": trust_ceiling,
            },
        )
    return NewKey(id=key_id, name=name, key=f"{KEY_PREFIX}_{key_id}_{secret}")


def revoke_key(session: Session, key_id: str, *, actor: str) -> bool:
    with session.transaction():
        name = session.keys.revoke(key_id)
        if name is None:
            return False
        append_entry(
            session,
            action=AuditAction.KEY_REVOKE,
            actor=actor,
            reason="api key revoked",
            payload={"key_id": key_id, "name": name},
        )
    return True


def authenticate(session: Session, presented: str) -> Principal | None:
    """The key's principal, or None if it's malformed, unknown, revoked, expired or
    wrong."""
    parts = presented.split("_", 2)
    if len(parts) != 3 or parts[0] != KEY_PREFIX:
        return None
    _, key_id, secret = parts
    key = session.keys.find_active(key_id)
    if key is None or not hmac.compare_digest(key.secret_hash, _hash(secret)):
        return None
    # Rough last-used time, written at most once a minute per key.
    session.keys.mark_used(key_id)
    return Principal(
        name=key.name,
        role=cast(Role, key.role),
        user_prefix=key.user_prefix,
        deny_sensitivity=frozenset(key.deny_sensitivity),
        access=cast(Access, key.access),
        trust_ceiling=cast("Trust | None", key.trust_ceiling),
    )


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()
