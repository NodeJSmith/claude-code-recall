"""Search orchestrators: a keyword list fused with chunk-KNN by weighted RRF.

search_sessions returns session cards and search_messages returns exchange
snippets, for the CLI layer (search_cli.py) to format and print. Each reports a
half of the search that couldn't run in SearchResult.degraded, which the CLI
prints as the results' caveat.
"""

import logging
import sqlite3
from collections.abc import Callable
from typing import NamedTuple, TypeVar

from ccrecall.db_base import chunks_fts_exists
from ccrecall.db_vec import branch_embedding_coverage, chunk_vec_queryable
from ccrecall.embeddings import embed_text, model_available
from ccrecall.fusion import fuse_keyword_and_vector, keep_in_top
from ccrecall.health import RECALL_CAVEAT_COVERAGE_THRESHOLD
from ccrecall.models import LOGGER_NAME
from ccrecall.search_hydrate import dedup_by_session, hydrate_cards
from ccrecall.search_query import EMPTY_SCOPE, ScopeFilter, get_fts_branch_ids, get_fts_chunk_ids
from ccrecall.search_vector import execute_chunk_knn, get_vec_chunk_ids, hydrate_snippets

log = logging.getLogger(LOGGER_NAME)

# Each ranker (FTS, vector KNN) is over-fetched before fusion + per-session dedup,
# so the post-filter top-N still has enough candidates: top_k = max(N * mult, floor).
OVERFETCH_MULTIPLIER = 4
OVERFETCH_FLOOR = 20

# Session search rolls chunk-KNN hits up to their best chunk per branch, which can
# collapse many chunks into few branches, so its vector window is this many times
# larger. 8 is a generous chunks-per-session estimate.
CHUNK_COLLAPSE_FACTOR = 8

# Why half of a search didn't run, as SearchResult.degraded and SearchUnavailable.reasons
# carry it, with the cause each one names in a caveat or error.
REASON_NO_MODEL = "no_model"
REASON_NO_VECTOR_TABLE = "no_vector_table"
REASON_EMBED_FAILED = "embed_failed"
REASON_KNN_ERROR = "knn_error"
REASON_NO_KEYWORD_INDEX = "no_keyword_index"
REASON_CAUSES = {
    REASON_NO_MODEL: "embedding model unavailable",
    REASON_NO_VECTOR_TABLE: "embeddings unavailable",
    REASON_EMBED_FAILED: "embedding the query failed",
    REASON_KNN_ERROR: "vector search failed",
    REASON_NO_KEYWORD_INDEX: "keyword index not built yet or unavailable",
}


KnnHits = TypeVar("KnnHits")


class SearchResult(NamedTuple):
    """What a search orchestrator found.

    degraded is the REASON_* code of the half that couldn't run, or None when every
    half the caller asked for ran. ranked follows the result-envelope contract:
    False when the results carry no relevance signal.
    """

    results: list[dict]
    ranked: bool
    degraded: str | None


class SearchUnavailable(Exception):  # noqa: N818 - names the condition, like FileNotFoundError
    """Neither half of a search could run, so there is no answer, not an empty one."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__("no search could run: " + "; ".join(REASON_CAUSES[r] for r in reasons))


def degraded_caveat(reason: str) -> str:
    """The caveat line for results that one half of a search produced alone."""
    remaining = "vector-only" if reason == REASON_NO_KEYWORD_INDEX else "keyword-only"
    return f"{REASON_CAUSES[reason]} — {remaining} results"


def overfetch(max_results: int) -> int:
    return max(max_results * OVERFETCH_MULTIPLIER, OVERFETCH_FLOOR)


def search_sessions(
    conn: sqlite3.Connection,
    query: str,
    fts_level: str | None,
    max_results: int = 5,
    scope: ScopeFilter = EMPTY_SCOPE,
    keyword_only: bool = False,
) -> SearchResult:
    """Search for sessions: the keyword branch list fused with chunk-KNN rolled up to branches.

    With keyword_only, or when vector search can't run (degraded says why), the
    keyword list answers alone. ranked is True for fused results and for non-empty
    fts5 (BM25) results; it is False for the LIKE and fts4 rungs, which order by
    recency and carry no relevance score (fts4 ranking is #35).
    """
    if not query.split():
        return SearchResult([], False, None)

    cursor = conn.cursor()
    chunk_top_k = overfetch(max_results) * CHUNK_COLLAPSE_FACTOR
    if keyword_only:
        return keyword_session_search(cursor, query, fts_level, max_results, scope, degraded=None)

    def session_knn(query_vec: list[float]) -> list[tuple[int, float, int]]:
        return get_vec_chunk_ids(cursor, query_vec, chunk_top_k, scope=scope)

    chunk_hits, degraded = run_vector_half(conn, query, session_knn)
    if chunk_hits is None:
        return keyword_session_search(cursor, query, fts_level, max_results, scope, degraded)
    return fused_session_search(cursor, query, fts_level, max_results, scope, chunk_hits)


def keyword_session_search(
    cursor: sqlite3.Cursor,
    query: str,
    fts_level: str | None,
    max_results: int,
    scope: ScopeFilter,
    degraded: str | None,
) -> SearchResult:
    """Session cards from the keyword branch list alone."""
    fts_rows = get_fts_branch_ids(cursor, query, fts_level, overfetch(max_results), scope=scope)
    ranked = fts_level == "fts5" and bool(fts_rows)
    branch_scores = {bid: score for bid, score in fts_rows if score is not None} if ranked else None
    ordered_ids = dedup_by_session(cursor, [bid for bid, _score in fts_rows])[:max_results]
    cards = hydrate_cards(cursor, ordered_ids, branch_scores=branch_scores)
    log.info(
        "Session search for %r returned %d result(s) from keywords alone",
        query,
        len(cards),
        extra={"degraded": degraded},
    )
    return SearchResult(cards, ranked, degraded)


def fused_session_search(
    cursor: sqlite3.Cursor,
    query: str,
    fts_level: str | None,
    max_results: int,
    scope: ScopeFilter,
    chunk_hits: list[tuple[int, float, int]],
) -> SearchResult:
    """Session cards from the keyword branch list fused with the chunk-KNN branch list."""
    fts_ids = [bid for bid, _score in get_fts_branch_ids(cursor, query, fts_level, overfetch(max_results), scope=scope)]
    # Only BM25 (fts5) orders the keyword list by relevance; fts4 and LIKE order it by
    # recency, so there it gets no extra weight and its first entry no reserved slot.
    keyword_ranked = fts_level == "fts5"
    scored = fuse_keyword_and_vector(fts_ids, [bid for bid, _dist, _cid in chunk_hits], keyword_ranked=keyword_ranked)
    rrf_scores = dict(scored)

    deduped_ids = dedup_by_session(cursor, [bid for bid, _score in scored])
    if keyword_ranked and fts_ids:
        deduped_ids = keep_in_top(deduped_ids, fts_ids[0], max_results)
    ordered_ids = deduped_ids[:max_results]

    # Observability: log under-fill so chronic collapse is visible
    if len(ordered_ids) < max_results and chunk_hits:
        log.info(
            "search under-fill: %d chunks → %d sessions (collapse ratio %.1f); "
            "consider retrieval tuning if this persists",
            len(chunk_hits),
            len(ordered_ids),
            len(chunk_hits) / max(len(ordered_ids), 1),
        )

    cards = hydrate_cards(cursor, ordered_ids, branch_scores={bid: rrf_scores[bid] for bid in ordered_ids})
    log.info("Session search for %r returned %d result(s) (vector search on)", query, len(cards))
    return SearchResult(cards, True, None)


def search_messages(
    conn: sqlite3.Connection,
    query: str,
    fts_level: str | None,
    max_results: int = 5,
    scope: ScopeFilter = EMPTY_SCOPE,
) -> SearchResult:
    """Search for matched exchanges: BM25 over chunks_fts fused with chunk-KNN.

    No per-session rollup, so several exchanges of one session can all appear.
    Either half answers alone when the other can't run, and degraded says which
    one didn't. Raises SearchUnavailable when neither can, so a caller never reads
    "couldn't search" as "no matches". ranked is False only for an empty query.
    """
    if not query.split():
        return SearchResult([], False, None)

    cursor = conn.cursor()
    top_k = overfetch(max_results)
    # None means a half couldn't run; an empty list means it ran and matched nothing.
    keyword_ready = fts_level == "fts5" and chunks_fts_exists(conn)
    keyword_hits = get_fts_chunk_ids(cursor, query, top_k, scope=scope) if keyword_ready else None

    def exchange_knn(query_vec: list[float]) -> list[tuple[int, float]]:
        hits = execute_chunk_knn(cursor, query_vec, top_k, scope=scope)
        return [(chunk_id, 1.0 - distance) for chunk_id, _branch_id, distance in hits]

    vector_hits, vector_reason = run_vector_half(conn, query, exchange_knn)
    if keyword_hits is None and vector_hits is None:
        assert vector_reason is not None  # noqa: S101 - run_vector_half names why whenever it returns no hits
        raise SearchUnavailable([REASON_NO_KEYWORD_INDEX, vector_reason])

    snippets = hydrate_snippets(cursor, fuse_exchange_hits(keyword_hits, vector_hits, max_results))
    degraded = REASON_NO_KEYWORD_INDEX if keyword_hits is None else vector_reason
    log.info("Message search for %r returned %d snippet(s)", query, len(snippets), extra={"degraded": degraded})
    return SearchResult(snippets, True, degraded)


def run_vector_half(
    conn: sqlite3.Connection,
    query: str,
    knn: Callable[[list[float]], KnnHits],
) -> tuple[KnnHits | None, str | None]:
    """Embed the query and run knn on it, or return None and the REASON_* code for why not.

    knn's database errors become REASON_KNN_ERROR, so the caller falls back to its
    keyword half and says so rather than reading the failure as "no matches".
    """
    if not model_available():
        return None, REASON_NO_MODEL
    if not chunk_vec_queryable(conn):
        return None, REASON_NO_VECTOR_TABLE
    try:
        query_vec = embed_text(query)
    except Exception:  # embed_text wraps a third-party model stack (fastembed/onnxruntime)
        log.exception("embedding the search query failed")
        return None, REASON_EMBED_FAILED
    try:
        return knn(query_vec), None
    except sqlite3.Error:
        log.exception("chunk KNN failed; falling back to keyword results")
        return None, REASON_KNN_ERROR


def fuse_exchange_hits(
    keyword_hits: list[tuple[int, float]] | None,
    vector_hits: list[tuple[int, float]] | None,
    max_results: int,
) -> list[tuple[int, float]]:
    """The top max_results (chunk_id, score_raw) pairs from whichever rankings ran.

    With both, score_raw is the fused RRF score; with one, that ranking's own order
    and score (negated BM25 or 1 - distance).
    """
    if keyword_hits is None:
        return (vector_hits or [])[:max_results]
    if vector_hits is None:
        return keyword_hits[:max_results]
    keyword_ids = [chunk_id for chunk_id, _score in keyword_hits]
    scored = fuse_keyword_and_vector(keyword_ids, [chunk_id for chunk_id, _score in vector_hits], keyword_ranked=True)
    rrf_scores = dict(scored)
    ordered = [chunk_id for chunk_id, _score in scored]
    if keyword_ids:
        ordered = keep_in_top(ordered, keyword_ids[0], max_results)
    return [(chunk_id, rrf_scores[chunk_id]) for chunk_id in ordered[:max_results]]


def results_caveat(conn: sqlite3.Connection, degraded: str | None) -> str | None:
    """The caveat line for a search's results: which half didn't run, else embedding coverage."""
    return degraded_caveat(degraded) if degraded else compute_caveat(conn)


def compute_caveat(conn: sqlite3.Connection) -> str | None:
    """Return a one-line recall caveat or None when results are unimpaired.

    Returns a caveat string when embeddings are unavailable (results degraded
    to keyword-only), when any branch has only draft-quality embeddings, or
    when full-quality coverage is below RECALL_CAVEAT_COVERAGE_THRESHOLD.
    Returns None at/above threshold with no draft-quality branches on a
    healthy install, or when total == 0 (nothing embedded yet — not a
    degradation). A failure computing coverage degrades to None so a broken
    probe never breaks the recall itself.

    Three-state coverage: a branch with only draft-quality
    chunks is searchable, just not at full fidelity — it must not read as
    "not embedded" the way a bare embedded/total ratio would suggest.
    """
    try:
        if not chunk_vec_queryable(conn):
            return degraded_caveat(REASON_NO_VECTOR_TABLE)
        embedded_full, embedded_draft, total = branch_embedding_coverage(conn)
        if total == 0:
            return None
        full_pct = int(100 * embedded_full / total)
        if embedded_draft > 0:
            return f"{full_pct}% of history fully embedded; {embedded_draft} branch(es) have draft quality embeddings"
        if embedded_full / total < RECALL_CAVEAT_COVERAGE_THRESHOLD:
            return f"{full_pct}% of history embedded; results may be partial"
        return None
    except Exception:
        log.exception("caveat computation failed")
        return None
