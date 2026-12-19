"""Tests for search_conversations.py and recent_chats.py — search and retrieval."""

import contextlib
import functools
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import sqlite_vec
from conftest import make_vec_conn

from ccrecall import search_vector
from ccrecall.db import get_connection
from ccrecall.db_base import ensure_chunks_fts
from ccrecall.db_vec import (
    upsert_chunk_vec,
    vec_available,
    write_chunk_embedding,
)
from ccrecall.embeddings import EMBEDDING_DIM, EMBEDDING_MODEL, EMBEDDING_VERSION
from ccrecall.formatting import apply_scores, format_snippet_json, format_snippet_markdown
from ccrecall.fusion import FTS_FUSION_WEIGHT, keep_in_top, rrf_scored
from ccrecall.recent_chats import get_recent_sessions
from ccrecall.schema import SCHEMA, SCHEMA_CORE, detect_fts_support
from ccrecall.search_cli import MAX_SEARCH_RESULTS, format_markdown, run, run_messages
from ccrecall.search_conversations import (
    OVERFETCH_FLOOR,
    SearchResult,
    SearchUnavailable,
    compute_caveat,
    fuse_exchange_hits,
    search_messages,
    search_sessions,
)
from ccrecall.search_hydrate import dedup_by_session, hydrate_cards
from ccrecall.search_query import ScopeFilter
from ccrecall.search_vector import execute_chunk_knn, get_vec_chunk_ids


@functools.cache
def _vec_available() -> bool:
    """Memoized sqlite-vec probe for skipif markers — opens one connection, checks, closes it."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        return vec_available(conn)


@pytest.fixture
def search_db():
    """In-memory DB with schema, seeded with searchable sessions."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    conn.commit()

    cursor = conn.cursor()

    # Create two projects
    cursor.execute(
        "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
        ("/home/user/alpha", "-home-user-alpha", "alpha"),
    )
    alpha_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
        ("/home/user/beta", "-home-user-beta", "beta"),
    )
    beta_id = cursor.lastrowid

    # Session 1 in alpha: talks about "pytest fixtures" (base repo)
    cursor.execute(
        "INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)",
        ("sess-alpha-1", alpha_id, "/home/user/alpha"),
    )
    s1_id = cursor.lastrowid
    cursor.execute(
        """
        INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count, aggregated_content)
        VALUES (?, ?, 1, 2, ?)
    """,
        (
            s1_id,
            "leaf-a1",
            "How do pytest fixtures work? They provide reusable test setup.",
        ),
    )
    b1_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (s1_id, "m1", "user", "How do pytest fixtures work?", "2025-01-15T14:00:00Z"),
    )
    m1_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (
            s1_id,
            "m2",
            "assistant",
            "They provide reusable test setup.",
            "2025-01-15T14:01:00Z",
        ),
    )
    m2_id = cursor.lastrowid
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1_id, m1_id))
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1_id, m2_id))

    # Session 2 in alpha: talks about "database migration" (worktree)
    cursor.execute(
        "INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)",
        ("sess-alpha-2", alpha_id, "/home/user/alpha/.claude/worktrees/ui-decomp"),
    )
    s2_id = cursor.lastrowid
    cursor.execute(
        """
        INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count, aggregated_content)
        VALUES (?, ?, 1, 3, ?)
    """,
        (
            s2_id,
            "leaf-a2",
            "How do I migrate the database? Use alembic for schema migrations.",
        ),
    )
    b2_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (s2_id, "m3", "user", "How do I migrate the database?", "2025-01-15T15:00:00Z"),
    )
    m3_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (
            s2_id,
            "m4",
            "assistant",
            "Use alembic for schema migrations.",
            "2025-01-15T15:01:00Z",
        ),
    )
    m4_id = cursor.lastrowid
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b2_id, m3_id))
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b2_id, m4_id))

    # Session 3 in beta: talks about "pytest mocking" (base repo)
    cursor.execute(
        "INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)",
        ("sess-beta-1", beta_id, "/home/user/beta"),
    )
    s3_id = cursor.lastrowid
    cursor.execute(
        """
        INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count, aggregated_content)
        VALUES (?, ?, 1, 2, ?)
    """,
        (
            s3_id,
            "leaf-b1",
            "How do I mock in pytest? Use unittest.mock or pytest-mock.",
        ),
    )
    b3_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (s3_id, "m5", "user", "How do I mock in pytest?", "2025-01-15T16:00:00Z"),
    )
    m5_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (
            s3_id,
            "m6",
            "assistant",
            "Use unittest.mock or pytest-mock.",
            "2025-01-15T16:01:00Z",
        ),
    )
    m6_id = cursor.lastrowid
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b3_id, m5_id))
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b3_id, m6_id))

    conn.commit()
    yield conn
    conn.close()


class TestSearchSessionsFTS:
    """Test search with FTS5 (default on most SQLite builds)."""

    def test_search_returns_matching_sessions(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=10)
        assert len(results) >= 2, "Should match sessions mentioning 'pytest'"
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-1" in uuids
        assert "sess-beta-1" in uuids

    def test_search_database_specific(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(search_db, "database migration", fts_level, max_results=10)
        assert len(results) >= 1
        assert any(r["session_uuid"] == "sess-alpha-2" for r in results)

    def test_empty_query_returns_empty(self, search_db):
        fts_level = detect_fts_support(search_db)
        results, _ranked, _degraded = search_sessions(search_db, "", fts_level)
        assert results == []

    def test_max_results_respected(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=1)
        assert len(results) <= 1

    def test_project_filter(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level, max_results=10, scope=ScopeFilter(projects=["alpha"])
        )
        assert all(r["project"] == "alpha" for r in results), "Should only return alpha project"
        assert len(results) >= 1

    def test_cards_have_no_full_transcript(self, search_db):
        """Track A cards must not include full message lists — summary data only."""
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(search_db, "pytest fixtures", fts_level, max_results=5)
        matching = [r for r in results if r["session_uuid"] == "sess-alpha-1"]
        assert len(matching) == 1
        card = matching[0]
        assert "messages" not in card, "A-path cards must not include a full message list"
        assert "session_uuid" in card
        assert "handle" in card
        assert "exchange_count" in card

    def test_session_filter(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level, max_results=10, scope=ScopeFilter(session_id="sess-alpha-1")
        )
        assert len(results) == 1
        assert results[0]["session_uuid"] == "sess-alpha-1"

    def test_session_filter_prefix_match(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level, max_results=10, scope=ScopeFilter(session_id="sess")
        )
        uuids = {r["session_uuid"] for r in results}
        assert len(results) == 2
        assert "sess-alpha-1" in uuids
        assert "sess-beta-1" in uuids

    def test_session_filter_no_match(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level, max_results=10, scope=ScopeFilter(session_id="nonexistent")
        )
        assert len(results) == 0


class TestKeywordRankedSignal:
    """The keyword (non-fusion) path: fts5/BM25 is ranked; fts4 + LIKE are not.

    Pins the ranked/unranked boundary on the degraded path (no model/vec available): a
    real relevance signal (BM25) → ranked:true with a per-card score_raw; recency
    order (fts4, LIKE) → ranked:false with null scores. Regression guard for the
    bug where every keyword rung was mislabeled ranked:false and discarded BM25.
    """

    def test_fts5_keyword_path_is_ranked_with_scores(self, search_db):
        if detect_fts_support(search_db) != "fts5":
            pytest.skip("requires an fts5 build for bm25 scoring")

        cards, ranked, _degraded = search_sessions(search_db, "pytest", "fts5", max_results=10)
        assert ranked is True
        assert len(cards) >= 2
        assert all(c["score_raw"] is not None for c in cards), "fts5 cards carry a bm25 score_raw"
        # score_raw is higher = better (negated bm25), and cards arrive best-first,
        # so score_raw runs in descending order down the list.
        raws = [c["score_raw"] for c in cards]
        assert raws == sorted(raws, reverse=True)

    def test_fts5_keyword_markdown_omits_unranked_marker(self, search_db):
        if detect_fts_support(search_db) != "fts5":
            pytest.skip("requires an fts5 build for bm25 scoring")

        cards, ranked, _degraded = search_sessions(search_db, "pytest", "fts5", max_results=10)
        md = format_markdown(cards, "pytest", ranked)
        assert "keyword fallback" not in md, "ranked fts5 path must not print the unranked marker"

    def test_fts4_keyword_path_is_unranked(self, search_db):
        # fts4 orders by recency with no bm25 — no relevance score in this landing,
        # so it is surfaced as unranked. matchinfo ranking for fts4 is a deferred
        # Track A gap (issue #35); only the LIKE rung is unranked by contract.
        cards, ranked, _degraded = search_sessions(search_db, "pytest", "fts4", max_results=10)
        assert ranked is False
        assert all(c["score_raw"] is None for c in cards)

    def test_like_keyword_path_is_unranked(self, search_db):
        cards, ranked, _degraded = search_sessions(search_db, "pytest", fts_level=None, max_results=10)
        assert ranked is False
        assert all(c["score_raw"] is None for c in cards)


class TestSearchSessionsLIKE:
    """Test LIKE fallback when FTS is not available."""

    def test_like_search_returns_results(self, search_db):
        results, _ranked, _degraded = search_sessions(search_db, "pytest", fts_level=None, max_results=10)
        assert len(results) >= 2
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-1" in uuids
        assert "sess-beta-1" in uuids

    def test_like_multiple_terms_and_logic(self, search_db):
        # LIKE fallback uses AND between terms — only sess-alpha-1 contains both
        results, _ranked, _degraded = search_sessions(search_db, "pytest fixtures", fts_level=None, max_results=10)
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-1" in uuids  # has both "pytest" and "fixtures"
        assert "sess-alpha-2" not in uuids  # has neither
        assert "sess-beta-1" not in uuids  # has "pytest" but not "fixtures"

    def test_like_project_filter(self, search_db):
        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level=None, max_results=10, scope=ScopeFilter(projects=["beta"])
        )
        assert all(r["project"] == "beta" for r in results)

    def test_like_empty_query(self, search_db):
        results, _ranked, _degraded = search_sessions(search_db, "", fts_level=None)
        assert results == []

    def test_like_max_results(self, search_db):
        results, _ranked, _degraded = search_sessions(search_db, "pytest", fts_level=None, max_results=1)
        assert len(results) <= 1

    def test_like_session_filter(self, search_db):
        results, _ranked, _degraded = search_sessions(
            search_db, "pytest", fts_level=None, max_results=10, scope=ScopeFilter(session_id="sess-beta")
        )
        assert len(results) == 1
        assert results[0]["session_uuid"] == "sess-beta-1"


class TestFtsSearchFindsFilePath:
    """Test that FTS search finds sessions by file path in aggregated_content."""

    @pytest.fixture
    def file_path_db(self):
        """DB with a branch whose aggregated_content includes file paths via __files__ marker."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()

        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/home/user/myproject", "-home-user-myproject", "myproject"),
        )
        proj_id = cursor.lastrowid

        # Session where we edited summarizer.py
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-file-1", proj_id),
        )
        s1_id = cursor.lastrowid

        # aggregated_content includes the __files__ marker with full paths
        agg_content = (
            "How do I fix the summarizer? Let me look at it.\n"
            "__files__\n"
            "/home/user/myproject/src/ccrecall/summarizer.py\n"
            "/home/user/myproject/src/ccrecall/parsing.py"
        )
        cursor.execute(
            """
            INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                  aggregated_content, files_modified)
            VALUES (?, ?, 1, 2, ?, ?)
            """,
            (
                s1_id,
                "leaf-file-1",
                agg_content,
                '["/home/user/myproject/src/ccrecall/summarizer.py", "/home/user/myproject/src/ccrecall/parsing.py"]',
            ),
        )
        b1_id = cursor.lastrowid

        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (
                s1_id,
                "msg-f1",
                "user",
                "How do I fix the summarizer?",
                "2025-01-15T14:00:00Z",
            ),
        )
        m1_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (
                s1_id,
                "msg-f2",
                "assistant",
                "Let me look at it.",
                "2025-01-15T14:01:00Z",
            ),
        )
        m2_id = cursor.lastrowid
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1_id, m1_id))
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1_id, m2_id))

        conn.commit()
        yield conn
        conn.close()

    def test_fts_search_finds_file_path(self, file_path_db):
        """Insert a branch with files_modified containing a path; search for filename finds it."""
        fts_level = detect_fts_support(file_path_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        # Search for the filename — should match via aggregated_content's __files__ section
        results, _ranked, _degraded = search_sessions(file_path_db, "summarizer", fts_level, max_results=10)
        uuids = {r["session_uuid"] for r in results}
        assert "sess-file-1" in uuids, "FTS search for 'summarizer' should find the session that edited summarizer.py"

    def test_like_search_finds_file_path(self, file_path_db):
        """LIKE fallback also finds sessions by filename in aggregated_content."""
        results, _ranked, _degraded = search_sessions(file_path_db, "summarizer", fts_level=None, max_results=10)
        uuids = {r["session_uuid"] for r in results}
        assert "sess-file-1" in uuids, "LIKE search for 'summarizer' should find the session that edited summarizer.py"


class TestRecentChatsSessionFilter:
    """Test --session filter on get_recent_sessions."""

    def test_session_filter_exact(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(session_id="sess-alpha-1"))
        assert len(results) == 1
        assert results[0]["uuid"] == "sess-alpha-1"

    def test_session_filter_prefix(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(session_id="sess-alpha"))
        assert len(results) == 2
        uuids = {r["uuid"] for r in results}
        assert uuids == {"sess-alpha-1", "sess-alpha-2"}

    def test_session_filter_no_match(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(session_id="nonexistent"))
        assert len(results) == 0

    def test_session_filter_short_prefix(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(session_id="sess"))
        assert len(results) == 3


class TestPathFilter:
    """Test --path filter on both get_recent_sessions and search_sessions."""

    def test_recent_path_worktree_name(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(path="ui-decomp"))
        assert len(results) == 1
        assert results[0]["uuid"] == "sess-alpha-2"

    def test_recent_path_no_match(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(path="nonexistent-worktree"))
        assert len(results) == 0

    def test_recent_path_substring_matches_base_and_worktrees(self, search_db):
        """Substring match on a repo path includes worktrees under it."""
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(path="/home/user/alpha"))
        assert len(results) == 2
        uuids = {r["uuid"] for r in results}
        assert uuids == {"sess-alpha-1", "sess-alpha-2"}

    def test_recent_path_combined_with_project(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(projects=["alpha"], path="ui-decomp"))
        assert len(results) == 1
        assert results[0]["uuid"] == "sess-alpha-2"

    def test_recent_path_project_mismatch(self, search_db):
        results = get_recent_sessions(search_db, n=10, scope=ScopeFilter(projects=["beta"], path="ui-decomp"))
        assert len(results) == 0

    def test_search_path_fts(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        results, _ranked, _degraded = search_sessions(
            search_db, "database", fts_level, max_results=10, scope=ScopeFilter(path="ui-decomp")
        )
        assert len(results) == 1
        assert results[0]["session_uuid"] == "sess-alpha-2"

    def test_search_path_like_fallback(self, search_db):
        results, _ranked, _degraded = search_sessions(
            search_db, "database", fts_level=None, max_results=10, scope=ScopeFilter(path="ui-decomp")
        )
        assert len(results) == 1
        assert results[0]["session_uuid"] == "sess-alpha-2"

    def test_search_path_narrows_results(self, search_db):
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        all_pytest, _r1, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=10)
        with_path, _r2, _degraded = search_sessions(
            search_db, "pytest", fts_level, max_results=10, scope=ScopeFilter(path="/home/user/beta")
        )
        assert len(with_path) < len(all_pytest)
        assert all(r["session_uuid"] == "sess-beta-1" for r in with_path)


# Helpers shared by new vec/fusion tests


def _seed_branch(
    conn: sqlite3.Connection,
    uuid: str,
    content: str,
    summary: str,
    *,
    project: str = "proj",
    cwd: str | None = None,
    branch_is_active: int = 1,
    started_at: str | None = None,
) -> tuple[int, int]:
    """Seed one searchable branch with the metadata knobs used by search filters."""
    cursor = conn.cursor()
    project_path = f"/home/user/{project}"
    project_key = f"-home-user-{project}"
    cursor.execute(
        "INSERT OR IGNORE INTO projects (path, key, name) VALUES (?, ?, ?)",
        (project_path, project_key, project),
    )
    cursor.execute("SELECT id FROM projects WHERE key = ?", (project_key,))
    proj_id = cursor.fetchone()[0]
    cursor.execute(
        "INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)",
        (uuid, proj_id, cwd or project_path),
    )
    sess_id = cursor.lastrowid
    cursor.execute(
        """
        INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                               aggregated_content, context_summary,
                               embedding_version, embedding_model, started_at, ended_at)
        VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
        """,
        (
            sess_id,
            f"leaf-{uuid}",
            branch_is_active,
            content,
            summary,
            EMBEDDING_VERSION,
            EMBEDDING_MODEL,
            started_at,
            started_at,
        ),
    )
    branch_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (sess_id, f"m-{uuid}", "user", content, "2025-01-01T00:00:00Z"),
    )
    msg_id = cursor.lastrowid
    cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (branch_id, msg_id))
    conn.commit()
    return sess_id, branch_id


# degrade to keyword when model/extension unavailable


class TestDegradation:
    """search_sessions must not raise and must return FTS results when vec/model unavailable."""

    def test_no_model_returns_fts_results(self, search_db):
        """model_available() == False → keyword path, no raise."""
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        with patch("ccrecall.search_conversations.model_available", return_value=False):
            results, ranked, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=10)
        assert len(results) >= 2
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-1" in uuids
        assert "sess-beta-1" in uuids
        # The BM25 signal survives the degrade: fts5 keyword rung is ranked; fts4 is not.
        assert ranked == (fts_level == "fts5")

    def test_attribute_error_on_extension_does_not_raise(self, search_db):
        """AttributeError from extension load → keyword path, no raise."""
        fts_level = detect_fts_support(search_db)

        def _raise(*_a, **_kw):
            raise AttributeError("no load_extension")

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", side_effect=_raise),
        ):
            results, ranked, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=10)

        # Should return results via keyword fallback, not raise
        assert isinstance(results, list)
        assert ranked == (fts_level == "fts5")

    def test_missing_model_path_does_not_raise(self, search_db):
        """model_available() is False (model unavailable) → keyword path."""
        fts_level = detect_fts_support(search_db)

        with patch("ccrecall.search_conversations.model_available", return_value=False):
            results, _ranked, _degraded = search_sessions(search_db, "database", fts_level, max_results=10)

        assert isinstance(results, list)
        # Should still return keyword results
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-2" in uuids

    def test_keyword_only_flag_skips_embed(self, search_db):
        """--keyword-only skips embed_text entirely."""
        fts_level = detect_fts_support(search_db)
        called = []

        def _should_not_be_called(text):
            called.append(text)
            return [0.0] * EMBEDDING_DIM

        with patch(
            "ccrecall.search_conversations.embed_text",
            side_effect=_should_not_be_called,
        ):
            results, _ranked, _degraded = search_sessions(
                search_db, "pytest", fts_level, max_results=10, keyword_only=True
            )

        assert called == [], "embed_text must not be called with keyword_only=True"
        assert len(results) >= 2

    def test_vec_table_missing_falls_back(self, search_db):
        """model_available=True but chunk_vec absent → chunk_vec_queryable returns False → keyword results."""
        fts_level = detect_fts_support(search_db)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        # search_db has no chunk_vec table (no extension loaded).
        # search_sessions probes chunk_vec_queryable before embedding — returns False
        # — and falls back to the keyword path without calling embed_text.
        with patch("ccrecall.search_conversations.model_available", return_value=True):
            results, ranked, _degraded = search_sessions(search_db, "database", fts_level, max_results=10)

        assert isinstance(results, list)
        assert len(results) >= 1
        uuids = {r["session_uuid"] for r in results}
        assert "sess-alpha-2" in uuids
        assert ranked == (fts_level == "fts5")


# stale-version chunk rows excluded from vector candidates


def _seed_branch_with_chunk(
    conn: sqlite3.Connection,
    uuid: str,
    content: str,
    summary: str,
    *,
    embed_vec: list[float] | None = None,
    project: str = "proj",
    cwd: str | None = None,
    branch_is_active: int = 1,
    started_at: str | None = None,
    chunk_embedding_version: int = EMBEDDING_VERSION,
    chunk_embedding_model: str = EMBEDDING_MODEL,
) -> tuple[int, int, int]:
    """Seed a searchable branch plus one optional vector-backed chunk.

    Inserts the chunk into chunk_vec only if embed_vec is provided.
    Chunk embedding_version / embedding_model are set per the parameters so
    stale vs current chunks can be distinguished.
    """
    sess_id, branch_id = _seed_branch(
        conn,
        uuid,
        content,
        summary,
        project=project,
        cwd=cwd,
        branch_is_active=branch_is_active,
        started_at=started_at,
    )
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO chunks (branch_id, exchange_index, content_hash,
                            user_text, embedding_version, embedding_model)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (branch_id, 0, f"hash-{uuid}", content, chunk_embedding_version, chunk_embedding_model),
    )
    chunk_id = cursor.lastrowid
    if embed_vec is not None:
        cursor.execute(
            "INSERT INTO chunk_vec(chunk_id, embedding) VALUES (?, ?)",
            (chunk_id, sqlite_vec.serialize_float32(embed_vec)),
        )
    conn.commit()
    return sess_id, branch_id, chunk_id


def _seed_retry_candidate(
    conn: sqlite3.Connection,
    *,
    uuid: str,
    content: str,
    embed_vec: list[float],
    project: str = "proj",
    cwd: str | None = None,
    branch_is_active: int = 1,
    started_at: str = "2025-01-01T00:00:00Z",
    chunk_embedding_version: int = EMBEDDING_VERSION,
    chunk_embedding_model: str = EMBEDDING_MODEL,
) -> tuple[int, int, int]:
    """Seed one chunk candidate for adaptive-KNN tests."""
    return _seed_branch_with_chunk(
        conn,
        uuid,
        content,
        content,
        embed_vec=embed_vec,
        project=project,
        cwd=cwd,
        branch_is_active=branch_is_active,
        started_at=started_at,
        chunk_embedding_version=chunk_embedding_version,
        chunk_embedding_model=chunk_embedding_model,
    )


class _CursorProxy:
    """Cursor wrapper that can observe or fail selected execute calls."""

    def __init__(self, cursor: sqlite3.Cursor, *, fail_predicate=None, exception=None):
        self._cursor = cursor
        self.executed_sql: list[str] = []
        self.executed_params: list[tuple] = []
        self._fail_predicate = fail_predicate
        self._exception = exception

    def execute(self, sql, params=()):
        self.executed_sql.append(sql)
        self.executed_params.append(tuple(params))
        if self._fail_predicate is not None and self._fail_predicate(sql):
            raise self._exception
        return self._cursor.execute(sql, params)


class TestStaleVersionExclusion:
    """Chunks with old embedding_version must not appear via the chunk-KNN path."""

    @pytest.fixture
    def vec_conn(self):
        conn = make_vec_conn()
        yield conn
        conn.close()

    @pytest.fixture
    def stale_db(self, vec_conn):
        """DB with one current-version chunk and one stale-version chunk, both in chunk_vec."""
        fake_vec = [0.1] * EMBEDDING_DIM
        # Current-version chunk
        _sess_curr, current_branch_id, _current_chunk_id = _seed_branch_with_chunk(
            vec_conn,
            "sess-current",
            "current version text",
            "current summary",
            embed_vec=fake_vec,
            chunk_embedding_version=EMBEDDING_VERSION,
        )
        # Stale-version chunk: same vector but old embedding_version on the chunk row
        _sess_stale, stale_branch_id, _stale_chunk_id = _seed_branch_with_chunk(
            vec_conn,
            "sess-stale",
            "stale text",
            "stale summary",
            embed_vec=fake_vec,
            chunk_embedding_version=EMBEDDING_VERSION - 1,  # stale
        )
        return vec_conn, current_branch_id, stale_branch_id

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_stale_chunk_excluded_from_vec_candidates(self, stale_db):
        """get_vec_chunk_ids must not return branches whose chunks are at a stale version."""
        conn, current_id, stale_id = stale_db
        cursor = conn.cursor()
        fake_vec = [0.1] * EMBEDDING_DIM
        results = get_vec_chunk_ids(cursor, fake_vec, top_k=10)
        branch_ids = [r[0] for r in results]
        assert stale_id not in branch_ids, "Stale-version chunk must not appear in chunk-KNN candidates"
        assert current_id in branch_ids, "Current-version chunk must appear in chunk-KNN candidates"

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_stale_branch_reachable_via_fts_not_vec(self, stale_db):
        """Integration: stale chunk session appears in FTS results but NOT in chunk-KNN candidates.

        The stale branch's aggregated_content contains "stale text", so a keyword
        search for "stale" must surface it via FTS. However, get_vec_chunk_ids
        must exclude it because its chunk.embedding_version != EMBEDDING_VERSION.
        """
        conn, _current_id, stale_id = stale_db
        fts_level = detect_fts_support(conn)

        # Confirm chunk-KNN path excludes stale branch
        cursor = conn.cursor()
        fake_vec = [0.1] * EMBEDDING_DIM
        results = get_vec_chunk_ids(cursor, fake_vec, top_k=10)
        branch_ids = [r[0] for r in results]
        assert stale_id not in branch_ids, "Stale-version chunk must not appear in chunk-KNN candidates"

        # Confirm keyword path (FTS or LIKE) does surface the stale session
        with patch("ccrecall.search_conversations.model_available", return_value=False):
            results_kw, _ranked, _degraded = search_sessions(
                conn, "stale", fts_level, max_results=10, keyword_only=True
            )
        uuids = {r["session_uuid"] for r in results_kw}
        assert "sess-stale" in uuids, "Stale session must still be reachable via keyword/FTS search"


class TestAdaptiveChunkKnn:
    """Adaptive retry, lazy count, and narrow-error coverage for execute_chunk_knn."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_current_active_chunk(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        near_vec = query_vec
        far_vec = [0.0] * EMBEDDING_DIM
        far_vec[0] = 1.0

        _seed_retry_candidate(
            conn,
            uuid="sess-near-stale",
            content="near stale chunk",
            embed_vec=near_vec,
            chunk_embedding_version=EMBEDDING_VERSION - 1,
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-near-wrong-model",
            content="near wrong model chunk",
            embed_vec=near_vec,
            chunk_embedding_model="wrong-model",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-near-inactive",
            content="near inactive chunk",
            embed_vec=near_vec,
            branch_is_active=0,
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-far-valid",
            content="far valid chunk",
            embed_vec=far_vec,
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1)

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_unfiltered_filled_query_skips_count_queries(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        _seed_retry_candidate(
            conn,
            uuid="sess-filled",
            content="filled path chunk",
            embed_vec=query_vec,
        )
        cursor = _CursorProxy(conn.cursor())

        results = execute_chunk_knn(cursor, query_vec, top_k=1)

        assert len(results) == 1
        assert not any("COUNT(*)" in sql for sql in cursor.executed_sql)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_count_query_sqlite_error_propagates(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        _seed_retry_candidate(
            conn,
            uuid="sess-underfill-stale",
            content="underfill stale chunk",
            embed_vec=query_vec,
            chunk_embedding_version=EMBEDDING_VERSION - 1,
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-underfill-valid",
            content="underfill valid chunk",
            embed_vec=[1.0] + [0.0] * (EMBEDDING_DIM - 1),
        )
        cursor = _CursorProxy(
            conn.cursor(),
            fail_predicate=lambda sql: "COUNT(*)" in sql,
            exception=sqlite3.OperationalError("count failed"),
        )

        with pytest.raises(sqlite3.OperationalError, match="count failed"):
            execute_chunk_knn(cursor, query_vec, top_k=1)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_relational_filter_sqlite_error_propagates(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        _seed_retry_candidate(
            conn,
            uuid="sess-filter",
            content="filter path chunk",
            embed_vec=query_vec,
        )
        cursor = _CursorProxy(
            conn.cursor(),
            fail_predicate=lambda sql: "FROM chunks ch" in sql and "WHERE ch.id IN" in sql,
            exception=sqlite3.OperationalError("filter failed"),
        )

        with pytest.raises(sqlite3.OperationalError, match="filter failed"):
            execute_chunk_knn(cursor, query_vec, top_k=1)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_count_query_non_db_error_propagates(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        _seed_retry_candidate(
            conn,
            uuid="sess-bug-stale",
            content="bug stale chunk",
            embed_vec=query_vec,
            chunk_embedding_version=EMBEDDING_VERSION - 1,
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-bug-valid",
            content="bug valid chunk",
            embed_vec=[1.0] + [0.0] * (EMBEDDING_DIM - 1),
        )
        cursor = _CursorProxy(
            conn.cursor(),
            fail_predicate=lambda sql: "COUNT(*)" in sql,
            exception=RuntimeError("real bug"),
        )

        with pytest.raises(RuntimeError):
            execute_chunk_knn(cursor, query_vec, top_k=1)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_window_stops_at_sqlite_vec_k_limit(self):
        """Growth past sqlite-vec's k limit (4096) must not error and drop every vector hit (#288).

        3001 ineligible chunks sit nearer the query than the one eligible chunk and 1200 more sit
        farther, so the window must grow past 1100, and the next step (4 x 1100, clamped to the
        4202-vector corpus) exceeds the 4096 limit. The counts are tied to SQLITE_VEC_MAX_K and
        KNN_RETRY_MULTIPLIER by that arithmetic.
        """
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        far_vec = [-x for x in query_vec]
        _session_id, stale_branch_id, _chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-stale-crowd",
            content="stale crowd",
            embed_vec=query_vec,
            chunk_embedding_version=EMBEDDING_VERSION - 1,
        )
        for index in range(1, 4201):
            vec = query_vec if index <= 3000 else far_vec
            chunk_id = conn.execute(
                "INSERT INTO chunks (branch_id, exchange_index, content_hash, embedding_version, embedding_model)"
                " VALUES (?, ?, ?, ?, ?)",
                (stale_branch_id, index, f"hash-{index}", EMBEDDING_VERSION - 1, EMBEDDING_MODEL),
            ).lastrowid
            conn.execute(
                "INSERT INTO chunk_vec(chunk_id, embedding) VALUES (?, ?)",
                (chunk_id, sqlite_vec.serialize_float32(vec)),
            )
        conn.commit()
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-mid-valid",
            content="mid valid chunk",
            embed_vec=[1.0] + [0.0] * (EMBEDDING_DIM - 1),
        )
        cursor = _CursorProxy(conn.cursor())

        results = execute_chunk_knn(cursor, query_vec, top_k=1100)

        assert [r[:2] for r in results] == [(valid_chunk_id, valid_branch_id)]
        executed = zip(cursor.executed_sql, cursor.executed_params, strict=True)
        knn_ks = [params[1] for sql, params in executed if "MATCH" in sql]
        assert max(knn_ks) <= search_vector.SQLITE_VEC_MAX_K
        assert search_vector.SQLITE_VEC_MAX_K in knn_ks, "the corpus no longer drives the window to the cap"
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_filter_chunk_knn_rows_batches_large_candidate_sets(self, monkeypatch):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        knn_rows = []
        for idx in range(7):
            _session_id, _branch_id, chunk_id = _seed_retry_candidate(
                conn,
                uuid=f"sess-batched-filter-{idx}",
                content=f"batched filter candidate {idx}",
                embed_vec=query_vec,
            )
            knn_rows.append((chunk_id, float(idx)))
        cursor = _CursorProxy(conn.cursor())
        monkeypatch.setattr(search_vector, "MAX_SQL_BOUND_PARAMS", 5)
        monkeypatch.setattr(search_vector, "FILTER_CHUNK_ID_BATCH_SIZE", 10)

        results = search_vector._filter_chunk_knn_rows(
            cursor,
            knn_rows,
            ScopeFilter(projects=["proj"]),
        )

        filter_param_lengths = [
            len(params)
            for sql, params in zip(cursor.executed_sql, cursor.executed_params, strict=True)
            if "FROM chunks ch" in sql and "WHERE ch.id IN" in sql
        ]
        assert filter_param_lengths == [5, 5, 5, 4]
        assert [row[0] for row in results] == [row[0] for row in knn_rows]
        assert [row[2] for row in results] == [row[1] for row in knn_rows]
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_filter_chunk_knn_rows_returns_empty_when_scope_params_exhaust_budget(self, monkeypatch):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        _session_id, _branch_id, chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-exhausted-filter-budget",
            content="exhausted filter budget candidate",
            embed_vec=query_vec,
        )
        cursor = _CursorProxy(conn.cursor())
        monkeypatch.setattr(search_vector, "MAX_SQL_BOUND_PARAMS", 2)

        results = search_vector._filter_chunk_knn_rows(
            cursor,
            [(chunk_id, 0.0)],
            ScopeFilter(projects=["proj"]),
        )

        assert results == []
        assert not any("FROM chunks ch" in sql and "WHERE ch.id IN" in sql for sql in cursor.executed_sql)
        conn.close()


def _scope_retry_vectors() -> tuple[list[float], list[float], list[float], list[float]]:
    """Return query/near/mid/far vectors with deterministic distance ordering."""
    query_vec = [0.0] * EMBEDDING_DIM
    query_vec[0] = 1.0

    near_vec = query_vec.copy()

    mid_vec = [0.0] * EMBEDDING_DIM
    mid_vec[0] = 0.8
    mid_vec[1] = 0.6

    far_vec = [0.0] * EMBEDDING_DIM
    far_vec[1] = 1.0

    return query_vec, near_vec, mid_vec, far_vec


class TestAdaptiveChunkKnnScopes:
    """Scoped vector regressions recover farther in-scope rows beyond the initial KNN window."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_project_scoped_chunk(self):
        conn = make_vec_conn()
        query_vec, near_vec, mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="sess-project-near",
            content="near broader-match confuser",
            embed_vec=near_vec,
            project="alpha-tools",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-project-stale",
            content="stale matching project",
            embed_vec=mid_vec,
            project="alpha",
            chunk_embedding_version=EMBEDDING_VERSION - 1,
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-project-wrong-model",
            content="wrong-model matching project",
            embed_vec=mid_vec,
            project="alpha",
            chunk_embedding_model="wrong-model",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-project-inactive",
            content="inactive matching project",
            embed_vec=mid_vec,
            project="alpha",
            branch_is_active=0,
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-project-far",
            content="far matching project",
            embed_vec=far_vec,
            project="alpha",
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1, scope=ScopeFilter(projects=["alpha"]))

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_session_prefix_chunk_with_escaped_like(self):
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="sessA100literal-confuser",
            content="near unescaped-like confuser",
            embed_vec=near_vec,
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess_100%farther",
            content="far matching session prefix",
            embed_vec=far_vec,
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1, scope=ScopeFilter(session_id="sess_100%"))

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_path_substring_chunk_with_escaped_like(self):
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="sess-path-near",
            content="near unescaped-like path confuser",
            embed_vec=near_vec,
            cwd="/home/user/worktrees/featureXbranch/repo",
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-path-far",
            content="far matching path",
            embed_vec=far_vec,
            cwd="/home/user/worktrees/feature_%/repo",
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1, scope=ScopeFilter(path="feature_%"))

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_before_filtered_chunk(self):
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="sess-before-near",
            content="near later branch",
            embed_vec=near_vec,
            started_at="2025-06-01T10:00:00Z",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-before-boundary",
            content="boundary branch should be excluded",
            embed_vec=near_vec,
            started_at="2025-03-01",
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-before-far",
            content="far earlier branch",
            embed_vec=far_vec,
            started_at="2025-01-01T10:00:00Z",
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1, scope=ScopeFilter(before="2025-03-01"))

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_after_filtered_chunk(self):
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="sess-after-near",
            content="near earlier branch",
            embed_vec=near_vec,
            started_at="2025-01-01T10:00:00Z",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-after-boundary",
            content="boundary branch should be excluded",
            embed_vec=near_vec,
            started_at="2025-03-01",
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-after-far",
            content="far later branch",
            embed_vec=far_vec,
            started_at="2025-06-01T10:00:00Z",
        )

        results = execute_chunk_knn(conn.cursor(), query_vec, top_k=1, scope=ScopeFilter(after="2025-03-01"))

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_retry_recovers_farther_combined_session_prefix_and_before_chunk(self):
        conn = make_vec_conn()
        query_vec, near_vec, mid_vec, far_vec = _scope_retry_vectors()

        _seed_retry_candidate(
            conn,
            uuid="other-prefix-near",
            content="near matching date only",
            embed_vec=near_vec,
            started_at="2025-01-01T10:00:00Z",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess_combo%near",
            content="mid matching prefix only",
            embed_vec=mid_vec,
            started_at="2025-06-01T10:00:00Z",
        )
        _session_id, valid_branch_id, valid_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess_combo%far",
            content="far matching prefix and date",
            embed_vec=far_vec,
            started_at="2025-01-01T10:00:00Z",
        )

        results = execute_chunk_knn(
            conn.cursor(),
            query_vec,
            top_k=1,
            scope=ScopeFilter(session_id="sess_combo%", before="2025-03-01"),
        )

        assert len(results) == 1
        assert results[0][:2] == (valid_chunk_id, valid_branch_id)
        conn.close()


class TestSearchSessionsFusionScopeRetry:
    """Track A regression: scoped vector hits still surface through fusion into cards."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_search_sessions_returns_scoped_card_beyond_initial_chunk_window(self):
        conn = make_vec_conn()
        fts_level = detect_fts_support(conn)
        if fts_level not in ("fts5", "fts4"):
            pytest.skip("FTS not available")

        query = "fusion retry target"
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()

        for idx in range(32):
            _seed_retry_candidate(
                conn,
                uuid=f"sess-fusion-confuser-{idx}",
                content=f"{query} outside requested project {idx}",
                embed_vec=near_vec,
                project="beta",
                cwd="/home/user/beta",
            )

        _target_session_id, target_branch_id, _target_chunk_id = _seed_retry_candidate(
            conn,
            uuid="sess-fusion-target",
            content=f"{query} inside requested project",
            embed_vec=far_vec,
            project="alpha",
            cwd="/home/user/alpha",
        )

        cursor = conn.cursor()
        initial_vec_branch_ids = [
            branch_id for branch_id, _distance, _chunk_id in get_vec_chunk_ids(cursor, query_vec, top_k=32)
        ]
        assert target_branch_id not in initial_vec_branch_ids

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
            patch("ccrecall.fusion.rrf_scored", wraps=rrf_scored) as fusion_mock,
        ):
            results, ranked, _degraded = search_sessions(
                conn, query, fts_level, max_results=1, scope=ScopeFilter(projects=["alpha"])
            )

        fusion_inputs = fusion_mock.call_args.args[0]
        assert target_branch_id in fusion_inputs[0]
        assert target_branch_id in fusion_inputs[1]
        assert ranked is True
        assert len(results) == 1
        assert results[0]["session_uuid"] == "sess-fusion-target"
        assert set(results[0]) == {
            "session_uuid",
            "handle",
            "project",
            "git_branch",
            "started_at",
            "ended_at",
            "topic",
            "exchange_count",
            "files_modified",
            "commits",
            "tool_counts",
            "score_raw",
        }
        assert results[0]["project"] == "alpha"
        assert results[0]["handle"] == "sess-fus"
        assert results[0]["score_raw"] is not None
        conn.close()


class TestFusionKeywordWeight:
    """The top keyword match isn't buried by sessions that sit deep in the keyword list (#290)."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_top_keyword_hit_outranks_vector_hits_deep_in_the_keyword_list(self):
        """30 sessions rank 1-30 by vector and 40-69 by keyword; the target is keyword #1 only.

        With equal list weights each of the 30 scores 1/(60+v) + 1/(60+r) > 1/61, burying the
        target at #31. Weighting the keyword list keeps an exact keyword hit on top.
        """
        conn = make_vec_conn()
        fts_level = detect_fts_support(conn)
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()
        _sid, target_branch_id, _cid = _seed_retry_candidate(
            conn, uuid="sess-keyword-target", content="exact phrase", embed_vec=far_vec
        )
        vector_hits = [
            _seed_retry_candidate(conn, uuid=f"sess-vector-{idx}", content="related", embed_vec=near_vec)
            for idx in range(30)
        ]
        fts_rows = [(target_branch_id, -10.0)]
        fts_rows += [(-idx, -5.0) for idx in range(1, 39)]  # keyword ranks 2-39: ids with no session
        fts_rows += [(branch_id, -1.0) for _sid, branch_id, _cid in vector_hits]
        vec_rows = [(branch_id, 0.1, chunk_id) for _sid, branch_id, chunk_id in vector_hits]

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
            patch("ccrecall.search_conversations.get_fts_branch_ids", return_value=fts_rows),
            patch("ccrecall.search_conversations.get_vec_chunk_ids", return_value=vec_rows),
        ):
            results, ranked, _degraded = search_sessions(conn, "exact phrase", fts_level, max_results=5)

        assert ranked is True
        assert results[0]["session_uuid"] == "sess-keyword-target"
        conn.close()

    def _search_with_lists(self, fts_level, fts_ids, vec_ids, max_results=5):
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, _far_vec = _scope_retry_vectors()
        seeded = {
            name: _seed_retry_candidate(conn, uuid=name, content="anything", embed_vec=near_vec)
            for name in dict.fromkeys([*fts_ids, *vec_ids])
        }
        fts_rows = [(seeded[name][1], -1.0) for name in fts_ids]
        vec_rows = [(seeded[name][1], 0.1, seeded[name][2]) for name in vec_ids]
        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
            patch("ccrecall.search_conversations.get_fts_branch_ids", return_value=fts_rows),
            patch("ccrecall.search_conversations.get_vec_chunk_ids", return_value=vec_rows),
            patch("ccrecall.fusion.rrf_scored", wraps=rrf_scored) as fusion_mock,
        ):
            results, _ranked, _degraded = search_sessions(conn, "anything", fts_level, max_results=max_results)
        conn.close()
        return [r["session_uuid"] for r in results], fusion_mock.call_args.kwargs["weights"]

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_top_keyword_hit_keeps_a_shown_slot_when_fusion_ranks_it_lower(self):
        """Keyword ranks 2-20 that are also vector ranks 1-19 outscore keyword #1 even at 3x.

        The top keyword match still takes the last shown slot rather than falling to #20.
        """
        others = [f"sess-both-{idx:02}" for idx in range(19)]
        uuids, weights = self._search_with_lists("fts5", ["sess-keyword-top", *others], others)

        assert weights == [FTS_FUSION_WEIGHT, 1.0]
        assert uuids == [*others[:4], "sess-keyword-top"]

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_recency_ordered_keyword_list_gets_no_weight_or_slot(self):
        """fts4 orders keyword matches by recency, so its first entry isn't a relevance signal."""
        others = [f"sess-both-{idx:02}" for idx in range(19)]
        uuids, weights = self._search_with_lists("fts4", ["sess-newest", *others], others)

        assert weights == [1.0, 1.0]
        assert "sess-newest" not in uuids


class TestKeepInTop:
    def test_moves_a_low_id_into_the_last_shown_slot(self):
        assert keep_in_top([1, 2, 3, 4, 5, 6, 7], 7, 3) == [1, 2, 7, 3, 4, 5, 6]

    def test_leaves_an_id_already_shown(self):
        assert keep_in_top([1, 2, 3], 2, 3) == [1, 2, 3]

    def test_leaves_ids_without_the_id_alone(self):
        assert keep_in_top([1, 2, 3], 9, 2) == [1, 2, 3]


# session dedup: two branches of one session → one result


class TestSessionDedup:
    """Two branches of the same session in the fused top-K yield exactly one result."""

    def test_dedup_by_session_unit(self):
        """Unit test dedup_by_session: keeps first (highest-ranked) branch per session."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()

        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/p", "-p", "p"),
        )
        proj_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-dup", proj_id),
        )
        sess_id = cursor.lastrowid

        # Two branches in the same session
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active) VALUES (?, ?, 1)",
            (sess_id, "leaf-A"),
        )
        b1 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active) VALUES (?, ?, 1)",
            (sess_id, "leaf-B"),
        )
        b2 = cursor.lastrowid
        conn.commit()

        # b1 ranked first — dedup should keep b1 and drop b2
        result = dedup_by_session(cursor, [b1, b2])
        assert result == [b1], "Should keep only the first branch of the session"

    def test_dedup_by_session_different_sessions(self):
        """Branches from different sessions are both kept."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()

        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/p", "-p", "p"),
        )
        proj_id = cursor.lastrowid

        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-X", proj_id),
        )
        sx = cursor.lastrowid
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-Y", proj_id),
        )
        sy = cursor.lastrowid

        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active) VALUES (?, ?, 1)",
            (sx, "leaf-X"),
        )
        bx = cursor.lastrowid
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active) VALUES (?, ?, 1)",
            (sy, "leaf-Y"),
        )
        by = cursor.lastrowid
        conn.commit()

        result = dedup_by_session(cursor, [bx, by])
        assert result == [bx, by], "Different sessions should both be kept"

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_duplicate_session_via_search(self):
        """Two branches of one session ranked by chunk-KNN fusion → exactly one card returned."""
        conn = make_vec_conn()
        fts_level = detect_fts_support(conn)

        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/home/user/proj", "-home-user-proj", "proj"),
        )
        proj_id = cursor.lastrowid

        cursor.execute(
            "INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)",
            ("sess-multi-branch", proj_id, "/home/user/proj"),
        )
        sess_id = cursor.lastrowid

        # Branch A and Branch B both belong to the same session
        for leaf, content in [
            ("leaf-A", "python async await coroutine"),
            ("leaf-B", "python async await event loop"),
        ]:
            cursor.execute(
                """
                INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                       aggregated_content, context_summary,
                                       embedding_version, embedding_model)
                VALUES (?, ?, 1, 1, ?, ?, ?, ?)
                """,
                (
                    sess_id,
                    leaf,
                    content,
                    f"summary {leaf}",
                    EMBEDDING_VERSION,
                    EMBEDDING_MODEL,
                ),
            )
            bid = cursor.lastrowid
            cursor.execute(
                "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
                (sess_id, f"m-{leaf}", "user", content, "2025-01-01T00:00:00Z"),
            )
            mid = cursor.lastrowid
            cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (bid, mid))

            # Seed chunk_vec for each branch
            cursor.execute(
                """
                INSERT INTO chunks (branch_id, exchange_index, content_hash,
                                    user_text, embedding_version, embedding_model)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (bid, 0, f"hash-{leaf}", content, EMBEDDING_VERSION, EMBEDDING_MODEL),
            )
            chunk_id = cursor.lastrowid
            upsert_chunk_vec(cursor, chunk_id, [0.5] * EMBEDDING_DIM)

        conn.commit()

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch(
                "ccrecall.search_conversations.embed_text",
                return_value=[0.5] * EMBEDDING_DIM,
            ),
        ):
            results, _ranked, _degraded = search_sessions(conn, "async coroutine", fts_level, max_results=10)

        session_uuids = [r["session_uuid"] for r in results]
        assert session_uuids.count("sess-multi-branch") == 1, (
            "Two branches of the same session must yield exactly one card"
        )
        conn.close()


class TestSearchErrorExit:
    """An unexpected error during search exits 1 through emit_error."""

    def test_blank_query_is_a_usage_error(self, tmp_path):
        with pytest.raises(SystemExit) as exc:
            run(query="  ", db=tmp_path / "conv.db")
        assert exc.value.code == 2

    def test_unexpected_exception_exits_with_search_error(self, tmp_path, capsys):
        db_path = tmp_path / "conv.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with (
            patch("ccrecall.search_cli.get_connection", side_effect=ValueError("boom")),
            pytest.raises(SystemExit) as exc,
        ):
            run(query="anything", db=db_path)

        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "search_error" in captured.err
        assert "ccrecall doctor" in captured.err


class TestExceptionNarrowing:
    """The vec/FTS degradation paths catch DB errors only (issue #10): a query
    failure falls back gracefully, but a genuine bug propagates."""

    def test_get_vec_chunk_ids_raises_db_error_for_the_caller_to_degrade(self):
        """A DB error (chunk_vec table missing) reaches the orchestrator, which reports it."""
        conn = sqlite3.connect(":memory:")  # no chunk_vec table → vec query raises sqlite3.Error
        try:
            with pytest.raises(sqlite3.OperationalError):
                get_vec_chunk_ids(conn.cursor(), [0.1, 0.2, 0.3, 0.4], top_k=5)
        finally:
            conn.close()

    def test_get_vec_chunk_ids_propagates_non_db_error(self):
        """A non-DB error (a real bug, e.g. AttributeError) propagates instead of being masked.

        The `except sqlite3.Error` guards only degrade DB-level failures. A non-DB
        exception raised by the KNN execute must surface. `serialize_float32` is a
        pure-Python pack that needs no loaded extension, so a MagicMock cursor whose
        execute raises AttributeError reaches and escapes the guard.
        """
        cursor = MagicMock()
        cursor.execute.side_effect = AttributeError("real bug")
        with pytest.raises(AttributeError):
            get_vec_chunk_ids(cursor, [0.1] * EMBEDDING_DIM, top_k=5)

    def test_detect_fts_support_returns_none_on_db_error(self):
        """A DB error (querying a closed connection) degrades to None, not a crash."""
        conn = sqlite3.connect(":memory:")
        conn.close()  # subsequent execute raises sqlite3.ProgrammingError (a sqlite3.Error)
        assert detect_fts_support(conn) is None


# card field contract


class TestCardFields:
    """hydrate_cards must produce the output contract fields (session_uuid, handle, topic)."""

    def _seed_with_summary(self, conn):
        """Seed a branch with context_summary_json carrying topic."""
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/home/user/cf", "-home-user-cf", "cf"),
        )
        proj_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id, git_branch) VALUES (?, ?, ?)",
            ("cf-sess-uuid", proj_id, "main"),
        )
        sess_id = cursor.lastrowid
        summary_json = json.dumps(
            {
                "version": 1,
                "topic": "Debugging a pytest fixture",
                "first_exchanges": [],
                "last_exchanges": [],
                "metadata": {"exchange_count": 4, "files_modified": ["a.py"], "commits": ["abc123"], "tool_counts": {}},
            }
        )
        cursor.execute(
            """
            INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                   files_modified, commits, aggregated_content,
                                   context_summary_json, embedding_version, embedding_model)
            VALUES (?, ?, 1, 4, ?, ?, ?, ?, ?, ?)
            """,
            (
                sess_id,
                "cf-leaf",
                '["a.py"]',
                '["abc123"]',
                "Debugging a pytest fixture",
                summary_json,
                EMBEDDING_VERSION,
                EMBEDDING_MODEL,
            ),
        )
        branch_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (sess_id, "cf-msg", "user", "Debugging a pytest fixture", "2025-06-01T10:00:00Z"),
        )
        msg_id = cursor.lastrowid
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (branch_id, msg_id))
        conn.commit()
        return branch_id

    def test_card_fields_from_context_summary_json(self):
        """Cards include session_uuid, handle, topic from context_summary_json."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        branch_id = self._seed_with_summary(conn)

        cards = hydrate_cards(conn.cursor(), [branch_id])
        assert len(cards) == 1
        card = cards[0]

        assert card["session_uuid"] == "cf-sess-uuid"
        assert card["handle"] == "cf-sess-"  # first 8 chars of "cf-sess-uuid"
        assert card["topic"] == "Debugging a pytest fixture"
        assert card["exchange_count"] == 4
        assert card["git_branch"] == "main"
        assert card["project"] == "cf"
        assert "a.py" in card["files_modified"]
        assert "abc123" in card["commits"]
        conn.close()

    def test_inactive_branch_not_hydrated(self):
        """hydrate_cards skips branches with is_active = 0."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        branch_id = self._seed_with_summary(conn)
        conn.execute("UPDATE branches SET is_active = 0 WHERE id = ?", (branch_id,))
        conn.commit()

        assert hydrate_cards(conn.cursor(), [branch_id]) == []
        conn.close()

    def test_card_handle_is_first_8_chars_of_uuid(self):
        """handle = session_uuid[:8]."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        branch_id = self._seed_with_summary(conn)

        cards = hydrate_cards(conn.cursor(), [branch_id])
        uuid = cards[0]["session_uuid"]
        assert cards[0]["handle"] == uuid[:8]

    def test_card_graceful_degrade_no_summary_json(self):
        """When context_summary_json is absent, topic is derived from first user message."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        _sess_id, branch_id = _seed_branch(conn, "gr-sess", "What is the deadline?", "")

        cards = hydrate_cards(conn.cursor(), [branch_id])
        assert len(cards) == 1
        card = cards[0]
        assert card["session_uuid"] == "gr-sess"
        # Graceful degrade: topic from first user message
        assert card["topic"] is not None
        assert "deadline" in card["topic"].lower()
        conn.close()

    def test_keyword_only_flag_ranked_by_rung(self, search_db):
        """--keyword-only: the fts5/BM25 rung is ranked; fts4 + LIKE are not."""
        fts_level = detect_fts_support(search_db)
        _results, ranked, _degraded = search_sessions(search_db, "pytest", fts_level, max_results=10, keyword_only=True)
        assert ranked == (fts_level == "fts5")


# chunk-KNN finds middle exchanges


class TestMidSessionRecall:
    """In a session with many exchanges, a query matching exchange 5 finds the session via chunk-KNN."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_mid_session_chunk_found_by_knn(self):
        """Chunk at exchange_index=4 (middle) is the KNN nearest-neighbor → branch appears in results.

        Uses orthogonal dummy vectors so the query vec is unambiguously closest to the
        middle chunk and far from all others. Verifies that get_vec_chunk_ids returns
        the branch via its middle chunk (not only first/last).
        """
        conn = make_vec_conn()
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/home/user/mid", "-home-user-mid", "mid"),
        )
        proj_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-mid", proj_id),
        )
        sess_id = cursor.lastrowid
        cursor.execute(
            """
            INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                   aggregated_content, embedding_version, embedding_model)
            VALUES (?, ?, 1, 10, ?, ?, ?)
            """,
            (sess_id, "leaf-mid", "test mid session content", EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        branch_id = cursor.lastrowid

        # Insert 10 chunks with orthogonal dummy vectors. Only exchange_index=4 has the
        # query-matching vector (all 1s normalized); others have (1, 0, 0, ...) variants.
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM  # uniform unit vector
        for i in range(10):
            vec = [0.0] * EMBEDDING_DIM
            if i == 4:
                vec = query_vec  # middle chunk matches
            else:
                vec[i % EMBEDDING_DIM] = 1.0  # orthogonal to query for other chunks
            cursor.execute(
                """
                INSERT INTO chunks (branch_id, exchange_index, content_hash,
                                    user_text, embedding_version, embedding_model)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (branch_id, i, f"hash-{i}", f"exchange {i}", EMBEDDING_VERSION, EMBEDDING_MODEL),
            )
            chunk_id = cursor.lastrowid
            upsert_chunk_vec(cursor, chunk_id, vec)

        conn.commit()

        results = get_vec_chunk_ids(cursor, query_vec, top_k=5)
        branch_ids = [r[0] for r in results]
        assert branch_id in branch_ids, (
            "branch must appear in chunk-KNN results when the middle exchange matches the query"
        )

        # The matching chunk is exchange_index=4 — verify best-chunk rollup picked the right one
        winning_chunk_id = next(r[2] for r in results if r[0] == branch_id)
        ex_idx = cursor.execute("SELECT exchange_index FROM chunks WHERE id = ?", (winning_chunk_id,)).fetchone()[0]
        assert ex_idx == 4, f"Best chunk must be exchange_index=4 (got {ex_idx})"
        conn.close()


class TestVerboseCardMarkdown:
    """--verbose must thread through format_markdown to expand card files/commits/tools.

    Regression guard: format_markdown previously dropped the verbose flag, so the
    CLI --verbose was a no-op on the markdown card output.
    """

    def _card(self) -> dict:
        return {
            "score_raw": 1.0,
            "project": "cf",
            "git_branch": "main",
            "ended_at": "2025-06-01T10:00:00Z",
            "topic": "Wiring verbose",
            "exchange_count": 4,
            "files_modified": ["a.py", "b.py"],
            "commits": ["abc123"],
            "tool_counts": {"Edit": 3, "Bash": 1},
            "handle": "cf-sess-",
        }

    def test_verbose_expands_card_lists(self):
        md = format_markdown([self._card()], "q", ranked=True, verbose=True)
        assert "Files:" in md
        assert "a.py" in md
        assert "b.py" in md
        assert "Commits: abc123" in md
        assert "Tools:" in md
        assert "Edit: 3" in md

    def test_non_verbose_omits_card_lists(self):
        md = format_markdown([self._card()], "q", ranked=True, verbose=False)
        assert "Files:" not in md
        assert "Commits:" not in md
        assert "Tools:" not in md
        # counts are still summarized in the Status line
        assert "2 files" in md
        assert "1 commits" in md


class TestCappedChunkRetrieval:
    """Retrieval half: a chunk embedded from a head+tail-capped exchange is still
    retrievable via chunk-KNN for a query matching it — the end-to-end complement to the
    cap-produces-a-vector unit test."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_capped_chunk_is_retrievable_by_knn(self):
        """A was_capped=1 chunk (head+tail display text) whose vector matches the query
        is returned by get_vec_chunk_ids, alongside an orthogonal distractor that is not."""
        conn = make_vec_conn()
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO projects (path, key, name) VALUES (?, ?, ?)",
            ("/home/user/cap", "-home-user-cap", "cap"),
        )
        proj_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO sessions (uuid, project_id) VALUES (?, ?)",
            ("sess-cap", proj_id),
        )
        sess_id = cursor.lastrowid
        cursor.execute(
            """
            INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                   aggregated_content, embedding_version, embedding_model)
            VALUES (?, ?, 1, 1, ?, ?, ?)
            """,
            (sess_id, "leaf-cap", "huge pasted file exchange", EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        branch_id = cursor.lastrowid

        # The capped chunk: its embedded text was head+tail-capped, so the
        # stored display text shows the head and tail only. Its vector is the query vector.
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        head_tail_text = "HEAD: opening of the pasted blob …(capped)… TAIL: closing of the pasted blob"
        cursor.execute(
            """
            INSERT INTO chunks (branch_id, exchange_index, content_hash, user_text,
                                cap_tokens, embedding_version, embedding_model)
            VALUES (?, 0, ?, ?, 4096, ?, ?)
            """,
            (branch_id, "hash-capped", head_tail_text, EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        capped_chunk_id = cursor.lastrowid
        upsert_chunk_vec(cursor, capped_chunk_id, query_vec)

        # An orthogonal distractor chunk (different branch) that must NOT match the query.
        cursor.execute(
            """
            INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                                   aggregated_content, embedding_version, embedding_model)
            VALUES (?, ?, 1, 1, ?, ?, ?)
            """,
            (sess_id, "leaf-other", "unrelated exchange", EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        other_branch_id = cursor.lastrowid
        cursor.execute(
            """
            INSERT INTO chunks (branch_id, exchange_index, content_hash, user_text,
                                embedding_version, embedding_model)
            VALUES (?, 0, ?, ?, ?, ?)
            """,
            (other_branch_id, "hash-other", "unrelated", EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        other_chunk_id = cursor.lastrowid
        orthogonal = [0.0] * EMBEDDING_DIM
        orthogonal[0] = 1.0
        upsert_chunk_vec(cursor, other_chunk_id, orthogonal)
        conn.commit()

        results = get_vec_chunk_ids(cursor, query_vec, top_k=5)
        branch_ids = [r[0] for r in results]
        assert branch_id in branch_ids, (
            "a head+tail-capped chunk must be retrievable via chunk-KNN for a matching query"
        )
        # The best chunk for that branch is the capped one we seeded.
        winning_chunk_id = next(r[2] for r in results if r[0] == branch_id)
        assert winning_chunk_id == capped_chunk_id
        cap_tokens = cursor.execute("SELECT cap_tokens FROM chunks WHERE id = ?", (winning_chunk_id,)).fetchone()[0]
        assert cap_tokens is not None, "retrieved chunk must be the head+tail-capped one"
        conn.close()


# post-teardown write-path regression


class TestPostTeardownWritePath:
    """After branch_vec teardown, chunk embedding writes must still work (regression guard)."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_write_chunk_embedding_works_after_teardown(self):
        """write_chunk_embedding inserts into chunk_vec after branch_vec has been torn down.

        Verifies that the branch_vec teardown (which removes branch_vec and its infrastructure)
        does NOT break the chunk embedding write path used by session_ops.
        """
        conn = make_vec_conn()  # _ensure_vec_schema runs → branch_vec absent, chunk_vec present
        cursor = conn.cursor()

        # Confirm teardown state
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "branch_vec" not in tables, "Precondition: branch_vec must be absent"
        assert "chunk_vec" in tables, "Precondition: chunk_vec must exist"

        # Seed a branch and chunk
        cursor.execute("INSERT INTO projects (path, key, name) VALUES ('/p-wr', '-p-wr', 'p-wr')")
        proj_id = cursor.lastrowid
        cursor.execute("INSERT INTO sessions (uuid, project_id) VALUES ('sess-wr', ?)", (proj_id,))
        sess_id = cursor.lastrowid
        cursor.execute("INSERT INTO branches (session_id, leaf_uuid) VALUES (?, 'leaf-wr')", (sess_id,))
        branch_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO chunks (branch_id, exchange_index, content_hash) VALUES (?, 0, 'hash-wr')",
            (branch_id,),
        )
        chunk_id = cursor.lastrowid
        conn.commit()

        write_chunk_embedding(cursor, chunk_id, [0.7] * EMBEDDING_DIM, EMBEDDING_VERSION, EMBEDDING_MODEL)
        conn.commit()

        assert conn.execute("SELECT COUNT(*) FROM chunk_vec WHERE chunk_id = ?", (chunk_id,)).fetchone()[0] == 1, (
            "write_chunk_embedding must succeed after branch_vec teardown"
        )
        ver, model = conn.execute(
            "SELECT embedding_version, embedding_model FROM chunks WHERE id = ?", (chunk_id,)
        ).fetchone()
        assert ver == EMBEDDING_VERSION
        assert model == EMBEDDING_MODEL
        conn.close()


# Entrypoint B — search_messages / search-messages command


def _seed_two_chunks_same_branch(
    conn: sqlite3.Connection,
    query_vec: list[float],
) -> tuple[int, int, int, int]:
    """Seed a single branch with two chunks, both similar to query_vec.

    Returns (branch_id, chunk0_id, chunk1_id, session_db_id).
    user_text[0] = 'first exchange user turn'  (bounded, shorter than full)
    user_text[1] = 'second exchange user turn' (bounded, shorter than full)
    assistant_text[0] = 'first exchange assistant turn'
    assistant_text[1] = 'second exchange assistant turn'
    """
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO projects (path, key, name) VALUES (?, ?, ?)", ("/p/b2c", "-p-b2c", "b2c"))
    cursor.execute("SELECT id FROM projects WHERE key = ?", ("-p-b2c",))
    proj_id = cursor.fetchone()[0]
    cursor.execute("INSERT INTO sessions (uuid, project_id, cwd) VALUES (?, ?, ?)", ("sess-b2c", proj_id, "/p/b2c"))
    sess_id = cursor.lastrowid
    cursor.execute(
        """
        INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                               aggregated_content, embedding_version, embedding_model)
        VALUES (?, ?, 1, 2, ?, ?, ?)
        """,
        (sess_id, "leaf-b2c", "two chunk content", EMBEDDING_VERSION, EMBEDDING_MODEL),
    )
    branch_id = cursor.lastrowid

    # Chunk 0 — exchange_index=0
    cursor.execute(
        """
        INSERT INTO chunks (branch_id, exchange_index, content_hash,
                            first_message_uuid, timestamp, user_text, assistant_text,
                            embedding_version, embedding_model)
        VALUES (?, 0, 'h0', 'uuid-m0', '2025-03-01T10:00:00Z',
                'first exchange user turn', 'first exchange assistant turn', ?, ?)
        """,
        (branch_id, EMBEDDING_VERSION, EMBEDDING_MODEL),
    )
    chunk0_id = cursor.lastrowid
    upsert_chunk_vec(cursor, chunk0_id, query_vec)

    # Chunk 1 — exchange_index=1
    cursor.execute(
        """
        INSERT INTO chunks (branch_id, exchange_index, content_hash,
                            first_message_uuid, timestamp, user_text, assistant_text,
                            embedding_version, embedding_model)
        VALUES (?, 1, 'h1', 'uuid-m1', '2025-03-01T10:05:00Z',
                'second exchange user turn', 'second exchange assistant turn', ?, ?)
        """,
        (branch_id, EMBEDDING_VERSION, EMBEDDING_MODEL),
    )
    chunk1_id = cursor.lastrowid
    upsert_chunk_vec(cursor, chunk1_id, query_vec)

    conn.commit()
    return branch_id, chunk0_id, chunk1_id, sess_id


class TestSearchMessages:
    """Entrypoint B — chunk-KNN without rollup, snippet shape."""

    def test_asks_chunk_knn_for_a_full_fusion_window(self):
        """Track B asks chunk-KNN for the whole overfetch window of scoped hits, not just
        max_results, so fusion has vector candidates to weigh against the keyword list."""
        conn = sqlite3.connect(":memory:")

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=[0.1] * EMBEDDING_DIM),
            patch(
                "ccrecall.search_conversations.execute_chunk_knn",
                return_value=[(1, 1, 0.1)],
            ) as execute_mock,
            patch(
                "ccrecall.search_conversations.hydrate_snippets",
                return_value=[{"session_uuid": "sess", "exchange_index": 0}],
            ),
        ):
            search_messages(conn, "test query", None, max_results=2, scope=ScopeFilter(projects=["alpha"]))

        assert execute_mock.call_args.args[2] == OVERFETCH_FLOOR
        assert execute_mock.call_args.kwargs.get("target_results") in (None, OVERFETCH_FLOOR)
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_filtered_retry_preserves_distance_order_and_caps_max_results(self):
        """Track B recovers farther scoped hits, keeps distance order, and caps at max_results."""
        conn = make_vec_conn()
        query_vec, near_vec, mid_vec, far_vec = _scope_retry_vectors()
        extra_far_vec = [-1.0] + [0.0] * (EMBEDDING_DIM - 1)

        for i in range(21):
            _seed_retry_candidate(
                conn,
                uuid=f"sess-out-of-scope-{i}",
                content=f"near out-of-scope chunk {i}",
                embed_vec=near_vec,
                project="beta",
            )

        _seed_retry_candidate(
            conn,
            uuid="sess-alpha-mid",
            content="mid distance in-scope chunk",
            embed_vec=mid_vec,
            project="alpha",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-alpha-far",
            content="far distance in-scope chunk",
            embed_vec=far_vec,
            project="alpha",
        )
        _seed_retry_candidate(
            conn,
            uuid="sess-alpha-extra-far",
            content="extra far in-scope chunk",
            embed_vec=extra_far_vec,
            project="alpha",
        )

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(
                conn, "test query", "fts5", max_results=2, scope=ScopeFilter(projects=["alpha"])
            )

        assert ranked is True
        assert [snippet["session_uuid"] for snippet in snippets] == ["sess-alpha-mid", "sess-alpha-far"]
        assert len(snippets) == 2
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_not_rolled_up_two_matches_same_session(self):
        """two chunks in one session both appear (no rollup to session)."""
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        _branch_id, _c0, _c1, _sess_id = _seed_two_chunks_same_branch(conn, query_vec)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(conn, "test query", "fts5", max_results=10)

        assert ranked is True
        # Both chunk hits for the same session must appear (B does NOT roll up to session)
        assert len(snippets) == 2, f"Expected 2 snippets (one per chunk), got {len(snippets)}"
        exchange_indices = {s["exchange_index"] for s in snippets}
        assert exchange_indices == {0, 1}, f"Expected exchange_indices 0 and 1, got {exchange_indices}"
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_locator_fields_present(self):
        """each snippet carries (handle, exchange_index, timestamp) locator."""
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        _branch_id, _c0, _c1, _sess_id = _seed_two_chunks_same_branch(conn, query_vec)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, _ranked, _degraded = search_messages(conn, "test query", "fts5", max_results=10)

        assert snippets, "Expected snippets to be non-empty"
        s = snippets[0]
        assert s.get("handle"), "Locator: handle must be present and non-empty"
        assert s.get("exchange_index") is not None, "Locator: exchange_index must be present"
        assert s.get("timestamp"), "Locator: timestamp must be present"
        assert s["handle"] == "sess-b2c"[:8], "handle must be first 8 chars of session_uuid"
        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_bounded_excerpt_used(self):
        """user_text/assistant_text from chunks row (pre-bounded) are returned as-is."""
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        _branch_id, _c0, _c1, _sess_id = _seed_two_chunks_same_branch(conn, query_vec)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, _ranked, _degraded = search_messages(conn, "test query", "fts5", max_results=10)

        s0 = next(s for s in snippets if s["exchange_index"] == 0)
        assert s0["user"] == "first exchange user turn", "user field must come from chunks.user_text"
        assert s0["assistant"] == "first exchange assistant turn", (
            "assistant field must come from chunks.assistant_text"
        )
        conn.close()

    def test_neither_half_available_raises_search_unavailable(self):
        """No vector table and no keyword index: no search ran, which is not "no matches"."""
        conn = sqlite3.connect(":memory:")
        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            pytest.raises(SearchUnavailable) as raised,
        ):
            search_messages(conn, "some query", None, max_results=5)
        assert raised.value.reasons == ["no_keyword_index", "no_vector_table"]
        conn.close()

    def test_run_messages_vec0_unavailable_runs_keyword_search(self, tmp_path, capsys):
        """run_messages with vec0 unavailable still answers from the keyword index."""
        db_path = tmp_path / "test.db"
        with get_connection(settings={"db_path": str(db_path)}) as conn:
            _seed_branch_with_chunk(conn, "sess-kw", "the alembic migration failed", "summary")
            ensure_chunks_fts(conn)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=False),
        ):
            run_messages(query="alembic", output_format="json", db=db_path)

        data = json.loads(capsys.readouterr().out)
        assert data["ranked"] is True
        assert [r["session_uuid"] for r in data["results"]] == ["sess-kw"]
        assert data["caveat"] == "embeddings unavailable — keyword-only results"

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_snippet_json_contract_parity(self):
        """snippet half: JSON snippet has all contract fields including matched_role:null, match_terms:[]."""
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        _seed_two_chunks_same_branch(conn, query_vec)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(conn, "test query", "fts5", max_results=10)

        assert snippets, "Expected non-empty snippets for contract parity check"
        normalized = apply_scores(snippets, ranked)
        json_snippet = format_snippet_json(normalized[0])

        # All required contract fields must be present
        required_fields = {
            "score",
            "score_raw",
            "session_uuid",
            "handle",
            "project",
            "git_branch",
            "exchange_index",
            "matched_role",
            "timestamp",
            "user",
            "assistant",
            "match_terms",
        }
        missing = required_fields - set(json_snippet.keys())
        assert not missing, f"Missing contract fields in JSON snippet: {missing}"

        # Vector path: matched_role must be None, match_terms must be []
        assert json_snippet["matched_role"] is None, "Vector path: matched_role must be null"
        assert json_snippet["match_terms"] == [], "Vector path: match_terms must be []"

        # score_raw must be a float (1.0 - distance, higher=better)
        assert isinstance(json_snippet["score_raw"], float), "score_raw must be a float"
        assert 0.0 <= json_snippet["score_raw"] <= 1.0, "score_raw must be in [0, 1] for L2-normalized vecs"

        conn.close()

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_snippet_markdown_contract_parity(self):
        """snippet half: markdown snippet renders score, locator, user, assistant, tail ref."""
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        _seed_two_chunks_same_branch(conn, query_vec)

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(conn, "test query", "fts5", max_results=2)

        normalized = apply_scores(snippets, ranked)
        md = format_snippet_markdown(normalized[0])
        # Must include the ccrecall tail reference
        assert "ccrecall tail" in md, "Snippet markdown must include 'ccrecall tail' navigation hint"
        # Must include User and Asst labels
        assert "User:" in md
        assert "Asst:" in md
        conn.close()


class TestSearchMessagesKeywordFusion:
    """search-messages fuses BM25 over chunks_fts with chunk-KNN (#53)."""

    @pytest.mark.skipif(not _vec_available(), reason="sqlite-vec not available")
    def test_exact_term_match_ranks_in_despite_closer_vector_hits(self):
        """An exchange naming the exact term makes the results even when its vector is the farthest."""
        conn = make_vec_conn()
        query_vec, near_vec, _mid_vec, far_vec = _scope_retry_vectors()
        for i in range(8):
            _seed_retry_candidate(conn, uuid=f"sess-near-{i}", content=f"unrelated chatter {i}", embed_vec=near_vec)
        _seed_retry_candidate(
            conn, uuid="sess-exact", content="upsert_project raised IntegrityError on a moved repo", embed_vec=far_vec
        )

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(conn, "IntegrityError", "fts5", max_results=3)

        assert ranked is True
        assert "sess-exact" in [s["session_uuid"] for s in snippets]
        conn.close()

    def test_keyword_results_when_vector_search_is_unavailable(self, search_db):
        """No sqlite-vec on the connection: the keyword half still answers, ranked by BM25."""
        if detect_fts_support(search_db) != "fts5":
            pytest.skip("FTS5 not available")
        _seed_branch_with_chunk(search_db, "sess-chunk", "the alembic migration failed", "summary")

        with patch("ccrecall.search_conversations.model_available", return_value=True):
            snippets, ranked, _degraded = search_messages(search_db, "alembic", "fts5", max_results=5)

        assert ranked is True
        assert [s["session_uuid"] for s in snippets] == ["sess-chunk"]
        assert snippets[0]["user"] == "the alembic migration failed"

    def test_keyword_scope_filters_apply(self, search_db):
        """The keyword half honours the same scope filters as the vector half."""
        if detect_fts_support(search_db) != "fts5":
            pytest.skip("FTS5 not available")
        _seed_branch_with_chunk(search_db, "sess-in", "alembic upgrade", "s", project="alpha")
        _seed_branch_with_chunk(search_db, "sess-out", "alembic downgrade", "s", project="beta")

        with patch("ccrecall.search_conversations.model_available", return_value=False):
            snippets, _ranked, _degraded = search_messages(
                search_db, "alembic", "fts5", max_results=5, scope=ScopeFilter(projects=["alpha"])
            )

        assert [s["session_uuid"] for s in snippets] == ["sess-in"]


class TestSearchCouldNotRun:
    """Callers can tell "couldn't search" from "found nothing" (#299)."""

    def test_run_messages_exits_1_when_no_search_could_run(self, tmp_path, capsys):
        db_path = _empty_db(tmp_path)
        with (
            patch("ccrecall.search_cli.detect_fts_support", return_value=None),
            patch("ccrecall.search_conversations.model_available", return_value=False),
            pytest.raises(SystemExit) as exited,
        ):
            run_messages(query="anything", output_format="json", db=db_path)

        assert exited.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err)
        assert error["code"] == "search_unavailable"
        assert "embedding model unavailable" in error["error"]

    def test_message_search_knn_error_falls_back_to_keywords_and_says_so(self, search_db):
        if detect_fts_support(search_db) != "fts5":
            pytest.skip("FTS5 not available")
        _seed_branch_with_chunk(search_db, "sess-chunk", "the alembic migration failed", "summary")
        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=[0.1] * EMBEDDING_DIM),
            patch(
                "ccrecall.search_conversations.execute_chunk_knn",
                side_effect=sqlite3.OperationalError("vec0 broke"),
            ),
        ):
            result = search_messages(search_db, "alembic", "fts5", max_results=5)

        assert [s["session_uuid"] for s in result.results] == ["sess-chunk"]
        assert result.degraded == "knn_error"

    def test_session_search_knn_error_falls_back_to_keywords_and_says_so(self, search_db):
        """A KNN failure is no longer an empty vector list fused in silently."""
        fts_level = detect_fts_support(search_db)
        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=[0.1] * EMBEDDING_DIM),
            patch(
                "ccrecall.search_conversations.get_vec_chunk_ids",
                side_effect=sqlite3.OperationalError("vec0 broke"),
            ),
        ):
            result = search_sessions(search_db, "pytest", fts_level, max_results=10)

        assert {"sess-alpha-1", "sess-beta-1"} <= {c["session_uuid"] for c in result.results}
        assert result.degraded == "knn_error"

    def test_keyword_only_request_is_not_degraded(self, search_db):
        result = search_sessions(search_db, "pytest", detect_fts_support(search_db), keyword_only=True)
        assert result.degraded is None


class TestKeywordIndexNotBuiltYet:
    def test_vector_only_with_caveat_until_the_import_builds_the_index(self, tmp_path, capsys):
        """Before the background import builds chunks_fts, search-messages runs vector-only and says so."""
        db_path = tmp_path / "test.db"
        with get_connection(settings={"db_path": str(db_path)}) as conn:
            if detect_fts_support(conn) != "fts5":
                pytest.skip("FTS5 not available")
            _seed_branch_with_chunk(conn, "sess-kw", "the alembic migration failed", "summary")

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=[0.1] * EMBEDDING_DIM),
            patch("ccrecall.search_conversations.execute_chunk_knn", return_value=[]),
        ):
            run_messages(query="alembic", output_format="json", db=db_path)

        data = json.loads(capsys.readouterr().out)
        assert data["caveat"] == "keyword index not built yet or unavailable — vector-only results"


class TestFuseExchangeHits:
    def test_one_ranking_keeps_its_own_order_and_scores(self):
        assert fuse_exchange_hits(None, [(7, 0.9), (8, 0.5), (9, 0.1)], 2) == [(7, 0.9), (8, 0.5)]
        assert fuse_exchange_hits([(3, 4.2)], None, 5) == [(3, 4.2)]

    def test_top_keyword_hit_is_kept_within_max_results(self):
        """A keyword-only hit can't be pushed out by exchanges both lists contain."""
        shared = list(range(10, 20))
        keyword = [(99, 9.0)] + [(i, 1.0) for i in shared]
        vector = [(i, 0.9) for i in shared]

        fused = fuse_exchange_hits(keyword, vector, 3)

        assert len(fused) == 3
        assert 99 in [chunk_id for chunk_id, _score in fused]


# Reactive coverage caveat


class TestRecallCaveat:
    """Reactive caveat appended to recall output when embeddings are unavailable or coverage is partial.

    Caveat present when vec unavailable or coverage < threshold; absent when healthy.
    A failure computing the caveat degrades to no caveat and never breaks recall.
    total == 0 does not crash.
    """

    def test_caveat_when_vec_unavailable(self):
        """compute_caveat returns a string when chunk_vec is not queryable (no vec extension)."""
        conn = sqlite3.connect(":memory:")
        # No chunk_vec table → chunk_vec_queryable returns False → caveat expected
        caveat = compute_caveat(conn)
        assert caveat is not None
        assert "unavailable" in caveat.lower()
        conn.close()

    def test_caveat_when_coverage_below_threshold(self):
        """compute_caveat returns a string when branch coverage is below RECALL_CAVEAT_COVERAGE_THRESHOLD."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO projects (path, key, name) VALUES ('/p', '-p', 'p')")
        proj_id = cursor.lastrowid
        # Embedded branch (watermark set)
        cursor.execute("INSERT INTO sessions (uuid, project_id) VALUES ('s1', ?)", (proj_id,))
        s1 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active, embedding_version, embedding_model)"
            " VALUES (?, 'l1', 1, ?, ?)",
            (s1, EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        b1 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, 'm1', 'user', 'x', '2025-01-01T00:00:00Z')",
            (s1,),
        )
        m1 = cursor.lastrowid
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1, m1))
        # Un-embedded branch (NULL watermark)
        cursor.execute("INSERT INTO sessions (uuid, project_id) VALUES ('s2', ?)", (proj_id,))
        s2 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active) VALUES (?, 'l2', 1)",
            (s2,),
        )
        b2 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, 'm2', 'user', 'y', '2025-01-01T00:00:00Z')",
            (s2,),
        )
        m2 = cursor.lastrowid
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b2, m2))
        conn.commit()

        with patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True):
            caveat = compute_caveat(conn)

        assert caveat is not None
        assert "partial" in caveat.lower()
        conn.close()

    def test_no_caveat_when_coverage_at_threshold(self):
        """compute_caveat returns None when vec is available and all branches are embedded (100% >= 95%)."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO projects (path, key, name) VALUES ('/p', '-p', 'p')")
        proj_id = cursor.lastrowid
        cursor.execute("INSERT INTO sessions (uuid, project_id) VALUES ('s1', ?)", (proj_id,))
        s1 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO branches (session_id, leaf_uuid, is_active, embedding_version, embedding_model)"
            " VALUES (?, 'l1', 1, ?, ?)",
            (s1, EMBEDDING_VERSION, EMBEDDING_MODEL),
        )
        b1 = cursor.lastrowid
        cursor.execute(
            "INSERT INTO messages (session_id, uuid, role, content, timestamp) VALUES (?, 'm1', 'user', 'x', '2025-01-01T00:00:00Z')",
            (s1,),
        )
        m1 = cursor.lastrowid
        cursor.execute("INSERT INTO branch_messages VALUES (?, ?)", (b1, m1))
        conn.commit()

        with patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True):
            caveat = compute_caveat(conn)

        assert caveat is None
        conn.close()

    def test_no_crash_when_total_zero(self):
        """compute_caveat returns None (no crash) when there are no embeddable branches."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.commit()
        # Empty DB: no branches → total = 0

        with patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True):
            caveat = compute_caveat(conn)

        assert caveat is None
        conn.close()

    def test_caveat_degrades_on_error(self):
        """compute_caveat returns None (no exception) when coverage computation fails."""
        conn = sqlite3.connect(":memory:")
        with (
            patch("ccrecall.search_conversations.chunk_vec_queryable", return_value=True),
            patch(
                "ccrecall.search_conversations.branch_embedding_coverage",
                side_effect=RuntimeError("db gone"),
            ),
        ):
            caveat = compute_caveat(conn)
        assert caveat is None
        conn.close()

    def test_run_json_includes_caveat_field_when_unavailable(self, tmp_path, capsys):
        """run() in JSON mode includes 'caveat' string field when embeddings are unavailable."""
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with (
            patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)),
            patch(
                "ccrecall.search_conversations.compute_caveat",
                return_value="embeddings unavailable — keyword-only results",
            ),
        ):
            run(query="test", output_format="json", db=db_path)

        out = json.loads(capsys.readouterr().out)
        assert "caveat" in out
        assert out["caveat"] == "embeddings unavailable — keyword-only results"

    def test_run_json_caveat_null_when_healthy(self, tmp_path, capsys):
        """run() in JSON mode has 'caveat': null when embeddings are healthy."""
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with (
            patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)),
            patch("ccrecall.search_conversations.compute_caveat", return_value=None),
        ):
            run(query="test", output_format="json", db=db_path)

        out = json.loads(capsys.readouterr().out)
        assert "caveat" in out
        assert out["caveat"] is None

    def test_run_markdown_appends_caveat_when_unavailable(self, tmp_path, capsys):
        """run() in markdown mode appends the caveat when embeddings are unavailable."""
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with (
            patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)),
            patch(
                "ccrecall.search_conversations.compute_caveat",
                return_value="embeddings unavailable — keyword-only results",
            ),
        ):
            run(query="test", output_format="markdown", db=db_path)

        out = capsys.readouterr().out
        assert "embeddings unavailable" in out

    def test_run_markdown_no_caveat_when_healthy(self, tmp_path, capsys):
        """run() in markdown mode appends nothing when embeddings are healthy."""
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with (
            patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)),
            patch("ccrecall.search_conversations.compute_caveat", return_value=None),
        ):
            run(query="test", output_format="markdown", db=db_path)

        out = capsys.readouterr().out
        assert "unavailable" not in out
        assert "partial" not in out


# --before/--after date filters (branch-level, matching recent_chats.py)


def _seed_dated_branch(conn: sqlite3.Connection, uuid: str, started_at: str, content: str) -> int:
    """Seed one session/branch pair with an explicit started_at; return branch_id.

    search_db's fixture branches leave started_at NULL (unused by keyword
    tests), so date-filter tests seed their own minimal branches instead of
    touching that shared fixture.
    """
    _session_id, branch_id = _seed_branch(
        conn,
        uuid,
        content,
        content,
        project="dated",
        cwd="/p/dated",
        started_at=started_at,
    )
    return branch_id


@pytest.fixture
def dated_search_db():
    """DB with two branches matching 'pytest', started 2025-01-01 and 2025-06-01."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    conn.commit()
    _seed_dated_branch(conn, "sess-dated-old", "2025-01-01T10:00:00Z", "pytest fixtures old session")
    _seed_dated_branch(conn, "sess-dated-new", "2025-06-01T10:00:00Z", "pytest fixtures new session")
    yield conn
    conn.close()


class TestSearchSessionsDateFilters:
    """search_sessions' --before/--after (threaded through scope_filter_clause)."""

    def test_before_excludes_later_session(self, dated_search_db):
        results, _ranked, _degraded = search_sessions(
            dated_search_db, "pytest", fts_level=None, max_results=10, scope=ScopeFilter(before="2025-03-01")
        )
        uuids = {r["session_uuid"] for r in results}
        assert uuids == {"sess-dated-old"}

    def test_after_excludes_earlier_session(self, dated_search_db):
        results, _ranked, _degraded = search_sessions(
            dated_search_db, "pytest", fts_level=None, max_results=10, scope=ScopeFilter(after="2025-03-01")
        )
        uuids = {r["session_uuid"] for r in results}
        assert uuids == {"sess-dated-new"}

    def test_before_and_after_range_excludes_both(self, dated_search_db):
        # Neither branch's started_at (2025-01-01, 2025-06-01) falls inside
        # this window -- proves the two clauses actually AND together.
        results, _ranked, _degraded = search_sessions(
            dated_search_db,
            "pytest",
            fts_level=None,
            max_results=10,
            scope=ScopeFilter(after="2025-02-01", before="2025-03-01"),
        )
        assert results == []

    def test_no_date_filter_returns_both(self, dated_search_db):
        results, _ranked, _degraded = search_sessions(dated_search_db, "pytest", fts_level=None, max_results=10)
        uuids = {r["session_uuid"] for r in results}
        assert uuids == {"sess-dated-old", "sess-dated-new"}


class TestSearchMessagesDateFilters:
    """search_messages' --before/--after (threaded through execute_chunk_knn)."""

    @pytest.mark.skipif(
        not _vec_available(),
        reason="sqlite-vec not available",
    )
    def test_before_excludes_chunk_from_later_branch(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM

        old_branch = _seed_dated_branch(conn, "sess-msg-old", "2025-01-01T10:00:00Z", "old branch content")
        new_branch = _seed_dated_branch(conn, "sess-msg-new", "2025-06-01T10:00:00Z", "new branch content")
        for branch_id, tag in [(old_branch, "old"), (new_branch, "new")]:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO chunks (branch_id, exchange_index, content_hash, first_message_uuid,
                                     timestamp, user_text, assistant_text, embedding_version, embedding_model)
                VALUES (?, 0, ?, ?, '2025-01-01T10:00:00Z', ?, ?, ?, ?)
                """,
                (
                    branch_id,
                    f"h-{tag}",
                    f"uuid-{tag}",
                    f"{tag} user",
                    f"{tag} assistant",
                    EMBEDDING_VERSION,
                    EMBEDDING_MODEL,
                ),
            )
            chunk_id = cursor.lastrowid
            upsert_chunk_vec(cursor, chunk_id, query_vec)
        conn.commit()

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, ranked, _degraded = search_messages(
                conn, "test query", "fts5", max_results=10, scope=ScopeFilter(before="2025-03-01")
            )

        assert ranked is True
        assert {s["session_uuid"] for s in snippets} == {"sess-msg-old"}
        conn.close()


class TestSearchInvalidDateRejected:
    """run()/run_messages() reject a malformed --before/--after before hitting the DB.

    Same nonexistent-db-path technique as recent_chats' equivalent test: date
    validation runs before the db.exists() check, so reaching db_not_found
    instead of invalid_date would itself mean the validation order regressed.
    """

    def test_run_rejects_malformed_before(self, tmp_path, capsys):
        missing_db = tmp_path / "does-not-exist.db"
        with pytest.raises(SystemExit) as exc_info:
            run(query="test", before="2025-8-1", db=missing_db)
        assert exc_info.value.code == 2
        envelope = json.loads(capsys.readouterr().err)
        assert envelope["code"] == "invalid_date"
        assert "--before" in envelope["error"]

    def test_run_messages_rejects_malformed_after(self, tmp_path, capsys):
        missing_db = tmp_path / "does-not-exist.db"
        with pytest.raises(SystemExit) as exc_info:
            run_messages(query="test", after="not-a-date", db=missing_db)
        assert exc_info.value.code == 2
        envelope = json.loads(capsys.readouterr().err)
        assert envelope["code"] == "invalid_date"
        assert "--after" in envelope["error"]


class TestMaxResultsCap:
    """MAX_SEARCH_RESULTS is single-sourced in search_cli.py at 20; run()/run_messages()
    each clamp their max_results backstop against it — this pins that clamp so the
    constant and the two backstops can't silently drift apart.
    """

    def test_max_search_results_is_20(self):
        assert MAX_SEARCH_RESULTS == 20

    def test_run_accepts_max_results_of_20(self, tmp_path):
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)) as mock_search:
            run(query="test", max_results=20, db=db_path)

        assert mock_search.call_args.kwargs["max_results"] == 20

    def test_run_clamps_above_20_to_20(self, tmp_path):
        """Backstop for direct (non-CLI) callers -- the CLI validator rejects values
        above MAX_SEARCH_RESULTS before reaching run(), but run() clamps too."""
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)) as mock_search:
            run(query="test", max_results=999, db=db_path)

        assert mock_search.call_args.kwargs["max_results"] == 20

    def test_run_messages_accepts_max_results_of_20(self, tmp_path):
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with patch("ccrecall.search_cli.search_messages", return_value=SearchResult([], False, None)) as mock_search:
            run_messages(query="test", max_results=20, db=db_path)

        assert mock_search.call_args.kwargs["max_results"] == 20

    def test_run_messages_clamps_above_20_to_20(self, tmp_path):
        db_path = tmp_path / "test.db"
        c = sqlite3.connect(str(db_path))
        c.executescript(SCHEMA_CORE)
        c.commit()
        c.close()

        with patch("ccrecall.search_cli.search_messages", return_value=SearchResult([], False, None)) as mock_search:
            run_messages(query="test", max_results=999, db=db_path)

        assert mock_search.call_args.kwargs["max_results"] == 20


class TestLeaveOutCurrentSession:
    """The calling Claude Code session is dropped in SQL, before the result cutoff (#287)."""

    def test_search_sessions_drops_the_excluded_session_and_still_fills_the_cutoff(self, dated_search_db):
        results, _ranked, _degraded = search_sessions(
            dated_search_db,
            "pytest",
            fts_level=None,
            max_results=1,
            scope=ScopeFilter(exclude_session="sess-dated-new"),
        )
        assert [r["session_uuid"] for r in results] == ["sess-dated-old"]

    def test_exclusion_matches_the_whole_uuid_not_a_prefix(self, dated_search_db):
        results, _ranked, _degraded = search_sessions(
            dated_search_db, "pytest", fts_level=None, max_results=10, scope=ScopeFilter(exclude_session="sess-dated")
        )
        assert {r["session_uuid"] for r in results} == {"sess-dated-old", "sess-dated-new"}

    @pytest.mark.skipif(not _vec_available(), reason="sqlite-vec not available")
    def test_search_messages_drops_the_excluded_sessions_exchanges(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        for uuid in ("sess-current", "sess-past"):
            branch_id = _seed_dated_branch(conn, uuid, "2025-01-01T10:00:00Z", f"{uuid} content")
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO chunks (branch_id, exchange_index, content_hash, first_message_uuid,
                                     timestamp, user_text, assistant_text, embedding_version, embedding_model)
                VALUES (?, 0, ?, ?, '2025-01-01T10:00:00Z', 'user', 'assistant', ?, ?)
                """,
                (branch_id, f"h-{uuid}", f"first-{uuid}", EMBEDDING_VERSION, EMBEDDING_MODEL),
            )
            upsert_chunk_vec(cursor, cursor.lastrowid, query_vec)
        conn.commit()

        with (
            patch("ccrecall.search_conversations.model_available", return_value=True),
            patch("ccrecall.search_conversations.embed_text", return_value=query_vec),
        ):
            snippets, _ranked, _degraded = search_messages(
                conn, "test query", "fts5", max_results=1, scope=ScopeFilter(exclude_session="sess-current")
            )

        assert [s["session_uuid"] for s in snippets] == ["sess-past"]
        conn.close()

    @pytest.mark.skipif(not _vec_available(), reason="sqlite-vec not available")
    def test_knn_widens_its_window_when_the_excluded_session_fills_it(self):
        conn = make_vec_conn()
        query_vec = [1.0 / EMBEDDING_DIM**0.5] * EMBEDDING_DIM
        farther_vec = [0.5 / EMBEDDING_DIM**0.5] * (EMBEDDING_DIM // 2) + [1.5 / EMBEDDING_DIM**0.5] * (
            EMBEDDING_DIM // 2
        )
        current = _seed_dated_branch(conn, "sess-current", "2025-01-01T10:00:00Z", "current")
        past = _seed_dated_branch(conn, "sess-past", "2025-01-01T10:00:00Z", "past")
        cursor = conn.cursor()
        for index, (branch_id, vec) in enumerate([(current, query_vec)] * 4 + [(past, farther_vec)]):
            cursor.execute(
                """
                INSERT INTO chunks (branch_id, exchange_index, content_hash, first_message_uuid,
                                     timestamp, user_text, assistant_text, embedding_version, embedding_model)
                VALUES (?, ?, ?, ?, '2025-01-01T10:00:00Z', 'user', 'assistant', ?, ?)
                """,
                (branch_id, index, f"h-{index}", f"first-{index}", EMBEDDING_VERSION, EMBEDDING_MODEL),
            )
            upsert_chunk_vec(cursor, cursor.lastrowid, vec)
        conn.commit()

        # A first window of 2 holds only the excluded session's nearer chunks.
        rows = execute_chunk_knn(
            conn.cursor(), query_vec, top_k=2, scope=ScopeFilter(exclude_session="sess-current"), target_results=1
        )

        assert [branch_id for _chunk, branch_id, _dist in rows] == [past]
        conn.close()

    @pytest.mark.parametrize("entrypoint", ["search_sessions", "search_messages"])
    def test_cli_runs_leave_out_the_session_named_by_claude_code(self, entrypoint, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-current")
        db_path = _empty_db(tmp_path)
        with patch(f"ccrecall.search_cli.{entrypoint}", return_value=SearchResult([], False, None)) as searched:
            if entrypoint == "search_sessions":
                run(query="test", db=db_path)
            else:
                run_messages(query="test", db=db_path)
        assert searched.call_args.kwargs["scope"].exclude_session == "sess-current"

    @pytest.mark.parametrize(
        ("kwargs", "env"),
        [
            pytest.param({"include_current": True}, "sess-current", id="include-current"),
            pytest.param({"session": "sess-current"}, "sess-current", id="session-named-explicitly"),
            pytest.param({}, None, id="not-inside-claude-code"),
        ],
    )
    def test_cli_run_keeps_every_session_when(self, kwargs, env, tmp_path, monkeypatch):
        if env is not None:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env)
        db_path = _empty_db(tmp_path)
        with patch("ccrecall.search_cli.search_sessions", return_value=SearchResult([], False, None)) as searched:
            run(query="test", db=db_path, **kwargs)
        assert searched.call_args.kwargs["scope"].exclude_session is None


def _empty_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test.db"
    c = sqlite3.connect(str(db_path))
    c.executescript(SCHEMA_CORE)
    c.commit()
    c.close()
    return db_path
