"""Reciprocal Rank Fusion — pure function, no model dependency."""

# At small top-K its exact value barely matters; 60 is the standard default.
RRF_K = 60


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
