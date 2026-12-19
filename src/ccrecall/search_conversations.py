"""Search orchestrators: FTS5/FTS4/LIKE fused with chunk-KNN via RRF.

Returns cards (Entrypoint A, session-level) or snippets (Entrypoint B,
exchange-level) for the CLI layer (search_cli.py) to format and print.
"""

import logging
import sqlite3
from typing import NamedTuple

from ccrecall.db_vec import branch_embedding_coverage, chunk_vec_queryable
from ccrecall.embeddings import embed_text, model_available
from ccrecall.fusion import rrf_scored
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

# Chunk overfetch factor for A: chunk-KNN returns many chunks per branch, so the
# post-best-chunk-per-branch rollup may collapse N chunks to far fewer branches.
# Multiply the overfetch by this factor so the post-rollup session count fills
# max_results. Start at 8 (generous chunks-per-session estimate).
CHUNK_COLLAPSE_FACTOR = 8

# The keyword list counts this many times the vector list in fusion. With equal weights,
# a session ranked moderately in both lists outscores the top keyword match when that
# match has no vector hit, and dozens of sessions typically sit in both lists (#290).
# Weights of 3-4 scored best on scripts/recall_bench.py; heavier ones start losing the
# lookups that only the vector side finds.
FTS_FUSION_WEIGHT = 3.0

# Why half of a search didn't run, as reported in SearchResult.degraded and
# SearchUnavailable.reasons, with the caveat line each one puts on the results.
NO_MODEL = "no_model"
NO_VECTOR_TABLE = "no_vector_table"
EMBED_FAILED = "embed_failed"
KNN_ERROR = "knn_error"
NO_KEYWORD_INDEX = "no_keyword_index"
DEGRADED_CAVEATS = {
    NO_MODEL: "embedding model unavailable — keyword-only results",
    NO_VECTOR_TABLE: "embeddings unavailable — keyword-only results",
    EMBED_FAILED: "embedding the query failed — keyword-only results",
    KNN_ERROR: "vector search failed — keyword-only results",
    NO_KEYWORD_INDEX: "keyword index unavailable — vector-only results",
}


class SearchResult(NamedTuple):
    """What a search orchestrator found.

    degraded names the half that couldn't run (a DEGRADED_CAVEATS key), or is None
    when every half the caller asked for ran. ranked follows the result-envelope
    contract: False when the results carry no relevance signal.
    """

    results: list[dict]
    ranked: bool
    degraded: str | None


class SearchUnavailable(Exception):  # noqa: N818 - names the condition, like FileNotFoundError
    """Neither half of a search could run, so there is no answer, not an empty one."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__(f"no search could run ({', '.join(reasons)})")


def search_sessions(
    conn: sqlite3.Connection,
    query: str,
    fts_level: str | None,
    max_results: int = 5,
    scope: ScopeFilter = EMPTY_SCOPE,
    keyword_only: bool = False,
) -> SearchResult:
    """Search for sessions.

    ranked=True when a relevance signal exists: RRF fusion (chunk-KNN + FTS), or
    the fts5/BM25 keyword rung on the degraded path. ranked=False on the LIKE rung
    (unranked, recency order) and — as a deferred gap (issue #35) — the fts4
    rung, which is recency-ordered rather than matchinfo-ranked in this landing.
    Unless keyword_only, results are fused from chunk-KNN and FTS via Reciprocal
    Rank Fusion; when vector search can't run or fails, the keyword path answers
    alone and degraded says why.
    """

    terms = query.split()
    if not terms:
        return SearchResult([], False, None)

    cursor = conn.cursor()
    # Chunk overfetch: after best-chunk-per-branch rollup many chunks collapse to
    # fewer branches, so fetch more to ensure max_results distinct sessions remain.
    chunk_top_k = max(max_results * OVERFETCH_MULTIPLIER * CHUNK_COLLAPSE_FACTOR, OVERFETCH_FLOOR)
    # FTS overfetch: no rollup, standard window
    fts_top_k = max(max_results * OVERFETCH_MULTIPLIER, OVERFETCH_FLOOR)

    degraded: str | None = None
    if not keyword_only:
        query_vec, degraded = embed_query(conn, query)
        if query_vec is not None:
            try:
                chunk_results = get_vec_chunk_ids(cursor, query_vec, chunk_top_k, scope=scope)
            except sqlite3.Error:
                log.exception("chunk KNN failed; session search falls back to keywords")
                degraded = KNN_ERROR
            else:
                return fused_session_search(cursor, query, fts_level, max_results, scope, fts_top_k, chunk_results)

    # Keyword-only path. The fts5 rung ranks by BM25 (a relevance signal →
    # ranked:true with scores). The LIKE fallback is unranked by the contract
    # (null scores, recency order). The fts4 rung is recency-ordered with no
    # relevance score in this landing, so it is also surfaced as unranked — a
    # deferred Track A gap (issue #35), not the contract's end state.
    fts_rows = get_fts_branch_ids(cursor, query, fts_level, fts_top_k, scope=scope)
    ranked = fts_level == "fts5" and bool(fts_rows)
    branch_scores = {bid: score for bid, score in fts_rows if score is not None} if ranked else None
    deduped_ids = dedup_by_session(cursor, [bid for bid, _score in fts_rows])
    ordered_ids = deduped_ids[:max_results]
    cards = hydrate_cards(cursor, ordered_ids, branch_scores=branch_scores)
    log.info("Session search for %r returned %d result(s) (vector search off)", query, len(cards))
    return SearchResult(cards, ranked, degraded)


def fused_session_search(
    cursor: sqlite3.Cursor,
    query: str,
    fts_level: str | None,
    max_results: int,
    scope: ScopeFilter,
    fts_top_k: int,
    chunk_results: list[tuple[int, float, int]],
) -> SearchResult:
    """Session cards from RRF over the keyword branch list and the chunk-KNN branch list."""
    fts_ids = [bid for bid, _score in get_fts_branch_ids(cursor, query, fts_level, fts_top_k, scope=scope)]
    vec_branch_ids = [r[0] for r in chunk_results]

    # Only BM25 (fts5) orders the keyword list by relevance; fts4 and LIKE order it by
    # recency, so there it gets no extra weight and its first entry no reserved slot.
    keyword_ranked = fts_level == "fts5"
    fts_weight = FTS_FUSION_WEIGHT if keyword_ranked else 1.0
    # Score-returning fusion — branch_id → rrf_score (higher = better)
    scored_pairs = rrf_scored([fts_ids, vec_branch_ids], weights=[fts_weight, 1.0])
    branch_rrf_scores: dict[int, float] = dict(scored_pairs)
    scored_branch_ids = [bid for bid, _ in scored_pairs]

    deduped_ids = dedup_by_session(cursor, scored_branch_ids)
    if keyword_ranked and fts_ids:
        deduped_ids = keep_in_top(deduped_ids, fts_ids[0], max_results)
    ordered_ids = deduped_ids[:max_results]

    # Observability: log under-fill so chronic collapse is visible
    if len(ordered_ids) < max_results and chunk_results:
        pre_rollup = len(chunk_results)
        post_rollup = len(ordered_ids)
        ratio = pre_rollup / max(post_rollup, 1)
        log.info(
            "search under-fill: %d chunks → %d sessions (collapse ratio %.1f); "
            "consider retrieval tuning if this persists",
            pre_rollup,
            post_rollup,
            ratio,
        )

    # Every ordered id is a dedup-subset of the rrf-scored ids, so each is a
    # key in branch_rrf_scores — direct index yields dict[int, float].
    cards = hydrate_cards(
        cursor,
        ordered_ids,
        branch_scores={bid: branch_rrf_scores[bid] for bid in ordered_ids},
    )
    log.info("Session search for %r returned %d result(s) (vector search on)", query, len(cards))
    return SearchResult(cards, True, None)


def embed_query(conn: sqlite3.Connection, query: str) -> tuple[list[float] | None, str | None]:
    """The query's embedding, or None and the reason vector search can't run."""
    if not model_available():
        return None, NO_MODEL
    if not chunk_vec_queryable(conn):
        return None, NO_VECTOR_TABLE
    try:
        return embed_text(query), None
    except Exception:  # embed_text wraps a third-party model stack (fastembed/onnxruntime)
        log.exception("embedding the search query failed")
        return None, EMBED_FAILED


def keep_in_top(ids: list[int], keep: int, n: int) -> list[int]:
    """ids with `keep` moved up to position n (the last shown slot) if it ranked below it.

    The top keyword match gets this slot because fusion alone can still rank it under
    sessions that appear in both lists (#290). An id absent from ids, such as a branch
    dedup dropped for a better branch of its session, is left alone.
    """
    if keep not in ids or ids.index(keep) < n:
        return ids
    rest = [i for i in ids if i != keep]
    return [*rest[: n - 1], keep, *rest[n - 1 :]]


def search_messages(
    conn: sqlite3.Connection,
    query: str,
    fts_level: str | None,
    max_results: int = 5,
    scope: ScopeFilter = EMPTY_SCOPE,
) -> SearchResult:
    """Search for matched exchanges (Entrypoint B).

    Fuses two exchange-level rankings with no per-session rollup, so several
    exchanges of one session can all appear: BM25 over chunks_fts (fts5 only) and
    chunk-KNN. Either half alone answers when the other can't run, and degraded
    says which one didn't. Raises SearchUnavailable when neither can, so a caller
    never reads "couldn't search" as "no matches". ranked is False only for an
    empty query.
    """
    if not query.split():
        return SearchResult([], False, None)

    cursor = conn.cursor()
    top_k = max(max_results * OVERFETCH_MULTIPLIER, OVERFETCH_FLOOR)
    keyword_hits = get_fts_chunk_ids(cursor, query, top_k, scope=scope) if fts_level == "fts5" else None
    vector_hits, vector_off = exchange_vector_hits(conn, cursor, query, top_k, scope)
    if keyword_hits is None and vector_hits is None:
        raise SearchUnavailable([NO_KEYWORD_INDEX, vector_off or KNN_ERROR])

    scored = fuse_exchange_hits(keyword_hits, vector_hits, max_results)
    snippets = hydrate_snippets(cursor, scored)
    log.info("Message search for %r returned %d snippet(s)", query, len(snippets))
    return SearchResult(snippets, True, NO_KEYWORD_INDEX if keyword_hits is None else vector_off)


def exchange_vector_hits(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    query: str,
    top_k: int,
    scope: ScopeFilter,
) -> tuple[list[tuple[int, float]] | None, str | None]:
    """(chunk_id, score_raw) pairs from chunk-KNN, closest first, or None and why it couldn't run.

    score_raw is 1 - distance (L2-normalized vectors, so higher is better).
    """
    query_vec, reason = embed_query(conn, query)
    if query_vec is None:
        return None, reason
    try:
        raw = execute_chunk_knn(cursor, query_vec, top_k, scope=scope)
    except sqlite3.Error:
        log.exception("chunk KNN failed; message search falls back to keywords")
        return None, KNN_ERROR
    return [(chunk_id, 1.0 - distance) for chunk_id, _branch_id, distance in raw], None


def fuse_exchange_hits(
    keyword_hits: list[tuple[int, float]] | None,
    vector_hits: list[tuple[int, float]] | None,
    max_results: int,
) -> list[tuple[int, float]]:
    """The top max_results (chunk_id, score_raw) pairs from whichever rankings ran.

    With both, RRF with the keyword list weighted FTS_FUSION_WEIGHT and its top match
    kept within max_results, as search_sessions does; score_raw is then the RRF score.
    With one, its own order and score.
    """
    if keyword_hits is None or vector_hits is None:
        return (keyword_hits or vector_hits or [])[:max_results]
    keyword_ids = [chunk_id for chunk_id, _score in keyword_hits]
    vector_ids = [chunk_id for chunk_id, _score in vector_hits]
    rrf = dict(rrf_scored([keyword_ids, vector_ids], weights=[FTS_FUSION_WEIGHT, 1.0]))
    ordered = list(rrf)
    if keyword_ids:
        ordered = keep_in_top(ordered, keyword_ids[0], max_results)
    return [(chunk_id, rrf[chunk_id]) for chunk_id in ordered[:max_results]]


def results_caveat(conn: sqlite3.Connection, degraded: str | None) -> str | None:
    """The caveat line for a search's results: why half of it didn't run, else coverage."""
    return DEGRADED_CAVEATS[degraded] if degraded else compute_caveat(conn)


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
            return DEGRADED_CAVEATS[NO_VECTOR_TABLE]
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
