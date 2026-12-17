"""The add path: messages in, extracted facts reconciled against existing memories.

The LLM calls happen outside database transactions. Each fact is then written in its
own short transaction together with its provenance and audit entries, so a fact is
either fully recorded (memory + source + audit trail) or not at all.
"""

import functools
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time
from typing import Any, Concatenate, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import numpy as np

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.config import Settings
from memory_layer.connections import DB, checkout
from memory_layer.embeddings import Embedder
from memory_layer.llm.client import LLMClient, LLMError
from memory_layer.llm.factory import UnconfiguredLLM
from memory_layer.memory import gating, policy
from memory_layer.memory.dates import event_times
from memory_layer.memory.graph import GraphError, GraphStore, NoGraph
from memory_layer.memory.models import (
    AddResult,
    Candidate,
    Classification,
    ClientFact,
    ExtractedFact,
    Extraction,
    FailedFact,
    MemoryChange,
    Message,
    Relation,
    Scope,
    project_of,
)
from memory_layer.memory.owners import UserForgotten, check_not_forgotten, write_window
from memory_layer.memory.prompts import (
    CLASSIFY_PROMPTS,
    CLASSIFY_SCHEMAS,
    CLASSIFY_VERSION,
    DOCUMENT_EXTRACT_PROMPT,
    DOCUMENT_EXTRACT_VERSION,
    EXTRACT_PROMPTS,
    EXTRACT_SCHEMAS,
    EXTRACT_VERSION,
    classification_prompt,
    document_prompt,
    extraction_prompt,
)
from memory_layer.memory.sensitive import (
    Screened,
    SensitiveDataPolicy,
    label_from_source,
    screen_text,
    screen_value,
)
from memory_layer.observability import metrics
from memory_layer.storage import Session

EXCERPT_MAX_CHARS = 500
# Comparisons per fact when concurrent adds keep changing the memory it matched.
RECONCILE_ATTEMPTS = 3

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PendingFact:
    """A fact that passed the filters, with everything needed to write it."""

    fact: ExtractedFact
    embedding: np.ndarray
    source: Message
    scope: Scope
    actor: str
    unconfirmed: bool  # held until confirmed: an untrusted source, or sent as unconfirmed
    metadata: dict[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # kept with the provenance row
    from_client: bool = False  # extracted by the application, not by memory_layer
    trust: policy.Trust = "user"
    quarantine: str | None = None  # the write-policy rule it broke, if any
    valid_to: datetime | None = None  # when a temporary fact stops being true
    derived_from: list[UUID] = field(default_factory=list)  # reflection: the memories cited
    derived_prompt: str | None = None
    reconcile: bool = True  # false: stored as NEW, never compared with other memories
    replace_on_contradiction: bool = False  # newer wins whatever the confidences
    sensitivity: frozenset[str] = frozenset()  # sensitive-data labels (sensitive.py)
    # When its source was said (memory/dates.py): where its validity starts. None: now.
    said_at: datetime | None = None
    # Learned from a document chunk: (document id, version id), named in audit payloads.
    document: tuple[UUID, UUID] | None = None
    extract_prompt: str | None = None  # when not the writer's own extraction prompt


def _in_write_window[**P, R](
    method: Callable[Concatenate[Any, DB, P], R],
) -> Callable[Concatenate[Any, DB, P], R]:
    """Run a writer entry point inside the request's write window (memory/owners.py)."""

    @functools.wraps(method)
    def wrapped(self: Any, db: DB, *args: P.args, **kwargs: P.kwargs) -> R:
        with write_window(db):
            return method(self, db, *args, **kwargs)

    return wrapped


class MemoryWriter:
    def __init__(
        self,
        llm: LLMClient,
        embedder: Embedder,
        settings: Settings,
        extract_version: str = EXTRACT_VERSION,
        graph: GraphStore | None = None,
        classify_version: str = CLASSIFY_VERSION,
    ) -> None:
        if extract_version not in EXTRACT_PROMPTS:
            raise ValueError(f"unknown extraction prompt {extract_version!r}")
        if classify_version not in CLASSIFY_PROMPTS:
            raise ValueError(f"unknown classification prompt {classify_version!r}")
        self._extract_system = EXTRACT_PROMPTS[extract_version]
        # Each prompt version keeps the output schema it was written for, so old runs
        # stay reproducible: only extract-v7 and v8 can mark a fact temporary.
        self._schema = EXTRACT_SCHEMAS.get(extract_version, Extraction)
        self._classify_version = classify_version
        self._classify_schema = CLASSIFY_SCHEMAS.get(classify_version, Classification)
        self._prompt_version = f"{extract_version}/{classify_version}"
        self._llm = llm
        self._embedder = embedder
        self._settings = settings
        self._graph = graph or NoGraph()

    @property
    def llm_missing(self) -> str | None:
        """Why messages can't be extracted here (no LLM is set up), or None."""
        return self._llm.reason if isinstance(self._llm, UnconfiguredLLM) else None

    @property
    def llm(self) -> LLMClient:
        return self._llm

    @property
    def sensitive_data(self) -> SensitiveDataPolicy:
        return self._settings.sensitive_data

    def add_derived(
        self,
        db: DB,
        items: list[tuple[str, float, list[UUID]]],
        scope: Scope,
        *,
        actor: str,
        prompt_version: str,
    ) -> list[MemoryChange]:
        """Observations inferred from memories (reflect.py): (text, confidence, cited
        memory ids). Same policy and reconciliation as any fact; trust 'derived'."""
        if not items:
            return []
        # An observation can combine details, so it is screened like any fact.
        policy = self._settings.sensitive_data
        screened = [(screen_text(text, policy), c, ids) for text, c, ids in items]
        kept = [(found.text, c, ids, found) for found, c, ids in screened if not found.blocked]
        if not kept:
            return []
        # An observation drawn from a health memory is about health too, whatever its
        # wording: it inherits the labels of every memory it cites.
        with checkout(db) as session:
            for _, _, cited, found in kept:
                found.labels |= session.memories.sensitivity_of(cited)
        vectors = self._embedder.embed([text for text, _, _, _ in kept])
        changes = []
        for (text, confidence, cited, found), vector in zip(kept, vectors, strict=True):
            source_id = f"memory:{cited[0]}"
            fact = ExtractedFact(
                text=text, confidence=confidence, source_message_id=source_id, kind="observation"
            )
            pending = _PendingFact(
                fact,
                vector,
                Message(id=source_id, role="memory_layer", content=""),
                scope,
                actor,
                unconfirmed=False,
                trust="derived",
                extra={"derived_from": [str(c) for c in cited]},
                derived_from=cited,
                derived_prompt=prompt_version,
                sensitivity=frozenset(found.labels),
            )
            changes.append(self._write_fact(db, self._apply_policy(pending, [text])))
        return changes

    def release(self, db: DB, memory_id: UUID, *, actor: str) -> gating.Confirmation:
        """Release a quarantined fact (an admin's decision). It was never compared with
        other memories when it was written, so it is compared now, then released as
        gating.release describes: merged into a memory it repeats, replacing one it
        changes, or a memory of its own."""
        with checkout(db) as session:
            memory = session.memories.get_memory(memory_id)
            embedding = session.memories.embedding_of(memory_id)
        if memory is None or memory.status != "quarantined" or embedding is None:
            raise gating.NotUnconfirmed("not a quarantined memory")
        fact = ExtractedFact(
            text=memory.text or "",
            entities=memory.entities,
            confidence=memory.confidence,
            source_message_id=f"memory:{memory_id}",
            kind=memory.kind,
        )
        scope = _reconcile_scope(memory.scope)
        for _ in range(RECONCILE_ATTEMPTS):
            with checkout(db) as session:
                candidates = [
                    c
                    for c in session.memories.find_similar(
                        embedding,
                        scope,
                        self._settings.similar_memories_k,
                        project=project_of(memory.metadata),
                    )
                    if c.id != memory_id
                ]
            classification, target = self._classify(fact, candidates)  # the LLM
            with checkout(db) as session:
                released = gating.release(
                    session,
                    memory_id,
                    actor=actor,
                    relation=classification.relation,
                    target=target,
                    reason=classification.reason,
                )
            if released is not None:
                return released
        with checkout(db) as session:
            released = gating.release(
                session,
                memory_id,
                actor=actor,
                relation=Relation.NEW,
                target=None,
                reason="similar memories kept changing during comparison",
            )
        if released is None:  # can't happen: releasing as NEW has nothing to re-check
            raise RuntimeError("fact was not released")
        return released

    def add(
        self,
        db: DB,
        messages: list[Message],
        scope: Scope,
        actor: str,
        *,
        observed_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AddResult:
        """db: a session, or a source of pooled ones (Storage.session). With a source,
        a session is taken only around each database step, never across LLM calls.
        observed_at: when the conversation took place, for messages without their own
        timestamp; now if not given. Set it when importing past conversations.
        metadata: kept on every fact learned (e.g. the project, which also limits what
        the facts are compared with)."""
        with write_window(db):
            return self._add(db, messages, scope, actor, observed_at=observed_at, metadata=metadata)

    def _add(
        self,
        db: DB,
        messages: list[Message],
        scope: Scope,
        actor: str,
        *,
        observed_at: datetime | None,
        metadata: dict[str, Any] | None,
    ) -> AddResult:
        # Sensitive values are cut out before the LLM, the turns or any excerpt see them.
        messages, removed, cut, labels = self._screen_messages(messages)
        # The turns are kept first: a long add whose extraction fails (or a model's cut
        # off reply) still leaves what was said searchable, and a retry stores it once.
        if self._settings.keep_turns:
            turn_vectors = self._embedder.embed([turn_text(m) for m in messages])
            with checkout(db) as session, session.lock_scope(scope), session.transaction():
                try:
                    check_not_forgotten(session, scope.user_id)
                    session.turns.insert_turns(scope, messages, turn_vectors, labels)
                except UserForgotten:
                    pass  # each fact below is reported as not written, for the same reason
        # Now in MEMORY_LAYER_TIMEZONE, else the server's zone: the person's local day.
        zone = ZoneInfo(self._settings.timezone) if self._settings.timezone else None
        now = datetime.now(zone) if zone else datetime.now().astimezone()
        extracted = self._extract(dated_for_extraction(messages, observed_at or now))
        sources = {m.id: m for m in messages}
        said = event_times(messages, observed_at)
        usable = [self._clean(f) for f in extracted if self._is_usable(f, sources)]
        for fact, found in usable:
            cited = cut.get(fact.source_message_id, set())
            label_from_source(found, fact.text, cited, self._settings.sensitive_data)
        kept = [(f, found) for f, found in usable if not found.blocked]
        refused = [found for _, found in usable if found.blocked]

        vectors = self._embedder.embed([f.text for f, _ in kept]) if kept else []
        self._record_screening(db, scope, actor, removed, refused, set(cut))
        changes, failed = self._write_each(
            db,
            [
                replace(
                    self._pending(fact, vector, sources, scope, actor, found),
                    said_at=said.get(fact.source_message_id),
                    metadata=dict(metadata or {}),
                )
                for (fact, found), vector in zip(kept, vectors, strict=True)
            ],
        )
        return AddResult(
            changes=changes,
            facts_extracted=len(extracted),
            facts_dropped=len(extracted) - len(kept),
            failed=failed,
        )

    @_in_write_window
    def add_from_document(
        self,
        db: DB,
        chunks: list["DocumentChunk"],
        scope: Scope,
        actor: str,
        *,
        title: str | None,
        document_id: UUID,
        version_id: UUID,
        said_at: datetime | None = None,
        trust: Literal["external", "user"] = "external",
    ) -> AddResult:
        """Facts from some of a document's chunks, in one extraction call. Each chunk is
        the source "message" of the facts it states (id chunk:<uuid>), with the
        document's trust: external by default, so they are screened, held and compared
        like facts from a tool result; a person's own notes (trust user, set by an admin
        key) teach facts as the person would. No turns are kept: a chunk is not
        something anyone said. The chunks are already screened for sensitive values,
        and quarantined ones must not be passed in."""
        labelled = {f"c{i}": chunk for i, chunk in enumerate(chunks, start=1)}
        result = self._llm.generate(
            system=DOCUMENT_EXTRACT_PROMPT,
            user=document_prompt(
                title, [(label, c.heading, c.text) for label, c in labelled.items()]
            ),
            schema=Extraction,
        )
        sources = {
            f"chunk:{c.id}": Message(
                id=f"chunk:{c.id}", role="document", content=c.text, source=trust
            )
            for c in chunks
        }
        # Labels back to chunk ids; a fact citing a label we never sent has no source.
        extracted = [
            f.model_copy(update={"source_message_id": f"chunk:{labelled[f.source_message_id].id}"})
            if f.source_message_id in labelled
            else f
            for f in result.facts
        ]
        usable = [self._clean(f) for f in extracted if self._is_usable(f, sources)]
        kept = [(f, found) for f, found in usable if not found.blocked]
        refused = [found for _, found in usable if found.blocked]
        vectors = self._embedder.embed([f.text for f, _ in kept]) if kept else []
        self._record_screening(db, scope, actor, Counter(), refused, set())
        changes, failed = self._write_each(
            db,
            [
                replace(
                    self._pending(fact, vector, sources, scope, actor, found),
                    said_at=said_at,
                    document=(document_id, version_id),
                    extract_prompt=DOCUMENT_EXTRACT_VERSION,
                )
                for (fact, found), vector in zip(kept, vectors, strict=True)
            ],
        )
        return AddResult(
            changes=changes,
            facts_extracted=len(extracted),
            facts_dropped=len(extracted) - len(kept),
            failed=failed,
        )

    def _write_each(
        self, db: DB, pending: list[_PendingFact]
    ) -> tuple[list[MemoryChange], list[FailedFact]]:
        """Write each fact in its own transactions. One whose comparison fails is
        reported, not raised, so the caller learns which facts were written: those stay
        written. If none could be written, the error is raised (the API answers 502)."""
        changes: list[MemoryChange] = []
        failed: list[FailedFact] = []
        first_error: LLMError | None = None
        for item in pending:
            try:
                changes.append(self._write_fact(db, item))
            except UserForgotten as exc:
                metrics.facts_failed(1)
                failed.append(FailedFact(source_message_id=item.source.id, error=str(exc)))
            except LLMError as exc:
                log.warning("fact from %r not written: %s", item.source.id, exc)
                metrics.facts_failed(1)
                first_error = first_error or exc
                failed.append(FailedFact(source_message_id=item.source.id, error=str(exc)))
        if first_error is not None and not changes:
            raise first_error
        return changes, failed

    def _pending(self, fact, vector, sources, scope, actor, found: Screened) -> _PendingFact:
        source = sources[fact.source_message_id]
        cited_trust = policy.trust_of(source.role, source.source)
        external = [
            m.content for m in sources.values() if policy.trust_of(m.role, m.source) == "external"
        ]
        trust, lifted_from = policy.source_trust(fact.text, source.content, cited_trust, external)
        pending = _PendingFact(
            fact,
            vector,
            source,
            scope,
            actor,
            unconfirmed=False,  # _apply_policy holds external facts
            trust=trust,
            valid_to=_end_of_day(getattr(fact, "valid_until", None)),
            # explain shows why a fact citing the person's message is held as external.
            extra={"trust_lowered_from": cited_trust} if lifted_from else {},
            sensitivity=frozenset(found.labels),
        )
        return self._apply_policy(pending, [fact.text, source.content, lifted_from or ""])

    def _apply_policy(self, pending: _PendingFact, texts: list[str]) -> _PendingFact:
        """policy.py: quarantine instruction-like text; hold external facts."""
        if not self._settings.write_policy_enabled:
            return pending
        rule = policy.screen(texts, pending.trust)
        if rule:
            return replace(pending, quarantine=rule)
        if pending.trust == "external":
            status = self._settings.external_fact_status
            if status == "quarantined":
                return replace(pending, quarantine="external_source")
            if status == "unconfirmed":
                return replace(pending, unconfirmed=True)
        return pending

    @_in_write_window
    def add_facts(self, db: DB, facts: list[ClientFact], scope: Scope, actor: str) -> AddResult:
        """Facts the application extracted itself: no extraction call, but the same
        comparison with existing memories as add()."""
        confident = [f for f in facts if f.confidence >= self._settings.min_fact_confidence]
        cleaned = [self._clean_client(f) for f in confident]
        kept = [(f, found) for f, found in cleaned if not found.blocked]
        removed: Counter[str] = Counter()
        for _, found in cleaned:
            removed.update(found.removed)
        touched = {f.source_message_id for f, found in cleaned if found.removed or found.blocked}
        self._record_screening(
            db, scope, actor, removed, [found for _, found in cleaned if found.blocked], touched
        )
        vectors = self._embedder.embed([f.text for f, _ in kept])
        changes, failed = self._write_each(
            db,
            [
                self._pending_from_client(fact, vector, scope, actor, found)
                for (fact, found), vector in zip(kept, vectors, strict=True)
            ],
        )
        return AddResult(
            changes=changes,
            facts_extracted=len(facts),
            facts_dropped=len(facts) - len(kept),
            failed=failed,
        )

    def _pending_from_client(
        self, fact: ClientFact, vector, scope, actor, found: Screened
    ) -> _PendingFact:
        pending = _PendingFact(
            fact=ExtractedFact(
                text=fact.text,
                entities=fact.entities,
                confidence=fact.confidence,
                source_message_id=fact.source_message_id,
                kind=fact.kind,
            ),
            embedding=vector,
            source=Message(
                id=fact.source_message_id, role="client", content=fact.source_excerpt or ""
            ),
            scope=scope,
            actor=actor,
            unconfirmed=fact.status == "unconfirmed",
            metadata=fact.metadata,
            expires_at=fact.expires_at,
            extra=fact.extra,
            from_client=True,
            trust=fact.trust,
            reconcile=fact.reconcile,
            replace_on_contradiction=fact.on_contradiction == "replace",
            sensitivity=frozenset(found.labels),
        )
        return self._apply_policy(pending, [fact.text, fact.source_excerpt or ""])

    # --- sensitive data (sensitive.py) ------------------------------------------------

    def _screen_messages(
        self, messages: list[Message]
    ) -> tuple[list[Message], Counter[str], dict[str, set[str]], dict[str, set[str]]]:
        """Messages with sensitive values cut out (or withheld whole, for blocked health
        details), how many values were removed, which categories each changed message
        lost, and every message's labels (for its turn)."""
        policy = self._settings.sensitive_data
        screened: list[Message] = []
        removed: Counter[str] = Counter()
        cut: dict[str, set[str]] = {}
        labels: dict[str, set[str]] = {}
        for message in messages:
            found = screen_text(message.content, policy, whole_message=True)
            if found.labels:
                labels[message.id] = set(found.labels)
            if found.removed:
                removed.update(found.removed)
                cut[message.id] = set(found.removed)
                message = message.model_copy(update={"content": found.text})
            screened.append(message)
        return screened, removed, cut, labels

    def _clean(self, fact: ExtractedFact) -> tuple[ExtractedFact, Screened]:
        """A fact's text and entities screened. Labels come from the
        fact itself, not from the message it cites (which may mention other things)."""
        policy = self._settings.sensitive_data
        found = screen_text(fact.text, policy)
        entities = [screen_value(e, policy, found) for e in fact.entities]
        update = {"text": found.text, "entities": entities}
        return fact.model_copy(update=update), found

    def _clean_client(self, fact: ClientFact) -> tuple[ClientFact, Screened]:
        policy = self._settings.sensitive_data
        found = screen_text(fact.text, policy)
        update = {
            "text": found.text,
            "entities": [screen_value(e, policy, found) for e in fact.entities],
            "metadata": screen_value(fact.metadata, policy, found),
            "extra": screen_value(fact.extra, policy, found),
        }
        if fact.source_excerpt:
            # The excerpt is what was said: redact it, but don't label the fact from it.
            excerpt = screen_text(fact.source_excerpt, policy)
            found.removed.update(excerpt.removed)
            update["source_excerpt"] = excerpt.text
        return fact.model_copy(update=update), found

    def _record_screening(
        self,
        db: DB,
        scope: Scope,
        actor: str,
        removed: Counter[str],
        refused: list[Screened],
        message_ids: set[str],
    ) -> None:
        """One SCREEN audit entry per add that changed anything: counts, never values."""
        if not removed and not refused:
            return
        payload = {
            "values_removed": dict(sorted(removed.items())),
            "facts_refused": dict(sorted(Counter(c for f in refused for c in f.blocked).items())),
            "source_message_ids": sorted(message_ids),
        }
        with checkout(db) as session, session.transaction():
            append_entry(
                session,
                action=AuditAction.SCREEN,
                actor=actor,
                user_id=scope.user_id,
                memory_id=None,
                reason="sensitive data screened before storage",
                payload=payload,
            )

    # --- deciding -------------------------------------------------------------------

    def _extract(self, messages: list[Message]) -> list[ExtractedFact]:
        """One extraction call per window of messages (extraction_windows): a long
        conversation in one prompt asks for more facts than a reply holds, and a reply
        cut off mid-JSON fails the whole add after its tokens are paid for."""
        facts: list[ExtractedFact] = []
        for window, context in extraction_windows(messages, self._settings.extraction_window_chars):
            result = self._llm.generate(
                system=self._extract_system, user=extraction_prompt(window), schema=self._schema
            )
            # The message repeated from the window before is there to be understood,
            # not read again: what it says was taken from that window.
            facts += [f for f in result.facts if f.source_message_id not in context]
        return facts

    def _is_usable(self, fact: ExtractedFact, sources: dict[str, Message]) -> bool:
        # A fact citing a message we never sent is a hallucination: no source, no memory.
        return (
            fact.confidence >= self._settings.min_fact_confidence
            and fact.source_message_id in sources
            and bool(fact.text.strip())
        )

    def _classify(
        self, fact: ExtractedFact, candidates: list[Candidate]
    ) -> tuple[Classification, Candidate | None]:
        if not candidates:
            return Classification(relation=Relation.NEW, reason="No similar memories."), None

        result = self._llm.generate(
            system=CLASSIFY_PROMPTS[self._classify_version],
            user=classification_prompt(fact, candidates),
            schema=self._classify_schema,
        )
        if result.relation == Relation.NEW:
            return result, None

        target = next((c for c in candidates if c.id == result.target_memory_id), None)
        if target is None:
            fallback = Classification(
                relation=Relation.NEW, reason="Classifier named a memory it wasn't shown."
            )
            return fallback, None
        return result, target

    # --- writing --------------------------------------------------------------------

    def _write_fact(self, db: DB, pending: _PendingFact) -> MemoryChange:
        if pending.quarantine:
            # Not compared with anything: a planted fact mustn't supersede a real one,
            # nor reinforce one. It waits, unsearched, for a person to release it.
            with (
                checkout(db) as session,
                session.lock_scope(_reconcile_scope(pending.scope)),
                session.transaction(),
            ):
                check_not_forgotten(session, pending.scope.user_id)
                change = self._quarantine(session, pending)
            return change.model_copy(update={"kind": pending.fact.kind})
        if not pending.reconcile:
            with checkout(db) as session:
                return self._add_unreconciled(session, pending)
        # The classifier runs outside any transaction, so another add for the same user
        # may change its target meanwhile. Then the fact is compared again; if that keeps
        # happening, it is stored as new rather than branch off a replaced memory.
        for _ in range(RECONCILE_ATTEMPTS):
            with checkout(db) as session:
                candidates = session.memories.find_similar(
                    pending.embedding,
                    _reconcile_scope(pending.scope),
                    self._settings.similar_memories_k,
                    project=project_of(pending.metadata),
                )
            classification, target = self._classify(pending.fact, candidates)  # the LLM
            with checkout(db) as session:
                written = self._apply(
                    session, _inherit_kind(pending, target), classification, target, candidates
                )
            if written is not None:
                break
        else:
            raced = Classification(
                relation=Relation.NEW, reason="similar memories kept changing during comparison"
            )
            with checkout(db) as session:
                written = self._apply(session, pending, raced, None)
        if written is None:  # can't happen: a new fact with no re-check is always written
            raise RuntimeError("fact was not written")
        change, confirmation, pending = written
        if confirmation:
            gating.sync_graph_after_confirm(self._graph, confirmation)
        else:
            self._sync_graph(change, pending)
        return change.model_copy(update={"kind": pending.fact.kind})

    def _apply(
        self,
        session: Session,
        pending: _PendingFact,
        classification: Classification,
        target: Candidate | None,
        compared_with: list[Candidate] | None = None,
    ) -> tuple[MemoryChange, gating.Confirmation | None, _PendingFact] | None:
        """Write the classified fact in one transaction. None, with nothing written, if
        the target is no longer what the classifier was shown, or (for a new fact) if
        the similar memories changed meanwhile.

        compared_with: the candidates the classifier saw; None skips the re-check."""
        confirmation = None
        # Two adds of the same new fact would both see nothing similar and both store
        # it. New facts are written one at a time per owner, each looking again first:
        # the second then finds the first's memory and is compared with it.
        recheck = compared_with if target is None else None
        scope = _reconcile_scope(pending.scope)
        # Every write takes the owner's lock (new facts, the fallback after repeated
        # races, and changes to an existing memory), so writes for one owner go in turn,
        # and none can interleave with forgetting them (memory/owners.py).
        with session.lock_scope(scope), session.transaction():
            check_not_forgotten(session, pending.scope.user_id)
            if target is not None and not session.memories.lock_if_unchanged(
                target.id, target.status
            ):
                return None
            if recheck is not None:
                now_similar = session.memories.find_similar(
                    pending.embedding,
                    scope,
                    self._settings.similar_memories_k,
                    project=project_of(pending.metadata),
                )
                if {c.id for c in now_similar} != {c.id for c in recheck}:
                    return None
            if classification.relation == Relation.NEW:
                return self._add_new(session, pending, classification), None, pending
            if target is None:  # _classify only returns other relations with a target
                raise ValueError(f"{classification.relation} needs a target memory")
            if _older_change(pending, classification, target):
                return self._historical(session, pending, classification, target), None, pending
            match classification.relation:
                case Relation.DUPLICATE:
                    change, confirmation = self._reinforce(session, pending, classification, target)
                case Relation.REFINES | Relation.CONTRADICTS if pending.unconfirmed:
                    change = self._hold(session, pending, classification, target)
                case Relation.REFINES:
                    change = self._refine(session, pending, classification, target)
                case Relation.CONTRADICTS:
                    change = self._contradict(session, pending, classification, target)
        return change, confirmation, pending

    def _add_unreconciled(self, session, pending: _PendingFact) -> MemoryChange:
        why = Classification(
            relation=Relation.NEW, reason="stored without comparison (reconcile: false)"
        )
        with session.lock_scope(_reconcile_scope(pending.scope)), session.transaction():
            check_not_forgotten(session, pending.scope.user_id)
            change = self._add_new(session, pending, why)
        self._sync_graph(change, pending)
        return change.model_copy(update={"kind": pending.fact.kind})

    def _sync_graph(self, change: MemoryChange, pending: _PendingFact) -> None:
        """After the commit, so the graph never shows a memory Postgres rolled back. A
        failure here is logged, not raised: the graph is rebuildable, the write isn't.
        The graph holds current beliefs only, so unconfirmed facts wait."""
        if change.relation == Relation.DUPLICATE or change.status in ("unconfirmed", "superseded"):
            return
        try:
            if change.previous_memory_id:  # it replaced (or closed) an older memory
                self._graph.drop_memories([change.previous_memory_id])
            self._graph.record_memory(change.memory_id, pending.scope, pending.fact.entities)
        except GraphError as exc:
            log.warning("graph out of date for memory %s: %s", change.memory_id, exc)

    def _add_new(self, session, pending: _PendingFact, why: Classification) -> MemoryChange:
        status = "unconfirmed" if pending.unconfirmed else "active"
        memory_id = self._insert(session, pending, status=status)
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.ADD,
            memory_id,
            "new fact",
            relation=why.relation,
            confidence=pending.fact.confidence,
            status=status,
            **({} if pending.reconcile else {"reconcile": False}),
        )
        return MemoryChange(relation=why.relation, memory_id=memory_id, status=status)

    def _quarantine(self, session, pending: _PendingFact) -> MemoryChange:
        why = Classification(
            relation=Relation.NEW, reason=f"quarantined by write policy: {pending.quarantine}"
        )
        memory_id = self._insert(session, pending, status="quarantined")
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.QUARANTINE,
            memory_id,
            "write policy",
            rule=pending.quarantine,
            trust=pending.trust,
        )
        return MemoryChange(relation=Relation.NEW, memory_id=memory_id, status="quarantined")

    def _hold(
        self, session, pending: _PendingFact, why: Classification, target: Candidate
    ) -> MemoryChange:
        """A misheard refinement or contradiction: stored and linked, not applied."""
        memory_id = self._insert(
            session, pending, version=target.version + 1, previous=target.id, status="unconfirmed"
        )
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.ADD,
            memory_id,
            "unconfirmed change held",
            held_relation=why.relation,
            would_replace=str(target.id),
            confidence=pending.fact.confidence,
        )
        return MemoryChange(
            relation=why.relation,
            memory_id=memory_id,
            previous_memory_id=target.id,
            status="unconfirmed",
        )

    def _reinforce(
        self, session, pending: _PendingFact, why: Classification, target: Candidate
    ) -> tuple[MemoryChange, gating.Confirmation | None]:
        if session.memories.has_source(target.id, pending.fact.source_message_id):
            # The same message sent again (a retried add) isn't a second witness.
            return MemoryChange(
                relation=why.relation, memory_id=target.id, status=target.status
            ), None
        # Two independent sources for the same fact: combine them like independent
        # evidence, so confidence rises but never past 1. The confidence is read again
        # under the row lock: another add may have reinforced it since it was compared.
        stored = session.memories.existing_memory(target.id)
        before = stored.confidence
        # Text from a tool or a document repeating what a person said is recorded as a
        # source, but doesn't raise the confidence: otherwise outside text could make a
        # belief strong enough to win a later contradiction outright.
        weaker = pending.trust == "external" and stored.trust != "external"
        combined = before if weaker else 1 - (1 - before) * (1 - pending.fact.confidence)
        session.memories.reinforce(target.id, combined)
        if pending.said_at is not None:
            session.memories.extend_valid_from(target.id, pending.said_at)
        self._record_source(session, target.id, pending, why)
        # Said again by a trusted source: what was held before is now confirmed. Done
        # before this fact's audit entry, so every row lock is taken before the audit
        # log's append lock (the other order can deadlock with a concurrent write).
        confirmation = None
        if target.status == "unconfirmed" and not pending.unconfirmed:
            confirmation = gating.confirm(session, target.id, actor=pending.actor)
        self._audit(
            session,
            pending,
            AuditAction.ACCESS,
            target.id,
            "duplicate fact from a less trusted source" if weaker else "duplicate fact reinforced",
            confidence_before=before,
            confidence_after=combined,
        )
        status = "active" if confirmation else target.status
        return MemoryChange(relation=why.relation, memory_id=target.id, status=status), confirmation

    def _refine(
        self, session, pending: _PendingFact, why: Classification, target: Candidate
    ) -> MemoryChange:
        session.memories.close_memory(target.id, "superseded", at=_change_time(pending, target))
        memory_id = self._insert(session, pending, version=target.version + 1, previous=target.id)
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.SUPERSEDE,
            target.id,
            "refined by newer fact",
            superseded_by=str(memory_id),
        )
        self._audit(
            session,
            pending,
            AuditAction.UPDATE,
            memory_id,
            "new version",
            previous_version_id=str(target.id),
            version=target.version + 1,
            confidence=pending.fact.confidence,
        )
        return MemoryChange(
            relation=why.relation,
            memory_id=memory_id,
            previous_memory_id=target.id,
            status="active",
        )

    def _contradict(
        self, session, pending: _PendingFact, why: Classification, target: Candidate
    ) -> MemoryChange:
        # The newer fact wins outright when the app asked for that, or when the
        # classifier saw a change over time ("moved to Mumbai") rather than a
        # disagreement. Otherwise confidences close together leave both conflicted.
        is_update = getattr(why, "update", False)
        too_close = (
            not (pending.replace_on_contradiction or is_update)
            and abs(pending.fact.confidence - target.confidence)
            <= self._settings.conflict_confidence_margin
        )
        new_status = "conflicted" if too_close else "active"
        old_status = "conflicted" if too_close else "superseded"

        session.memories.close_memory(target.id, old_status, at=_change_time(pending, target))
        memory_id = self._insert(
            session, pending, version=target.version + 1, previous=target.id, status=new_status
        )
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.ADD,
            memory_id,
            "contradicts existing memory",
            contradicts=str(target.id),
            confidence=pending.fact.confidence,
            **({"on_contradiction": "replace"} if pending.replace_on_contradiction else {}),
            **({"update": True} if is_update else {}),
        )
        if too_close:
            for this, other in ((target.id, memory_id), (memory_id, target.id)):
                self._audit(
                    session,
                    pending,
                    AuditAction.CONFLICT,
                    this,
                    "contradiction with similar confidence",
                    conflicts_with=str(other),
                )
        else:
            self._audit(
                session,
                pending,
                AuditAction.SUPERSEDE,
                target.id,
                "contradicted by newer fact",
                superseded_by=str(memory_id),
            )
        return MemoryChange(
            relation=why.relation,
            memory_id=memory_id,
            previous_memory_id=target.id,
            status=new_status,
        )

    def _historical(
        self, session, pending: _PendingFact, why: Classification, target: Candidate
    ) -> MemoryChange:
        """An imported fact said before the memory it would update: what was true back
        then. It's kept as history (true from when it was said until the newer memory
        began, so valid_at finds it), and doesn't touch the newer memory."""
        ended = target.valid_from
        if pending.valid_to is not None and ended is not None:
            ended = min(ended, pending.valid_to)
        memory_id = self._insert(session, replace(pending, valid_to=ended), status="superseded")
        self._record_source(session, memory_id, pending, why)
        self._audit(
            session,
            pending,
            AuditAction.ADD,
            memory_id,
            "older than what is known: kept as history",
            relation=why.relation,
            historical=True,
            superseded_by=str(target.id),
            confidence=pending.fact.confidence,
        )
        return MemoryChange(relation=why.relation, memory_id=memory_id, status="superseded")

    # --- helpers --------------------------------------------------------------------

    def _insert(
        self,
        session,
        pending: _PendingFact,
        *,
        version: int = 1,
        previous: UUID | None = None,
        status: str = "active",
    ) -> UUID:
        return session.memories.insert_memory(
            scope=pending.scope,
            text=pending.fact.text,
            entities=pending.fact.entities,
            embedding=pending.embedding,
            confidence=pending.fact.confidence,
            status=status,
            version=version,
            previous_version_id=previous,
            kind=pending.fact.kind,
            owed_by=pending.fact.owed_by,
            due_date=pending.fact.due_date,
            metadata=pending.metadata,
            expires_at=pending.expires_at,
            trust=pending.trust,
            valid_to=pending.valid_to,
            reconcile=pending.reconcile,
            sensitivity=pending.sensitivity,
            valid_from=pending.said_at,
        )

    def _record_source(
        self, session, memory_id: UUID, pending: _PendingFact, why: Classification
    ) -> None:
        session.memories.insert_provenance(
            memory_id=memory_id,
            source_message_id=pending.source.id,
            source_excerpt=pending.source.content[:EXCERPT_MAX_CHARS] or None,
            extractor_model=self._extractor(pending),
            prompt_version=self._prompt(pending),
            relation=why.relation,
            relation_reason=why.reason,
            extra=pending.extra,
            trust=pending.trust,
            chunk_id=_chunk_id(pending.source.id),
        )
        # An observation cites several memories. After the main row (which still says
        # how the memory came to be), one DERIVED row for each other memory it cites.
        for cited in pending.derived_from[1:]:
            session.memories.insert_provenance(
                memory_id=memory_id,
                source_message_id=f"memory:{cited}",
                source_excerpt=None,
                extractor_model=self._extractor(pending),
                prompt_version=self._prompt(pending),
                relation="DERIVED",
                relation_reason=None,
                trust="derived",
            )

    def _extractor(self, pending: _PendingFact) -> str:
        return "client" if pending.from_client else self._llm.model_name

    def _prompt(self, pending: _PendingFact) -> str:
        if pending.derived_prompt:
            return f"{pending.derived_prompt}/{self._classify_version}"
        if pending.from_client:
            return f"client/{self._classify_version}"
        if pending.extract_prompt:
            return f"{pending.extract_prompt}/{self._classify_version}"
        return self._prompt_version

    def _audit(
        self,
        session,
        pending: _PendingFact,
        action: AuditAction,
        memory_id: UUID,
        reason: str,
        **details,
    ) -> None:
        # Only ids, numbers and fixed strings go in the audit log: it outlives a forget.
        payload = {
            "source_message_id": pending.source.id,
            "extractor_model": self._extractor(pending),
            "prompt_version": self._prompt(pending),
            **({"sensitivity": sorted(pending.sensitivity)} if pending.sensitivity else {}),
            **(
                {"document_id": str(pending.document[0]), "version_id": str(pending.document[1])}
                if pending.document
                else {}
            ),
            **details,
        }
        append_entry(
            session,
            action=action,
            actor=pending.actor,
            user_id=pending.scope.user_id,
            memory_id=memory_id,
            reason=reason,
            payload=payload,
        )


@dataclass(frozen=True)
class DocumentChunk:
    """A chunk handed to add_from_document: its id, its section heading and its text."""

    id: UUID
    heading: str | None
    text: str


def _chunk_id(source_id: str) -> UUID | None:
    """The chunk a source id names (chunk:<uuid>), for the provenance row's link."""
    return UUID(source_id.removeprefix("chunk:")) if source_id.startswith("chunk:") else None


def _reconcile_scope(scope: Scope) -> Scope:
    """New facts are compared with everything known about the user (or agent), not only
    the current session: a new address on call 2 must replace the one from call 1.
    session_id is still stored, and still a search filter."""
    if scope.user_id or scope.agent_id:
        return Scope(user_id=scope.user_id, agent_id=scope.agent_id)
    return scope


def _inherit_kind(pending: _PendingFact, target: Candidate | None) -> _PendingFact:
    """A new version of a commitment is still a commitment, unless the fact says
    otherwise: an unlabelled ("fact") update takes its target's kind."""
    if target is None or pending.fact.kind != "fact" or target.kind in ("fact", "observation"):
        # An observation is reflection's inference; a fact that updates it is the
        # person's own word, not another inference.
        return pending
    return replace(pending, fact=pending.fact.model_copy(update={"kind": target.kind}))


def _older_change(pending: _PendingFact, why: Classification, target: Candidate) -> bool:
    """A refinement or an update said before the memory it would replace began: from an
    import of older mail, say. A plain disagreement (two birthdays) stays a conflict
    whatever its age."""
    if pending.said_at is None or target.valid_from is None:
        return False
    if pending.said_at >= target.valid_from:
        return False
    is_update = getattr(why, "update", False) or pending.replace_on_contradiction
    return why.relation == Relation.REFINES or (why.relation == Relation.CONTRADICTS and is_update)


def _change_time(pending: _PendingFact, target: Candidate) -> datetime | None:
    """When the memory being replaced stopped being true: when its replacement was said,
    if that's known and not before it began; otherwise now."""
    if pending.said_at is None or target.valid_from is None or pending.said_at < target.valid_from:
        return None
    return pending.said_at


def extraction_windows(
    messages: list[Message], max_chars: int
) -> list[tuple[list[Message], set[str]]]:
    """Messages in consecutive windows of about max_chars each (one message larger than
    that is a window of its own). Each window after the first starts with the last
    message of the one before, for context: its id is returned with the window, and
    facts citing it there are dropped."""
    windows: list[tuple[list[Message], set[str]]] = []
    current: list[Message] = []
    size = 0
    context: set[str] = set()
    for message in messages:
        length = len(message.content) + len(message.role) + len(message.id) + 40
        if current and size + length > max_chars and len(current) > len(context):
            windows.append((current, context))
            carried = current[-1]
            current, context = [carried], {carried.id}
            size = len(carried.content) + len(carried.role) + len(carried.id) + 40
        current.append(message)
        size += length
    if len(current) > len(context):
        windows.append((current, context))
    return windows


def dated_for_extraction(messages: list[Message], observed_at: datetime) -> list[Message]:
    """The messages as the extraction prompt sees them: each with a timestamp, so
    "yesterday", a commitment's due date and valid_until are worked out from when it
    was said instead of whatever date the model assumes (often a year it has seen in
    training, or today's, which is wrong for an imported conversation). A message
    without one takes its nearest earlier neighbour's, else its nearest later one's;
    a conversation with none takes observed_at. Stored messages keep what was given."""
    given = [m.timestamp for m in messages]
    filled: list[str | None] = []
    last = None
    for timestamp in given:
        last = timestamp or last
        filled.append(last)
    following = None
    for i in range(len(given) - 1, -1, -1):
        following = given[i] or following
        filled[i] = filled[i] or following or _when(observed_at)
    return [
        m if m.timestamp else m.model_copy(update={"timestamp": stamp})
        for m, stamp in zip(messages, filled, strict=True)
    ]


def _when(moment: datetime) -> str:
    """Like "Monday 2023-05-08 13:56 UTC+05:30". The local day matters for "yesterday",
    so the offset is kept rather than converted to UTC (a naive time is taken as UTC).
    The weekday is spelled out because models miscount it: given only the date, Haiku
    put "till Sunday" on a Monday."""
    offset = moment.strftime("%z") if moment.tzinfo else ""
    zone = f"UTC{offset[:3]}:{offset[3:]}" if offset and offset != "+0000" else "UTC"
    return f"{moment:%A %Y-%m-%d %H:%M} {zone}"


def turn_text(message: Message) -> str:
    """What a turn is embedded as. Questions name who said something and when ("what
    did Gina paint in May?"), so both go in with the words; on LoCoMo conv-30 this
    doubled how often the turn a question needs is among the 10 closest."""
    said = f"{message.role}: {message.content}"
    return f"({message.timestamp}) {said}" if message.timestamp else said


def _end_of_day(day: date | None) -> datetime | None:
    """A temporary fact is true through the end of its last day (UTC)."""
    return datetime.combine(day, time.max, tzinfo=UTC) if day else None
