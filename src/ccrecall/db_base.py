"""Embedding-free DB connection and migration helpers — the base layer under db.py.

Owns SCHEMA_VERSION, the version-gated migration ladder, the base pragmas, and
a connection that opens and migrates the conversation DB without sqlite-vec,
fastembed, onnxruntime, or ccrecall.db. db.py layers the vec-aware surface on
top; keeping that split is what lets a caller migrate the DB without paying the
~1800ms embedding-stack import cost. A test asserts this module imports none of
those, so keep new heavy dependencies out of it.
"""

import contextlib
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

from ccrecall.config import ensure_parent_dir, get_db_path
from ccrecall.models import BUSY_TIMEOUT_MS, LOGGER_NAME
from ccrecall.schema import CHUNKS_FTS5_STATEMENTS, SCHEMA_CORE, SCHEMA_FTS4, SCHEMA_FTS5, detect_fts_support

log = logging.getLogger(LOGGER_NAME)

# Current schema version. Bump when adding a migration and wire the new DDL
# delta into _apply_migrations (see _migrate_to_v1 for the version-1 shape).
SCHEMA_VERSION = 10

V7_BRANCH_COLUMNS = {
    "summary_enrichment_json": "TEXT",
    "summary_enrichment_version": "INTEGER DEFAULT 0",
    "summary_enrichment_source_hash": "TEXT",
    "summary_enrichment_status": "TEXT",
    "summary_enrichment_error": "TEXT",
    "summary_enrichment_updated_at": "DATETIME",
    "summary_source_hash": "TEXT",
}


def is_database_locked(exc: sqlite3.OperationalError) -> bool:
    """True when another connection's lock caused this, so a later attempt can succeed.

    Masks to the primary result code because a stale read snapshot raises the
    extended SQLITE_BUSY_SNAPSHOT. The attribute is absent on an exception SQLite
    didn't raise.
    """
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY


def commit_single_write(conn: sqlite3.Connection, sql: str, params: tuple) -> None:
    """Commit one statement on its own.

    A single statement has no earlier read to upgrade from, so ``busy_timeout``
    applies to it. A failed statement would otherwise leave the implicit
    transaction open, and the next ``BEGIN IMMEDIATE`` on this connection would raise.
    """
    try:
        conn.execute(sql, params)
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise


def apply_base_pragmas(conn: sqlite3.Connection) -> None:
    """Set WAL mode, busy_timeout, and foreign-key enforcement for concurrent-safe access."""
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")


def _recreate_branches_indexes_and_fts(conn: sqlite3.Connection) -> None:
    """Re-create indexes and FTS sync triggers after a branches table rebuild."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_branches_session ON branches(session_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_branches_active ON branches(is_active)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_branches_summary_version ON branches(summary_version)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_branches_embedding_version ON branches(embedding_version)")

    fts = detect_fts_support(conn)
    if fts == "fts5":
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS branches_fts USING fts5("
            "aggregated_content, content=branches, content_rowid=id, tokenize='porter unicode61')"
        )
    elif fts == "fts4":
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS branches_fts USING fts4("
            "aggregated_content, content=branches, tokenize=porter)"
        )
    if fts in ("fts5", "fts4"):
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS branches_ai AFTER INSERT ON branches BEGIN"
            " INSERT INTO branches_fts(rowid, aggregated_content) VALUES (new.id, new.aggregated_content); END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS branches_ad AFTER DELETE ON branches BEGIN"
            " INSERT INTO branches_fts(branches_fts, rowid, aggregated_content)"
            " VALUES('delete', old.id, old.aggregated_content); END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS branches_au AFTER UPDATE ON branches BEGIN"
            " INSERT INTO branches_fts(branches_fts, rowid, aggregated_content)"
            " VALUES('delete', old.id, old.aggregated_content);"
            " INSERT INTO branches_fts(rowid, aggregated_content) VALUES (new.id, new.aggregated_content); END"
        )


def _migrate_to_v1(conn: sqlite3.Connection) -> None:
    """Version-1 migration: purge dead branch rows, drop messages_fts, rebuild branches."""
    conn.execute("DELETE FROM branch_messages WHERE branch_id IN (SELECT id FROM branches WHERE is_active = 0)")
    conn.execute("DELETE FROM chunks WHERE branch_id IN (SELECT id FROM branches WHERE is_active = 0)")
    conn.execute("DELETE FROM branches WHERE is_active = 0")

    conn.execute("DROP TRIGGER IF EXISTS messages_ai")
    conn.execute("DROP TRIGGER IF EXISTS messages_ad")
    conn.execute("DROP TRIGGER IF EXISTS messages_au")
    conn.execute("DROP TABLE IF EXISTS messages_fts")

    conn.execute("""
        CREATE TABLE branches_new (
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL REFERENCES sessions(id),
          leaf_uuid TEXT NOT NULL,
          fork_point_uuid TEXT,
          is_active INTEGER DEFAULT 1,
          started_at DATETIME,
          ended_at DATETIME,
          exchange_count INTEGER DEFAULT 0,
          files_modified TEXT,
          commits TEXT,
          tool_counts TEXT,
          aggregated_content TEXT,
          context_summary TEXT,
          context_summary_json TEXT,
          summary_version INTEGER DEFAULT 0,
          embedding_version INTEGER DEFAULT 0,
          embedding_model TEXT,
          summary_version_at_embed INTEGER,
          summary_enrichment_json TEXT,
          summary_enrichment_version INTEGER DEFAULT 0,
          summary_enrichment_source_hash TEXT,
          summary_enrichment_status TEXT,
          summary_enrichment_error TEXT,
          summary_enrichment_updated_at DATETIME,
          summary_source_hash TEXT,
          UNIQUE(session_id)
        )
    """)
    conn.execute("""
        INSERT INTO branches_new (
          id, session_id, leaf_uuid, fork_point_uuid, is_active, started_at, ended_at,
          exchange_count, files_modified, commits, tool_counts, aggregated_content,
          context_summary, context_summary_json, summary_version, embedding_version,
          embedding_model, summary_version_at_embed, summary_enrichment_json,
          summary_enrichment_version, summary_enrichment_source_hash,
          summary_enrichment_status, summary_enrichment_error,
          summary_enrichment_updated_at, summary_source_hash
        )
        SELECT
          id, session_id, leaf_uuid, fork_point_uuid, is_active, started_at, ended_at,
          exchange_count, files_modified, commits, tool_counts, aggregated_content,
          context_summary, context_summary_json, summary_version, embedding_version,
          embedding_model, summary_version_at_embed, NULL, 0, NULL, NULL, NULL, NULL, NULL
        FROM branches
    """)
    conn.execute("DROP TABLE branches")
    conn.execute("ALTER TABLE branches_new RENAME TO branches")

    _recreate_branches_indexes_and_fts(conn)


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """Version-2 migration: purge orphan messages, drop the dead fork_point_uuid column."""
    conn.execute("DELETE FROM messages WHERE id NOT IN (SELECT DISTINCT message_id FROM branch_messages)")

    conn.execute("""
        CREATE TABLE branches_new (
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL REFERENCES sessions(id),
          leaf_uuid TEXT NOT NULL,
          is_active INTEGER DEFAULT 1,
          started_at DATETIME,
          ended_at DATETIME,
          exchange_count INTEGER DEFAULT 0,
          files_modified TEXT,
          commits TEXT,
          tool_counts TEXT,
          aggregated_content TEXT,
          context_summary TEXT,
          context_summary_json TEXT,
          summary_version INTEGER DEFAULT 0,
          embedding_version INTEGER DEFAULT 0,
          embedding_model TEXT,
          summary_version_at_embed INTEGER,
          summary_enrichment_json TEXT,
          summary_enrichment_version INTEGER DEFAULT 0,
          summary_enrichment_source_hash TEXT,
          summary_enrichment_status TEXT,
          summary_enrichment_error TEXT,
          summary_enrichment_updated_at DATETIME,
          summary_source_hash TEXT,
          UNIQUE(session_id)
        )
    """)
    conn.execute("""
        INSERT INTO branches_new (
          id, session_id, leaf_uuid, is_active, started_at, ended_at,
          exchange_count, files_modified, commits, tool_counts,
          aggregated_content, context_summary, context_summary_json,
          summary_version, embedding_version, embedding_model,
          summary_version_at_embed, summary_enrichment_json,
          summary_enrichment_version, summary_enrichment_source_hash,
          summary_enrichment_status, summary_enrichment_error,
          summary_enrichment_updated_at, summary_source_hash
        )
        SELECT
          id, session_id, leaf_uuid, is_active, started_at, ended_at,
          exchange_count, files_modified, commits, tool_counts,
          aggregated_content, context_summary, context_summary_json,
          summary_version, embedding_version, embedding_model,
          summary_version_at_embed, summary_enrichment_json,
          summary_enrichment_version, summary_enrichment_source_hash,
          summary_enrichment_status, summary_enrichment_error,
          summary_enrichment_updated_at, summary_source_hash
        FROM branches
    """)
    conn.execute("DROP TABLE branches")
    conn.execute("ALTER TABLE branches_new RENAME TO branches")

    _recreate_branches_indexes_and_fts(conn)


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """Version-3 migration: add stat-based fast skip columns to import_log."""
    for column, decl in (("file_size", "INTEGER"), ("file_mtime", "REAL")):
        try:
            conn.execute(f"ALTER TABLE import_log ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as exc:  # noqa: PERF203
            if "duplicate column name" not in str(exc):
                raise


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """Version-4 migration: add tool_content column and eligibility index to messages."""
    try:
        conn.execute("ALTER TABLE messages ADD COLUMN tool_content TEXT")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_tool_content_null ON messages(session_id) WHERE tool_content IS NULL"
    )


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    """Version-5 migration: add the ingestion check cache table."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ingestion_check_cache ("
        "session_uuid TEXT PRIMARY KEY, "
        "source_fingerprint TEXT NOT NULL, "
        "db_coverage_fingerprint TEXT NOT NULL DEFAULT '', "
        "checked_at DATETIME DEFAULT CURRENT_TIMESTAMP"
        ")"
    )


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """Version-6 migration: add DB coverage fingerprint to ingestion cache."""
    try:
        conn.execute("ALTER TABLE ingestion_check_cache ADD COLUMN db_coverage_fingerprint TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise


def _migrate_to_v7(conn: sqlite3.Connection) -> None:
    """Version-7 migration: add LLM summary enrichment columns to branches."""
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(branches)")}
    if V7_BRANCH_COLUMNS.keys() <= existing_columns:
        return

    for column, decl in V7_BRANCH_COLUMNS.items():
        if column in existing_columns:
            continue
        try:
            conn.execute(f"ALTER TABLE branches ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc):
                raise


def _migrate_to_v8(conn: sqlite3.Connection) -> None:
    """Version-8 migration: add cap_tokens column and its partial index to chunks."""
    try:
        conn.execute("ALTER TABLE chunks ADD COLUMN cap_tokens INTEGER")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_cap_tokens ON chunks(cap_tokens) WHERE cap_tokens IS NOT NULL")


def _migrate_to_v9(conn: sqlite3.Connection) -> None:
    """Version-9 migration: rebuild projects without UNIQUE on path (#221).

    Identity is the key; path is metadata that moves with the repo, so a
    uniqueness constraint on it turns a moved repo into an IntegrityError.
    Builds projects_new and renames it into place, never renaming projects
    away: since SQLite 3.26 a rename rewrites the sessions FK to follow the
    renamed table. Every id is copied verbatim so sessions.project_id stays valid.
    """
    conn.execute("""
        CREATE TABLE projects_new (
          id INTEGER PRIMARY KEY,
          path TEXT NOT NULL,
          key TEXT UNIQUE NOT NULL,
          name TEXT,
          created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        INSERT INTO projects_new (id, path, key, name, created_at)
        SELECT id, path, key, name, created_at FROM projects
    """)
    conn.execute("DROP TABLE projects")
    conn.execute("ALTER TABLE projects_new RENAME TO projects")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_projects_key ON projects(key)")


def _migrate_to_v10(conn: sqlite3.Connection) -> None:
    """Version-10 migration: add Claude Code's latest away_summary recap to branches.

    Unconditional like v3-v8, and run again after the gated rebuilds, since the
    v1/v2 rebuilds of branches don't carry these columns.
    """
    for column in ("away_summary", "away_summary_at"):
        try:
            conn.execute(f"ALTER TABLE branches ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError as exc:  # noqa: PERF203
            if "duplicate column name" not in str(exc):
                raise


def chunks_fts_exists(conn: sqlite3.Connection) -> bool:
    """Whether the exchange keyword index (chunks_fts) has been built in this database."""
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'").fetchone() is not None
    )


def chunks_fts_missing(conn: sqlite3.Connection) -> bool:
    """Whether this SQLite has fts5 but the database has no exchange keyword index yet."""
    return detect_fts_support(conn) == "fts5" and not chunks_fts_exists(conn)


def ensure_chunks_fts(conn: sqlite3.Connection) -> bool:
    """Build the exchange keyword index (chunks_fts) from existing chunks if it's missing.

    Returns True when it built the index. Filling it takes seconds on a large history
    and holds the write lock throughout, longer than other connections' busy_timeout,
    so only the background import calls this, never a hook or open_connection.

    The create and the fill share one write transaction. The index is external-content,
    and its delete trigger corrupts it when it fires for a chunk the index doesn't hold;
    in one transaction no chunk can be deleted between the trigger going in and the
    index holding every chunk. The caller must have no transaction open.
    """
    if not chunks_fts_missing(conn):
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        if chunks_fts_exists(conn):  # another process built it while this one waited for the lock
            conn.execute("COMMIT")
            return False
        for statement in CHUNKS_FTS5_STATEMENTS:
            conn.execute(statement)
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
        conn.execute("COMMIT")
    except Exception:
        # SQLite already rolled back after some errors (SQLITE_FULL, SQLITE_IOERR);
        # a ROLLBACK then would raise and hide the real cause.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return True


def _warn_if_schema_ahead(current: int) -> None:
    """Log a WARNING if the database's stored version exceeds this code's SCHEMA_VERSION.

    The migration ladder treats a database ahead of SCHEMA_VERSION the same as a
    fully-migrated one. The usual cause is an older install running against a
    database a newer one migrated; a reverted feature branch that bumped the
    version and stamped a real database looks the same — see #156.
    """
    if current <= SCHEMA_VERSION:
        return
    log.warning(
        "database schema is ahead of this code's SCHEMA_VERSION — this install is "
        "probably older than the one that last migrated the database, so upgrade it. "
        "Version-gated reshape migrations (v1/v2/v9) are skipped; guarded additive "
        "checks (v3-v8, v10) still run. Queries written for the older schema may fail",
        extra={"db_user_version": current, "code_schema_version": SCHEMA_VERSION},
    )


def describe_schema_ahead(db_path: Path) -> str:
    """Return a one-clause cause if the database at db_path is ahead of this code, else "".

    Reads through its own read-only connection rather than an open_connection one.
    A read-only connection never creates a missing database, and reading the version
    runs no schema DDL, so an ahead database whose shape makes SCHEMA_CORE fail
    still gets an answer.
    """
    try:
        with contextlib.closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
    except (sqlite3.Error, OSError):
        # Missing on a fresh install, or unreadable; open_connection and probe_db
        # own reporting an unusable database, so this check just has no answer.
        log.debug("could not read the database schema version", extra={"db_path": str(db_path)}, exc_info=True)
        return ""
    if current <= SCHEMA_VERSION:
        return ""
    return f"the database is at schema v{current}, but this install expects v{SCHEMA_VERSION}"


def _apply_migrations(
    conn: sqlite3.Connection,
    *,
    prepare: Callable[[sqlite3.Connection], object] | None = None,
    migrate_to_v1: Callable[[sqlite3.Connection], None] = _migrate_to_v1,
    migrate_to_v2: Callable[[sqlite3.Connection], None] = _migrate_to_v2,
) -> None:
    """Apply version-gated schema migrations up to SCHEMA_VERSION, atomically."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]

    _migrate_to_v3(conn)
    _migrate_to_v4(conn)
    _migrate_to_v5(conn)
    _migrate_to_v6(conn)
    _migrate_to_v7(conn)
    _migrate_to_v8(conn)
    _migrate_to_v10(conn)
    conn.commit()

    if current >= SCHEMA_VERSION:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            if current < SCHEMA_VERSION:
                # Before any migration, not just v1. Every one of these reshapes
                # a table, and a reshape reparses the schema — which fails with
                # "no such module: vec0" on a database carrying vec0 objects
                # unless the extension is loaded on this connection. A user who
                # has run embeddings has those objects, so gating this on
                # `current < 1` means it never fires again once they are past v1,
                # and the next reshaping migration makes their database
                # unopenable rather than merely unmigrated.
                if prepare is not None:
                    prepare(conn)
                if current < 1:
                    migrate_to_v1(conn)
                if current < 2:
                    migrate_to_v2(conn)
                if current < 9:
                    _migrate_to_v9(conn)
                # The v1/v2 rebuilds recreate branches without these columns.
                _migrate_to_v10(conn)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
            if current < SCHEMA_VERSION:
                log.debug("migrated schema from v%d to v%d", current, SCHEMA_VERSION)
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def open_connection(
    settings: dict | None = None,
    *,
    apply_migrations_callback: Callable[[sqlite3.Connection], None] | None = None,
) -> sqlite3.Connection:
    """Open a raw connection with schema initialization and light migrations applied."""
    db_path = get_db_path(settings)
    ensure_parent_dir(db_path)
    conn = sqlite3.connect(db_path)
    apply_base_pragmas(conn)

    # Warn before running any schema DDL: an ahead-of-code database's actual
    # structure may not match what SCHEMA_CORE expects (e.g. a column its
    # CREATE INDEX statements reference could be gone), which would raise
    # before _apply_migrations ever runs. Checking version first means the
    # warning fires even in exactly the incompatible-schema case it exists
    # to diagnose — see #156.
    _warn_if_schema_ahead(conn.execute("PRAGMA user_version").fetchone()[0])

    fts = detect_fts_support(conn)
    conn.executescript(SCHEMA_CORE)
    if fts == "fts5":
        conn.executescript(SCHEMA_FTS5)
    elif fts == "fts4":
        conn.executescript(SCHEMA_FTS4)
    conn.commit()

    (apply_migrations_callback or _apply_migrations)(conn)
    return conn
