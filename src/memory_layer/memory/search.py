"""The read path: find memories and leave an audit trail of what was shown.

With query text, nearest neighbours by embedding plus memories sharing the query's rare
words form the candidate pool, and the full formula (cosine, keyword, entity, recency,
confidence, graph) re-ranks it. With a rerank model set, a cross-encoder then re-scores
the best of those, and its score is one more weighted signal in the breakdown. Every
returned memory gets an ACCESS audit entry carrying its score breakdown, which is what
explain reports.

Without query text it's a listing ("open commitments for this caller"): filters only,
ordered by time or due date, no breakdown. It is still audited, but doesn't count as
recent use, since an app may list the same things at the start of every conversation.

With chunks_k, a ranked search also returns the closest document chunks, scored with
the same formula and their own weights (confidence 1.0; no entities or graph), each
with its breakdown, and recorded in one ACCESS entry per owner (chunk ids, no text).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import NewEntry, append_entries
from memory_layer.coalesce import Coalescer
from memory_layer.config import ChunkScoreWeights, ScoreWeights, Settings
from memory_layer.connections import DB, checkout
from memory_layer.embeddings import Embedder
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.models import (
    ChunkFilter,
    ChunkRecord,
    ListOrder,
    MemoryFilter,
    MemoryRecord,
    Scope,
    ScoredCandidate,
    ScoredChunk,
    TurnRecord,
)
from memory_layer.memory.scoring import ScoreBreakdown, recency_decay, score
from memory_layer.rerank import Reranker
from memory_layer.storage import Session

# How many of the best cosine matches count as "seeds" for the graph bonus.
GRAPH_SEEDS = 3


class SearchHit(BaseModel):
    rank: int
    memory: MemoryRecord
    breakdown: ScoreBreakdown | None  # None for a listing: nothing was scored


class TurnHit(BaseModel):
    rank: int
    turn: TurnRecord
    similarity: float
    keyword: float = 0.0  # idf-weighted share of the query's words the turn contains
    rerank: float = 0.0  # the cross-encoder's score, when turns are re-ranked


class ChunkHit(BaseModel):
    rank: int
    chunk: ChunkRecord
    breakdown: ScoreBreakdown


Source = Literal["memories", "turns", "chunks"]
SOURCES: tuple[Source, ...] = ("memories", "turns", "chunks")


class SearchResult(BaseModel):
    hits: list[SearchHit]
    turns: list[TurnHit] = []  # the conversation itself, when asked for (turns_k)
    weights: ScoreWeights
    include_history: bool
    ranked: bool  # False when there was no query text and this is a listing
    # Document chunks and the weights that ranked them, only when asked for (chunks_k):
    # without it the response is exactly what it was before documents existed.
    chunks: list[ChunkHit] | None = None
    chunk_weights: ChunkScoreWeights | None = None

    @model_serializer(mode="wrap")
    def _leave_out_unasked_chunks(self, handler: SerializerFunctionWrapHandler) -> Any:
        data = handler(self)
        if isinstance(data, dict) and self.chunks is None:
            data.pop("chunks", None)
            data.pop("chunk_weights", None)
        return data


@dataclass(frozen=True)
class SearchSpec:
    scope: Scope
    query: str | None = None
    k: int = 10
    include_history: bool = False
    include_unconfirmed: bool = True
    kinds: list[str] | None = None
    metadata: dict[str, Any] | None = field(default=None)
    where: dict[str, Any] | None = field(default=None)
    open_items_only: bool = False
    order_by: ListOrder = "created_at"  # listings only
    turns_k: int = 0  # also return this many of the closest conversation turns
    chunks_k: int = 0  # also return this many of the closest document chunks
    include_sources: Sequence[Source] = SOURCES
    user_prefix: str | None = None  # set by the API for agent keys that name no user
    include_quarantined: bool = False
    trust: Sequence[str] | None = None
    as_of: datetime | None = None
    valid_at: datetime | None = None
    sensitivity: Sequence[str] | None = None
    exclude_sensitivity: Sequence[str] | None = None

    def memory_filter(self) -> MemoryFilter:
        return MemoryFilter(
            scope=self.scope,
            include_history=self.include_history,
            include_unconfirmed=self.include_unconfirmed,
            kinds=self.kinds,
            metadata=self.metadata,
            conditions=self.where,
            open_items_only=self.open_items_only,
            user_prefix=self.user_prefix,
            include_quarantined=self.include_quarantined,
            trust=self.trust,
            as_of=self.as_of,
            valid_at=self.valid_at,
            sensitivity=self.sensitivity,
            exclude_sensitivity=self.exclude_sensitivity,
        )

    def chunk_filter(self) -> ChunkFilter:
        return ChunkFilter(
            scope=self.scope,
            user_prefix=self.user_prefix,
            include_quarantined=self.include_quarantined,
            trust=self.trust,
            as_of=self.as_of,
            sensitivity=self.sensitivity,
            exclude_sensitivity=self.exclude_sensitivity,
        )


@dataclass
class _Gathered:
    """What a search read from the database, before ranking (MemorySearcher._gather)."""

    listed: list[MemoryRecord] | None = None
    pool: list[ScoredCandidate] | None = None
    turns: list[tuple[TurnRecord, float, float]] | None = None
    chunks: list[ChunkHit] | None = None


type AccessLog = Coalescer[list[NewEntry], None]


def new_access_log() -> AccessLog:
    """Where one app's searches queue their ACCESS entries: one per database, since a
    batch is written through whichever waiting search's session runs it."""
    return Coalescer(max_size=200, size=len)


class MemorySearcher:
    def __init__(
        self,
        embedder: Embedder,
        graph: GraphStore,
        settings: Settings,
        reranker: Reranker | None = None,
        access_log: AccessLog | None = None,
        count_reads: bool = True,
    ) -> None:
        if settings.rerank_model and reranker is None:
            # The weights count on a rerank score: without one every score would drop.
            raise ValueError("settings name a rerank model but no reranker was given")
        self._embedder = embedder
        self._graph = graph
        self._settings = settings
        self._reranker = reranker if settings.rerank_model else None
        # The API passes one per app, so concurrent searches share appends.
        self._access_log = access_log or new_access_log()
        # False for a benchmark: a question's search mustn't make what it returned look
        # recent to the next question's (reads are still audited).
        self._count_reads = count_reads

    def search(
        self,
        db: DB,
        query: str | None,
        scope: Scope,
        *,
        actor: str,
        now: datetime | None = None,
        **options: Any,
    ) -> SearchResult:
        """options: any SearchSpec field (k, kinds, metadata, include_unconfirmed, ...).
        db: a session, or a source of them (see batch)."""
        spec = SearchSpec(scope=scope, query=query, **options)
        return self.batch(db, {"result": spec}, actor=actor, now=now)["result"]

    def rerank_pairs(self, specs: Iterable[SearchSpec]) -> int:
        """At most how many (query, text) pairs the cross-encoder scores for these
        searches: 0 without a rerank model."""
        if self._reranker is None:
            return 0
        candidates = self._settings.rerank_candidates
        pairs = 0
        for spec in specs:
            if not spec.query:
                continue  # a listing isn't ranked
            if self._settings.score_weights.rerank > 0:
                pairs += min(candidates, max(spec.k, self._settings.search_candidate_pool))
            turns = spec.turns_k and "turns" in spec.include_sources
            if self._settings.turn_rerank_weight > 0 and turns:
                pairs += candidates
        return pairs

    def batch(
        self,
        db: DB,
        specs: dict[str, SearchSpec],
        *,
        actor: str,
        now: datetime | None = None,
    ) -> dict[str, SearchResult]:
        """Several named searches, with every query text embedded in a single call.

        db: a session, or a source of pooled ones (Storage.session). With a source, a
        connection is held only to read the candidates and then to record what was
        returned, not through the embedding, ranking and reranking between, which are
        CPU work: a pool of 10 connections then serves more than 10 searches at once."""
        texts = {name: spec.query for name, spec in specs.items() if spec.query}
        vectors = self._embedder.embed(list(texts.values()))
        embeddings = dict(zip(texts, vectors, strict=True))
        at = now or datetime.now(UTC)
        with checkout(db) as session:
            gathered = {
                name: self._gather(session, spec, embeddings.get(name), at)
                for name, spec in specs.items()
            }
        results = {
            name: self._finish(gathered[name], spec, embeddings.get(name), at)
            for name, spec in specs.items()
        }
        with checkout(db) as session:
            for name, spec in specs.items():
                result = results[name]
                self._record_access(
                    session,
                    result.hits,
                    spec,
                    actor=actor,
                    turns=result.turns,
                    chunks=result.chunks or [],
                )
        return results

    def _gather(
        self, session: Session, spec: SearchSpec, embedding: np.ndarray | None, now: datetime
    ) -> "_Gathered":
        """Everything a search reads from the database: candidates, not yet ranked."""
        gathered = _Gathered()
        if "memories" not in spec.include_sources:
            pass
        elif embedding is None:
            gathered.listed = session.memories.listing(spec.memory_filter(), spec.k, spec.order_by)
        else:
            pool_size = max(spec.k, self._settings.search_candidate_pool)
            which = spec.memory_filter()
            terms = session.memories.query_terms(spec.query or "", which)  # set with the embedding
            gathered.pool = session.memories.hybrid_candidates(embedding, terms, which, pool_size)
        if embedding is not None and spec.turns_k and "turns" in spec.include_sources:
            gathered.turns = session.turns.nearest_turns(
                embedding,
                spec.memory_filter(),
                max(spec.turns_k, self._settings.rerank_candidates)
                if self._reranks_turns
                else spec.turns_k,
                query=spec.query,
                keyword_weight=self._settings.turn_keyword_weight,
                pool=self._settings.search_candidate_pool,
            )
        if spec.chunks_k and "chunks" in spec.include_sources:
            gathered.chunks = (
                self._chunks(session, spec, embedding, now)
                if embedding is not None
                else []  # a listing ranks nothing, chunks included
            )
        return gathered

    @property
    def _reranks_turns(self) -> bool:
        return self._reranker is not None and self._settings.turn_rerank_weight > 0

    def _finish(
        self,
        gathered: "_Gathered",
        spec: SearchSpec,
        embedding: np.ndarray | None,
        now: datetime,
    ) -> SearchResult:
        """Rank (and rerank) what was gathered. No database: the graph bonus asks the
        graph store, and the rest is CPU."""
        hits: list[SearchHit] = []
        if gathered.listed is not None:
            hits = [
                SearchHit(rank=i, memory=m, breakdown=None)
                for i, m in enumerate(gathered.listed, 1)
            ]
        elif gathered.pool is not None:
            ranked = self._rank(gathered.pool, now)
            ranked = self._rerank_memories(spec.query or "", ranked, spec.k)[: spec.k]
            hits = [
                SearchHit(rank=i, memory=memory, breakdown=breakdown)
                for i, (memory, breakdown) in enumerate(ranked, start=1)
            ]
        turns = []
        if gathered.turns is not None:
            scored = [
                (turn, similarity, keyword, 0.0) for turn, similarity, keyword in gathered.turns
            ]
            if self._reranks_turns:
                scored = self._rerank_turns(spec.query or "", scored)
            turns = [
                TurnHit(
                    rank=i,
                    turn=turn,
                    similarity=round(similarity, 6),
                    keyword=round(keyword, 6),
                    rerank=round(rerank, 6),
                )
                for i, (turn, similarity, keyword, rerank) in enumerate(
                    scored[: spec.turns_k], start=1
                )
            ]
        chunks = gathered.chunks
        return SearchResult(
            hits=hits,
            turns=turns,
            weights=self._settings.score_weights,
            include_history=spec.include_history,
            ranked=embedding is not None,
            chunks=chunks,
            chunk_weights=self._settings.chunk_score_weights if chunks is not None else None,
        )

    def _chunks(
        self, session: Session, spec: SearchSpec, embedding: np.ndarray, now: datetime
    ) -> list[ChunkHit]:
        which = spec.chunk_filter()
        terms = session.documents.chunk_terms(spec.query or "", which)
        pool_size = max(spec.chunks_k, self._settings.search_candidate_pool)
        pool = session.documents.chunk_candidates(embedding, terms, which, pool_size)
        ranked = sorted(
            ((c.chunk, self._chunk_score(c, now)) for c in pool),
            key=lambda pair: pair[1].score,
            reverse=True,
        )[: spec.chunks_k]
        return [
            ChunkHit(rank=i, chunk=chunk, breakdown=breakdown)
            for i, (chunk, breakdown) in enumerate(ranked, start=1)
        ]

    def _chunk_score(self, candidate: ScoredChunk, now: datetime) -> ScoreBreakdown:
        return score(
            cosine=candidate.similarity,
            # When its version became current: chunks aren't marked as used when read.
            recency=recency_decay(
                candidate.chunk.valid_from, now, self._settings.recency_half_life_days
            ),
            confidence=1.0,
            graph=0.0,
            keyword=candidate.keyword,
            entity=0.0,
            weights=self._settings.chunk_score_weights,
        )

    def _rank(
        self, pool: list[ScoredCandidate], now: datetime
    ) -> list[tuple[MemoryRecord, ScoreBreakdown]]:
        memories = [candidate.memory for candidate in pool]
        # pool arrives ordered by cosine, so the first few are the closest matches.
        bonuses = self._graph.neighbour_bonus(memories, seeds=memories[:GRAPH_SEEDS])

        scored = [
            (
                c.memory,
                score(
                    cosine=c.similarity,
                    # When last used, else when it was said (an imported old email
                    # isn't recent just because it was imported today).
                    recency=recency_decay(
                        c.memory.last_accessed_at or c.memory.valid_from,
                        now,
                        self._settings.recency_half_life_days,
                    ),
                    confidence=c.memory.confidence,
                    graph=bonuses.get(c.memory.id, 0.0),
                    keyword=c.keyword,
                    entity=c.entity,
                    weights=self._settings.score_weights,
                ),
            )
            for c in pool
        ]
        return sorted(scored, key=lambda pair: pair[1].score, reverse=True)

    def _rerank_memories(
        self, query: str, ranked: list[tuple[MemoryRecord, ScoreBreakdown]], k: int
    ) -> list[tuple[MemoryRecord, ScoreBreakdown]]:
        """Re-score the formula's best rerank_candidates with the cross-encoder, best
        first; any more that k asks for follow them, in the formula's order."""
        if self._reranker is None or self._settings.score_weights.rerank == 0 or not ranked:
            return ranked
        n = self._settings.rerank_candidates
        top, rest = ranked[:n], ranked[n:k]
        judged = self._reranker.score(query, [memory.text or "" for memory, _ in top])
        if judged is None:  # the model isn't available: the formula's order stands
            return ranked
        rescored = [
            (
                memory,
                score(
                    cosine=b.cosine,
                    recency=b.recency,
                    confidence=b.confidence,
                    graph=b.graph,
                    keyword=b.keyword,
                    entity=b.entity,
                    rerank=r,
                    weights=self._settings.score_weights,
                ),
            )
            for (memory, b), r in zip(top, judged, strict=True)
        ]
        return sorted(rescored, key=lambda pair: pair[1].score, reverse=True) + rest

    def _rerank_turns(
        self, query: str, turns: list[tuple[TurnRecord, float, float, float]]
    ) -> list[tuple[TurnRecord, float, float, float]]:
        """(1 - w) * the turn's own score + w * the cross-encoder's, best first, for the
        best rerank_candidates; any others follow them in their own order."""
        if self._reranker is None:
            return turns
        n = self._settings.rerank_candidates
        turns, rest = turns[:n], turns[n:]
        # The same text the turn was embedded as: who said it and when, which the
        # questions name ("what did Gina paint in May?").
        judged = self._reranker.score(query, [_turn_text(t) for t, *_ in turns])
        if judged is None:
            return turns + rest
        kw, w = self._settings.turn_keyword_weight, self._settings.turn_rerank_weight
        rescored = [
            (turn, sim, keyword, r)
            for (turn, sim, keyword, _), r in zip(turns, judged, strict=True)
        ]
        return (
            sorted(
                rescored,
                key=lambda t: (1 - w) * ((1 - kw) * t[1] + kw * t[2]) + w * t[3],
                reverse=True,
            )
            + rest
        )

    def _record_access(
        self,
        session: Session,
        hits: list[SearchHit],
        spec: SearchSpec,
        *,
        actor: str,
        turns: list[TurnHit],
        chunks: list[ChunkHit],
    ) -> None:
        if not hits and not turns and not chunks:
            return
        # One entry per owner of what was returned (a search naming no user files each
        # under its own user), listing each memory with its rank and score parts. One
        # entry per memory made the log grow by about ten rows a search.
        by_owner: dict[str | None, list[SearchHit]] = {}
        for hit in hits:
            by_owner.setdefault(hit.memory.user_id, []).append(hit)
        entries = [
            NewEntry(
                action=AuditAction.ACCESS,
                actor=actor,
                user_id=owner,
                reason="returned by search" if spec.query else "returned by listing",
                payload={
                    "k": spec.k,
                    "include_history": spec.include_history,
                    "memories": [
                        {
                            "memory_id": str(hit.memory.id),
                            "rank": hit.rank,
                            **(hit.breakdown.model_dump() if hit.breakdown else {"listed": True}),
                        }
                        for hit in shown
                    ],
                },
            )
            for owner, shown in by_owner.items()
        ]
        if turns:  # one entry for the turns shown: ids only, never their text
            entries.append(
                NewEntry(
                    action=AuditAction.ACCESS,
                    actor=actor,
                    user_id=spec.scope.user_id,
                    reason="turns returned by search",
                    payload={"turn_ids": [str(t.turn.id) for t in turns]},
                )
            )
        # One entry per owner for the chunks shown (an agent key reading across its
        # users files each under the right user): ids only, never their text.
        owners: dict[str | None, list[ChunkHit]] = {}
        for hit in chunks:
            owners.setdefault(hit.chunk.user_id, []).append(hit)
        entries += [
            NewEntry(
                action=AuditAction.ACCESS,
                actor=actor,
                user_id=user_id,
                reason="chunks returned by search",
                payload={
                    "chunk_ids": [str(h.chunk.id) for h in shown],
                    "document_ids": sorted({str(h.chunk.document_id) for h in shown}),
                },
            )
            for user_id, shown in owners.items()
        ]
        # The read counts first, in their own transaction: appending takes the audit
        # log's single lock until commit, so it must hold no row writes (PERF-008).
        if spec.query and hits and self._count_reads:  # a listing isn't "use" either
            with session.transaction():
                session.memories.touch([hit.memory.id for hit in hits])
        # Numbers only: the query text stays out of the append-only log. Searches that
        # finish while another is appending are written with it, in one transaction:
        # one lock and one commit for the batch, not one each.
        self._access_log.run(entries, lambda batches: _append_together(session, batches))


def _append_together(session: Session, batches: list[list[NewEntry]]) -> list[None]:
    with session.transaction():
        append_entries(session, [entry for entries in batches for entry in entries])
    return [None] * len(batches)


def _turn_text(turn: TurnRecord) -> str:
    said = f"{turn.role}: {turn.content or ''}"
    return f"({turn.said_at}) {said}" if turn.said_at else said
