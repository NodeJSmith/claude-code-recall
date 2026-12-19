"""Reciprocal Rank Fusion — pure function, no model dependency."""

# At small top-K its exact value barely matters; 60 is the standard default.
RRF_K = 60

# A BM25-ranked keyword list counts this many times the vector list in fusion. With equal
# weights, a result ranked moderately in both lists outscores the top keyword match when
# that match has no vector hit, and dozens of results typically sit in both lists (#290).
# Weights of 3-4 scored best on scripts/recall_bench.py; heavier ones start losing the
# lookups that only the vector side finds.
FTS_FUSION_WEIGHT = 3.0


def rrf_score_dict(
    ranked_lists: list[list[int]], k: int = RRF_K, weights: list[float] | None = None
) -> dict[int, float]:
    """Compute raw RRF scores for all ids, returning a {id: score} mapping.

    Building block for rrf_scored(). Higher score = better ranked. Each list's
    contributions are multiplied by its weight (default 1.0 for every list).
    """
    weights = weights or [1.0] * len(ranked_lists)
    scores: dict[int, float] = {}
    for weight, ranked in zip(weights, ranked_lists, strict=True):
        for rank, id_ in enumerate(ranked):
            scores[id_] = scores.get(id_, 0.0) + weight / (k + rank + 1)
    return scores


def rrf_scored(
    ranked_lists: list[list[int]], k: int = RRF_K, weights: list[float] | None = None
) -> list[tuple[int, float]]:
    """Score-returning (optionally weighted) Reciprocal Rank Fusion over ranked id-lists.

    Returns (id, score) pairs in descending score order, where score is the raw
    fused RRF value (higher is better). This is the card's score_raw.

    The presented score field (normalized to [0,1] within the bounded result set)
    is computed at render time by normalize_scores() in formatting.py — not here.
    """
    scores = rrf_score_dict(ranked_lists, k, weights)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


def fuse_keyword_and_vector(
    keyword_ids: list[int], vector_ids: list[int], *, keyword_ranked: bool
) -> list[tuple[int, float]]:
    """(id, rrf_score) pairs, best first, fusing a keyword id list with a vector id list.

    The one fusion policy for session and exchange search. A keyword list ordered by
    BM25 (keyword_ranked) weighs FTS_FUSION_WEIGHT; one ordered by recency weighs the
    same as the vector list. Callers also keep a ranked list's top keyword match in the
    shown results with keep_in_top.
    """
    weight = FTS_FUSION_WEIGHT if keyword_ranked else 1.0
    return rrf_scored([keyword_ids, vector_ids], weights=[weight, 1.0])


def keep_in_top(ids: list[int], keep: int, n: int) -> list[int]:
    """ids with `keep` moved up to the nth slot (index n - 1) if it ranked below it.

    The top keyword match gets this slot because fusion alone can still rank it under
    results that appear in both lists (#290). An id absent from ids, such as a branch
    dedup dropped for a better branch of its session, is left alone.
    """
    if keep not in ids or ids.index(keep) < n:  # absent, or already among the first n
        return ids
    rest = [i for i in ids if i != keep]
    return [*rest[: n - 1], keep, *rest[n - 1 :]]
