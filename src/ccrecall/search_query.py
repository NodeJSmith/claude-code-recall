"""Keyword (FTS5/FTS4/LIKE) query building for conversation search.

Owns the scope filter clause shared by every search rung (FTS, LIKE, chunk-KNN),
the keyword branch-id lookup that ranks or recency-orders on it, and the BM25
chunk-id lookup over chunks_fts that search-messages fuses with vector search.
"""

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from ccrecall.config import running_session_id
from ccrecall.db import escape_like


@dataclass(frozen=True)
class ScopeFilter:
    """Immutable bag of scope-narrowing parameters shared across search/recent paths.

    ``projects`` accepts any sequence at construction (callers commonly pass a
    ``list[str]``) but is normalized to a tuple in ``__post_init__`` — frozen=True
    only blocks reassigning the field, not mutating a list stored in it.
    ``session_id`` is a prefix to keep; ``exclude_session`` is one whole UUID to drop.
    """

    projects: Sequence[str] | None = None
    session_id: str | None = None
    path: str | None = None
    before: str | None = None
    after: str | None = None
    exclude_session: str | None = None

    def __post_init__(self) -> None:
        if self.projects is not None:
            object.__setattr__(self, "projects", tuple(self.projects))


EMPTY_SCOPE = ScopeFilter()


def session_to_leave_out(running: str | None, *, include_current: bool, session: str | None) -> str | None:
    """The session a search or `recent` drops: the one running it, unless the caller asked for it (#287).

    That session has just discussed whatever is being searched for, so it would outrank the
    past session the caller wants. None when the caller opts back in (--include-current),
    names a session to read (--session), or isn't running inside a session.
    """
    if include_current or session:
        return None
    return running or None


def cli_scope(
    *,
    projects: Sequence[str] | None,
    session: str | None,
    path: str | None,
    before: str | None,
    after: str | None,
    include_current: bool,
) -> ScopeFilter:
    """The scope for a search/search-messages/recent run, leaving out the Claude Code session running it."""
    running = running_session_id()
    return ScopeFilter(
        projects=projects,
        session_id=session,
        path=path,
        before=before,
        after=after,
        exclude_session=session_to_leave_out(running, include_current=include_current, session=session),
    )


def sanitize_fts_term(term: str) -> str:
    """Remove FTS special characters from search term.

    Strips characters that are FTS operators or special syntax:
    quotes, parentheses, asterisks, and FTS keywords.
    Hyphens are replaced with spaces so hyphenated identifiers
    (e.g. 'pytest-mock') match their FTS tokens correctly — the
    unicode61 tokenizer splits on hyphens, so 'pytest-mock' indexes
    as two tokens ('pytest', 'mock'). Stripping hyphens entirely
    would produce 'pytestmock', which matches nothing.
    Leading hyphens (FTS NOT shorthand) become harmless whitespace.
    """
    # Replace hyphens with spaces (handles both identifier separators
    # and leading NOT-operator hyphens)
    sanitized = term.replace("-", " ")
    # Remove remaining FTS operators: quotes, parens, asterisk, caret
    sanitized = re.sub(r'["\(\)*^]', "", sanitized)
    # Remove FTS keywords: NEAR, AND, OR, NOT (case-insensitive)
    sanitized = re.sub(r"\b(NEAR|AND|OR|NOT)\b", "", sanitized, flags=re.IGNORECASE)
    # Collapse whitespace and strip
    return re.sub(r"\s+", " ", sanitized).strip()


def fts_match_expression(query: str) -> str | None:
    """The FTS MATCH expression for a query: each sanitized term quoted, OR-joined.

    None when sanitizing leaves no terms (a query of only FTS operators).
    """
    terms = [term for term in (sanitize_fts_term(t) for t in query.split()) if term]
    if not terms:
        return None
    return " OR ".join(f'"{term}"' for term in terms)


def scope_filter_clause(scope: ScopeFilter) -> tuple[str, list]:
    """Return (sql_fragment, params) for the project/session/path/date WHERE filters.

    The fragment assumes the query's FROM aliases sessions as ``s``, projects
    as ``p``, and branches as ``b``. The fragment leads with a space when
    non-empty; params are ordered projects -> session -> path -> before -> after
    -> exclude_session to match the clause order. Single source of truth for the scope predicates
    shared by the FTS, LIKE, chunk-KNN, and recent-chats queries. before/after
    filter on b.started_at (branch-level) and are assumed already validated by
    dates.validate_date_boundaries — this function does not parse or reformat
    them, only compares them lexicographically.
    """
    clauses: list[str] = []
    params: list = []
    if scope.projects:
        placeholders = ",".join("?" * len(scope.projects))
        clauses.append(f"p.name IN ({placeholders})")
        params.extend(scope.projects)
    if scope.session_id:
        clauses.append("s.uuid LIKE ? ESCAPE '\\'")
        params.append(f"{escape_like(scope.session_id)}%")
    if scope.path:
        clauses.append("s.cwd LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(scope.path)}%")
    if scope.before:
        clauses.append("b.started_at < ?")
        params.append(scope.before)
    if scope.after:
        clauses.append("b.started_at > ?")
        params.append(scope.after)
    if scope.exclude_session:
        clauses.append("s.uuid != ?")
        params.append(scope.exclude_session)
    fragment = "".join(f" AND {clause}" for clause in clauses)
    return fragment, params


def get_fts_branch_ids(
    cursor: sqlite3.Cursor,
    query: str,
    fts_level: str | None,
    top_k: int,
    scope: ScopeFilter = EMPTY_SCOPE,
) -> list[tuple[int, float | None]]:
    """Return ordered (branch_id, score_raw) pairs from FTS or LIKE search.

    score_raw is the negated SQLite bm25 (higher = better) on the fts5 rung — the
    only keyword rung with a relevance signal today. The LIKE fallback has no
    relevance signal (unranked, recency order), so its score_raw is None.
    The fts4 rung also lacks a relevance score in this landing — it is ordered by
    recency, not matchinfo, so its score_raw is None too and the caller surfaces
    it as unranked. Ranking fts4 by matchinfo is a deferred Track A gap (issue
    #35), not the contract's intended end state. Ordered by relevance (fts5) or
    recency (fts4/LIKE) descending. Empty when the query is empty or has no hits.
    """
    terms = query.split()
    if not terms:
        return []

    params: list = []

    if fts_level in ("fts5", "fts4"):
        fts_query = fts_match_expression(query)
        if fts_query is None:
            return []

        # fts5 carries a bm25 relevance score; fts4 has none (recency-ordered).
        score_col = ", bm25(branches_fts)" if fts_level == "fts5" else ", NULL"
        sql = f"""
            SELECT b.id{score_col}
            FROM branches_fts
            JOIN branches b ON branches_fts.rowid = b.id
            JOIN sessions s ON b.session_id = s.id
            JOIN projects p ON s.project_id = p.id
            WHERE b.is_active = 1
              AND branches_fts MATCH ?
        """
        params.append(fts_query)

        scope_sql, scope_params = scope_filter_clause(scope)
        sql += scope_sql
        params.extend(scope_params)

        if fts_level == "fts5":
            sql += " ORDER BY bm25(branches_fts) LIMIT ?"
        else:
            sql += " ORDER BY b.ended_at DESC LIMIT ?"
        params.append(top_k)

    else:
        # LIKE fallback — no relevance signal, recency order, null score.
        like_clauses = " AND ".join("b.aggregated_content LIKE ?" for _ in terms)
        sql = f"""
            SELECT b.id, NULL
            FROM branches b
            JOIN sessions s ON b.session_id = s.id
            JOIN projects p ON s.project_id = p.id
            WHERE b.is_active = 1
              AND {like_clauses}
        """
        params.extend(f"%{term}%" for term in terms)

        scope_sql, scope_params = scope_filter_clause(scope)
        sql += scope_sql
        params.extend(scope_params)

        sql += " ORDER BY b.ended_at DESC LIMIT ?"
        params.append(top_k)

    cursor.execute(sql, params)
    # bm25 is more-negative = better; negate so higher = better. NULL stays None.
    return [(row[0], -row[1] if row[1] is not None else None) for row in cursor.fetchall()]


def get_fts_chunk_ids(
    cursor: sqlite3.Cursor,
    query: str,
    top_k: int,
    scope: ScopeFilter = EMPTY_SCOPE,
) -> list[tuple[int, float]]:
    """Return (chunk_id, score_raw) pairs from chunks_fts, best BM25 match first.

    score_raw is the negated bm25 (higher = better). Only chunks of active branches
    within scope count. The caller checks that the index exists (fts5 only).
    """
    fts_query = fts_match_expression(query)
    if fts_query is None:
        return []
    scope_sql, scope_params = scope_filter_clause(scope)
    rows = cursor.execute(
        f"""
        SELECT ch.id, bm25(chunks_fts)
        FROM chunks_fts
        JOIN chunks ch ON chunks_fts.rowid = ch.id
        JOIN branches b ON ch.branch_id = b.id
        JOIN sessions s ON b.session_id = s.id
        JOIN projects p ON s.project_id = p.id
        WHERE b.is_active = 1
          AND chunks_fts MATCH ?
          {scope_sql}
        ORDER BY bm25(chunks_fts)
        LIMIT ?
        """,
        [fts_query, *scope_params, top_k],
    ).fetchall()
    return [(chunk_id, -bm25) for chunk_id, bm25 in rows]
