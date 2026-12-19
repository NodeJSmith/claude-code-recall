"""Import Claude Code JSONL conversations into the SQLite memory database.

Extracts only searchable text content, skipping progress entries (90% of file size).
Detects conversation branches (from rewind) and stores each branch separately.

v3 schema: messages stored once per session, branches as separate index.
"""

import logging
import resource
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from ccrecall import ingestion_status, job_lock, run_history
from ccrecall.config import (
    DEFAULT_DB_PATH,
    get_db_path,
    is_recap_call_project,
    load_settings,
    setup_logging,
)
from ccrecall.config import JOB_KEY_IMPORT as JOB_KEY
from ccrecall.db import DEFAULT_PROJECTS_DIR, get_connection
from ccrecall.db_base import ensure_chunks_fts, is_database_locked
from ccrecall.db_vec import TRIGGER_CHUNKS_VEC_AD, vec_available
from ccrecall.file_hashing import transcript_file_hash
from ccrecall.formatting import extract_project_name, normalize_project_key
from ccrecall.hooks import import_repair
from ccrecall.hooks.backfill_query import BACKFILL_NICE_LEVEL
from ccrecall.hooks.backfill_runner import lower_scheduling_priority
from ccrecall.hooks.subprocess_utils import reclaim_memory, try_load_libc
from ccrecall.import_log_ops import has_pending_tool_content, unchanged_since_import
from ccrecall.models import LOGGER_NAME
from ccrecall.parsing import extract_session_uuid, sort_session_files
from ccrecall.project_ops import is_excluded_project, upsert_project
from ccrecall.session_ops import sync_session, sync_session_group
from ccrecall.transcript_sources import discover_project_transcript_files, is_safe_project_dir

BYTES_PER_MB = 1024 * 1024
KB_PER_MB = 1024

log = logging.getLogger(LOGGER_NAME)


def _rss_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / KB_PER_MB
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / KB_PER_MB


def get_file_hash(filepath: Path) -> str:
    """Get the import-log transcript hash for change detection."""
    return transcript_file_hash(filepath)


def import_session(
    conn: sqlite3.Connection,
    filepath: Path,
    project_id: int,
    *,
    force: bool = False,
) -> tuple[int, int]:
    """
    Import a single session JSONL file with v3 schema.
    Messages stored once, branches tracked via branch_messages.
    Returns: (branches_imported, total_message_count)

    This function is a thin adapter over session_ops.sync_session that preserves
    the (conn, filepath, project_id) calling convention used by import_project and
    the test suite.  Hash-based dedup and import_log writes are handled here.
    """
    cursor = conn.cursor()

    st = filepath.stat()
    file_size = st.st_size
    file_mtime = st.st_mtime

    # Fast path: if size + mtime match the stored values, skip without hashing.
    if not force and unchanged_since_import(cursor, filepath):
        log.debug("skip %s (%.1f MB, stat match)", filepath.name, file_size / BYTES_PER_MB)
        return -1, 0

    # Stat changed or no prior record — fall back to full hash comparison.
    log_row = cursor.execute("SELECT id, file_hash FROM import_log WHERE file_path = ?", (str(filepath),)).fetchone()
    file_hash = get_file_hash(filepath)
    if (
        log_row
        and log_row[1] is not None
        and log_row[1] == file_hash
        and not force
        and not has_pending_tool_content(cursor, filepath)
    ):
        # Content unchanged despite stat difference (e.g. touch without edit).
        # Update stored stat so the fast path works next time.
        cursor.execute(
            "UPDATE import_log SET file_size = ?, file_mtime = ? WHERE id = ?",
            (file_size, file_mtime, log_row[0]),
        )
        log.debug("skip %s (%.1f MB, hash match, stat updated)", filepath.name, file_size / BYTES_PER_MB)
        return -1, 0

    # Delegate to shared session_ops logic.
    # Pass the pre-resolved project_id via _project_id to skip a redundant
    # project upsert (import_project already handled it via upsert_project).
    new_messages = sync_session(
        conn,
        filepath,
        filepath.parent,
        file_hash=file_hash,
        _project_id=project_id,
        file_size=file_size,
        file_mtime=file_mtime,
        force=force,
    )

    if new_messages == -1:
        # sync_session returns -1 when it found an exact hash match and skipped
        return -1, 0

    # Gather branch and message counts for the return value
    session_uuid = extract_session_uuid(filepath)

    branches_imported, total_messages = _finalize_import(conn, session_uuid)
    if branches_imported == -1:
        return -1, 0

    log.debug(
        "imported %s (%.1f MB): %d branches, %d messages [RSS %.0f MB]",
        filepath.name,
        file_size / BYTES_PER_MB,
        branches_imported,
        total_messages,
        _rss_mb(),
    )
    return branches_imported, total_messages


def _finalize_import(conn: sqlite3.Connection, session_uuid: str) -> tuple[int, int]:
    """Shared post-sync bookkeeping for import_session/import_session_group.

    Tears down an all-filtered-out session (see the comment this replaces
    below) and computes ``(branches_imported, total_message_count)``, or
    ``(-1, 0)`` when there's nothing to report. Factored out so the two
    call sites (single-file and multi-file force-reimport) can't drift on
    this cleanup logic.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM sessions WHERE uuid = ?", (session_uuid,))
    session_row = cursor.fetchone()
    if not session_row:
        return -1, 0
    session_id = session_row[0]

    cursor.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,))
    total_messages = cursor.fetchone()[0]

    if total_messages == 0:
        # All of this session's content was filtered out (tool results,
        # notifications, empty text), but sync_session's find_all_branches still
        # inserted branch rows before that filtering. Tear down the FK chain
        # grandchild->child->parent (branch_messages -> branches -> sessions) so
        # the session delete doesn't trip the branches.session_id constraint.
        #
        # The branches_chunks_ad → chunks_vec_ad cascade reaches chunk_vec (a
        # vec0 virtual table). If the trigger exists and the extension isn't
        # loaded, the DELETE crashes with "no such module: vec0". Load it
        # on demand (same approach as _apply_migrations, which loads vec
        # before migration DML that triggers the same cascade).
        has_vec_cascade = (
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                (TRIGGER_CHUNKS_VEC_AD,),
            ).fetchone()
            is not None
        )
        if has_vec_cascade:
            vec_available(conn)

        cursor.execute(
            "DELETE FROM branch_messages WHERE branch_id IN (SELECT id FROM branches WHERE session_id = ?)",
            (session_id,),
        )
        cursor.execute("DELETE FROM branches WHERE session_id = ?", (session_id,))
        cursor.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return -1, 0

    cursor.execute(
        "SELECT COUNT(*) FROM branches "
        "WHERE session_id = ? AND aggregated_content IS NOT NULL AND aggregated_content != ''",
        (session_id,),
    )
    branches_imported = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM branches WHERE session_id = ?", (session_id,))
    if cursor.fetchone()[0] == 0:
        return -1, 0

    return branches_imported, total_messages


def import_session_group(
    conn: sqlite3.Connection,
    filepaths: list[Path],
    project_id: int,
) -> tuple[int, int]:
    """Force-reimport a multi-file session transcript as one merged unit.

    A parent session's transcript and its ``agent-*.jsonl`` subagent
    transcripts share one session UUID but are separate files. Reimporting
    them one at a time via ``import_session`` (as ``hooks/import_repair.py``
    used to) computes each file's branch/message links from that file's own
    entries in isolation, so a later file's ``branch_messages`` diff drops
    links that only exist via an earlier sibling file. This delegates to
    ``session_ops.sync_session_group`` instead, which parses and syncs every
    file's entries in one pass.

    Always force-processes (no skip-check — matching ``import_session``'s
    ``force=True`` mode, which is the only mode this repair-only entry point
    needs). Mirrors ``import_session``'s return shape and post-processing via
    the shared ``_finalize_import`` helper. Used by
    ``import_repair.repair_sessions()`` for multi-file candidates only —
    single-file candidates still go through ``import_session`` unchanged.
    """
    ordered = sort_session_files(filepaths)

    file_hashes: dict[Path, str] = {}
    file_stats: dict[Path, tuple[int, float]] = {}
    for target in ordered:
        st = target.stat()
        file_stats[target] = (st.st_size, st.st_mtime)
        file_hashes[target] = get_file_hash(target)

    sync_session_group(
        conn,
        ordered,
        ordered[0].parent,
        file_hashes=file_hashes,
        file_stats=file_stats,
        _project_id=project_id,
    )

    session_uuid = extract_session_uuid(ordered[0])
    branches_imported, total_messages = _finalize_import(conn, session_uuid)
    if branches_imported == -1:
        return -1, 0

    log.debug(
        "imported %s (group of %d files): %d branches, %d messages [RSS %.0f MB]",
        ordered[0].name,
        len(ordered),
        branches_imported,
        total_messages,
        _rss_mb(),
    )
    return branches_imported, total_messages


def _noop() -> None:
    pass


def _project_file_order(filepath: Path) -> tuple[str, bool, str]:
    return extract_session_uuid(filepath), filepath.name.startswith("agent-"), filepath.name


def import_project(
    conn: sqlite3.Connection,
    project_dir: Path,
    exclude_projects: list[str] | None = None,
    on_reclaim: Callable[[], None] = _noop,
) -> tuple[int, int, int]:
    """
    Import all sessions from a project directory.
    Returns: (sessions_imported, messages_imported, sessions_skipped)

    The directory recap-generation calls run in is never imported: those calls
    copy other sessions' content, so importing one would duplicate it in search.
    """
    if is_recap_call_project(project_dir):
        return 0, 0, 0

    cursor = conn.cursor()

    project_key = normalize_project_key(project_dir.name)

    # Upsert project using the JSONL-probe strategy for accurate path derivation
    project_id, used_lossy_fallback = upsert_project(cursor, project_key, project_dir=project_dir)

    # Check exclusion after we know the real project name
    cursor.execute("SELECT name FROM projects WHERE id = ?", (project_id,))
    project_row = cursor.fetchone()
    project_name = project_row[0] if project_row else extract_project_name(str(project_dir))

    if is_excluded_project(project_name, project_key, exclude_projects or [], lossy=used_lossy_fallback):
        return 0, 0, 0

    sessions_imported = 0
    messages_imported = 0
    sessions_skipped = 0
    jsonl_files_by_session: dict[str, list[Path]] = {}
    for jsonl_file in sorted(
        discover_project_transcript_files(project_dir, project_dir).files, key=_project_file_order
    ):
        if jsonl_file.name.startswith("."):
            continue
        jsonl_files_by_session.setdefault(extract_session_uuid(jsonl_file), []).append(jsonl_file)

    processed: set[Path] = set()
    for jsonl_file in [path for files in jsonl_files_by_session.values() for path in files]:
        if jsonl_file in processed:
            continue

        repair_group = has_pending_tool_content(cursor, jsonl_file)
        targets = (
            sort_session_files(jsonl_files_by_session[extract_session_uuid(jsonl_file)])
            if repair_group
            else [jsonl_file]
        )
        targets = [target for target in targets if target not in processed]
        for target in targets:
            # Skipping needs no write lock, so a known project with nothing new
            # never takes it and can't block sync or be blocked by it.
            if not repair_group and unchanged_since_import(cursor, target):
                log.debug("skip %s (stat match)", target.name)
                processed.add(target)
                sessions_skipped += 1
                continue

            # IMMEDIATE, because a deferred transaction that reads before writing
            # fails without waiting if another process commits in between. Waiting
            # here takes the lock with no read snapshot to go stale. Skipped when
            # upsert_project's write already opened the transaction.
            #
            # Explicit because a pure-SELECT upsert_project never triggers sqlite3's
            # implicit BEGIN. Without an open transaction the SAVEPOINT below becomes
            # its own top-level transaction and commits on RELEASE, breaking the
            # "transaction spans the whole project" invariant its containment
            # depends on. import_project_contained commits once per project.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")

            # Per-file containment (#170): one poison transcript must not wedge the
            # whole batch. A SAVEPOINT bounds the containment to exactly this
            # file's writes — the surrounding connection's transaction still spans
            # the whole project (committed once, by import_project_contained,
            # after import_project returns), so rolling back to the savepoint
            # discards only this file's partial work without touching
            # already-imported siblings.
            conn.execute("SAVEPOINT import_file")
            try:
                branches_count, msg_count = import_session(conn, target, project_id, force=repair_group)
            except sqlite3.OperationalError as exc:
                # Infrastructure failure (full disk, corrupt DB, incompatible schema) —
                # not a poison transcript. Treating it as one would repeat the same
                # failure for every remaining file while _run still commits and reports
                # success. Roll back this file's partial work and let it propagate so
                # the batch actually stops and the failure surfaces.
                conn.execute("ROLLBACK TO SAVEPOINT import_file")
                conn.execute("RELEASE SAVEPOINT import_file")
                if not is_database_locked(exc):
                    log.exception("Database-level failure importing %s", target)
                raise
            except Exception:
                conn.execute("ROLLBACK TO SAVEPOINT import_file")
                conn.execute("RELEASE SAVEPOINT import_file")
                # Deliberately leave import_log unwritten for this file: it will
                # be retried on every future run, which is cheap once a single
                # bad file can no longer take the whole batch down.
                log.exception("Skipping poison transcript file %s — import_session raised", target)
                processed.add(target)
                continue
            conn.execute("RELEASE SAVEPOINT import_file")
            processed.add(target)
            if branches_count == -1:
                sessions_skipped += 1
            else:
                sessions_imported += branches_count
                messages_imported += msg_count
                on_reclaim()

    if sessions_imported or sessions_skipped:
        log.debug(
            "project %s (%s): %d branches imported, %d sessions skipped [RSS %.0f MB]",
            project_name,
            project_dir.name,
            sessions_imported,
            sessions_skipped,
            _rss_mb(),
        )

    return sessions_imported, messages_imported, sessions_skipped


class ProjectFailed(NamedTuple):
    """A project import that was rolled back. ``locked``: another process outlasted busy_timeout."""

    locked: bool


def import_project_contained(
    conn: sqlite3.Connection,
    project_dir: Path,
    exclude_projects: list[str] | None,
    on_reclaim: Callable[[], None] = _noop,
) -> tuple[int, int, int] | ProjectFailed:
    """Import and commit one project; return ProjectFailed if it failed and was rolled back.

    One bad project must not block every project that sorts after it. On any
    exception other than sqlite3.OperationalError (an infrastructure failure
    that would repeat for every project), roll the project's whole transaction
    back — including its import_log rows, so it is retried next run — log it,
    and return ProjectFailed. A locked database gets the same treatment: another process
    outlasted busy_timeout, which isn't a fault and can clear before the next
    project. The rollback is required, not tidy-up: import_project only
    opens its own BEGIN when no transaction is open, so without it the next
    project would join this one's failed transaction.
    """
    try:
        result = import_project(conn, project_dir, exclude_projects, on_reclaim)
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if not is_database_locked(exc):
            raise
        log.warning(
            "database locked; rolled back this project and continuing with the remaining projects",
            extra={"project_key": normalize_project_key(project_dir.name), "project_dir": str(project_dir)},
        )
        return ProjectFailed(locked=True)
    except Exception:
        conn.rollback()
        log.exception(
            "project import failed; rolled back and continuing with the remaining projects",
            extra={"project_key": normalize_project_key(project_dir.name), "project_dir": str(project_dir)},
        )
        return ProjectFailed(locked=False)
    return result


def run(
    *,
    db: Path = DEFAULT_DB_PATH,
    projects_dir: Path = DEFAULT_PROJECTS_DIR,
    project: str | None = None,
    verbose: bool = False,
    repair_gaps: bool = False,
) -> None:
    """Import Claude Code conversations into the memory DB.

    Exits non-zero when any project import or gap repair failed.
    """
    try:
        total_failures = _run(
            db=db, projects_dir=projects_dir, project=project, verbose=verbose, repair_gaps=repair_gaps
        )
    except (sqlite3.Error, OSError):
        # The CLI's error boundary (cli.launcher) logs these with a traceback and
        # prints one line, so logging here too would put every traceback in the log twice.
        raise
    except Exception:
        # Top-level catch (#170): this process is detached and spawned with
        # stdout/stderr redirected to DEVNULL (see memory_setup._spawn_background),
        # so an exception reaching here would otherwise exit the process with
        # no trace anywhere. Per-file containment in import_project/import_session
        # is the primary defense; this is the backstop for anything outside that
        # loop (e.g. a failure setting up the connection or scanning projects_dir).
        # log uses LOGGER_NAME, the same logger _run's setup_logging() call
        # already attached the ccrecall-import.log rotating handler to, so this
        # still lands in the log even though _run itself failed.
        log.exception("Import process failed with an uncaught exception")
        raise
    if total_failures:
        raise SystemExit(1)


def report_repair(logger: logging.Logger, candidate_count: int, counts: import_repair.RepairCounts) -> None:
    """Print and log what a repair batch did, whether it finished or aborted."""
    repaired, messages, failed, unrepairable = (
        counts.repaired,
        counts.messages_recovered,
        counts.failed,
        counts.unrepairable,
    )
    summary = f"Repaired {repaired} session(s), recovered {messages} message(s)"
    if unrepairable:
        summary += f", {unrepairable} could not be repaired (source transcript is missing the required message(s))"
    if failed:
        summary += f", {failed} failed — see ccrecall-import.log"
    print(summary)
    # The SessionStart-spawned import has stdout on DEVNULL, so the log is
    # the only record of this summary.
    logger.log(
        logging.WARNING if failed or unrepairable else logging.INFO,
        "repair complete: %d candidates, %d repaired, %d messages recovered, %d unrepairable, %d failed",
        candidate_count,
        repaired,
        messages,
        unrepairable,
        failed,
    )


def run_repair(
    conn: sqlite3.Connection, logger: logging.Logger, on_reclaim: Callable[[], None], db_path: Path
) -> tuple[int, int]:
    """Find and repair gapped sessions, report and record the outcome.

    Returns ``(failed, locked)``: how many repairs failed, and how many of those
    hit a locked database. A repair that completed with no failures replaces
    the unfixable-sessions file; any other run only adds to it, since a session
    that failed this run wasn't re-tested and keeps its earlier entry.
    """
    with run_history.record_run(db_path, run_history.KIND_REPAIR) as recorder:
        try:
            candidates = ingestion_status.find_repairable_sessions(conn)
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if not is_database_locked(exc):
                raise
            # The scan writes ok verdicts, so it can lose a lock wait too. It commits
            # them in batches, so the next run resumes instead of starting over.
            print("Skipped gap repair: database is locked — the next import retries it")
            logger.warning("Gap repair skipped — database locked during the candidate scan")
            recorder.finish(run_history.OUTCOME_FAILED, run_history.REASON_DATABASE_BUSY)
            return 1, 1  # counts as a failure so the run exits non-zero

        try:
            counts = import_repair.repair_sessions(conn, candidates, on_reclaim=on_reclaim)
        except import_repair.RepairAborted as aborted_exc:
            report_repair(logger, len(candidates), aborted_exc.counts)
            if aborted_exc.counts.unfixable:
                run_history.write_unfixable(db_path, dict(aborted_exc.counts.unfixable), replace=False)
            raise
        report_repair(logger, len(candidates), counts)
        run_history.write_unfixable(db_path, dict(counts.unfixable), replace=counts.failed == 0)
        if counts.failed:
            busy = counts.locked == counts.failed
            recorder.finish(
                run_history.OUTCOME_PARTIAL,
                run_history.REASON_DATABASE_BUSY if busy else run_history.REASON_ERROR,
            )
        else:
            recorder.finish(run_history.OUTCOME_OK)
        return counts.failed, counts.locked


def _run(
    *,
    db: Path,
    projects_dir: Path,
    project: str | None,
    verbose: bool,
    repair_gaps: bool,
) -> int:
    """Run the import under the import job lock and return ``total_failures``.

    ``total_failures`` counts failed or rejected projects, failed gap repairs, and a failed
    exchange keyword index build. Only one import runs at a time: when another holds the
    lock, this one skips (0).
    """
    settings = load_settings()
    logger = setup_logging(settings, process_name="import", verbose=verbose)

    # A spawned child adopts the lock its spawner handed over (see job_lock.spawn).
    lock = job_lock.acquire(JOB_KEY, scope=job_lock.import_scope(repair_gaps=repair_gaps, db=db))
    if lock is None:
        print("ccrecall import: another import is already running — skipping this run")
        logger.info("Import skipped — another import holds the import job lock")
        return 0
    with lock:
        return import_locked(
            settings, logger, db=db, projects_dir=projects_dir, project=project, repair_gaps=repair_gaps
        )


def build_chunks_fts(conn: sqlite3.Connection, logger: logging.Logger) -> tuple[int, int]:
    """Build the exchange keyword index if it's missing; returns (failures, lock_failures).

    search-messages runs vector-only until the index exists, so a failed build doesn't
    abort the import. It counts as a failure, though: the run records a partial import,
    which doctor and the SessionStart alert report, and the next import retries.
    """
    try:
        built = ensure_chunks_fts(conn)
    except sqlite3.OperationalError as exc:
        if is_database_locked(exc):
            logger.warning("exchange keyword index build skipped: database busy; the next import retries")
            return 1, 1
        logger.exception("building the exchange keyword index failed")
        return 1, 0
    except sqlite3.Error:
        logger.exception("building the exchange keyword index failed")
        return 1, 0
    if built:
        logger.info("built the exchange keyword index (chunks_fts)")
    return 0, 0


def import_locked(
    settings: dict,
    logger: logging.Logger,
    *,
    db: Path,
    projects_dir: Path,
    project: str | None,
    repair_gaps: bool,
) -> int:
    """The import itself; the caller holds the import job lock."""
    # Repair scans every transcript, usually spawned at SessionStart next to the
    # session that just started, so yield under CPU contention like the backfills.
    if repair_gaps:
        lower_scheduling_priority(BACKFILL_NICE_LEVEL)

    if db != DEFAULT_DB_PATH:
        settings["db_path"] = str(db)
    db_path = get_db_path(settings)
    exclude_projects = settings.get("exclude_projects", [])

    with run_history.record_run(db_path, run_history.KIND_IMPORT) as recorder:
        total_sessions = 0
        total_messages = 0
        total_skipped = 0
        project_failures = 0
        lock_failures = 0
        repair_failures = 0
        index_failures = 0
        finished = False
        project_rejected = False  # --project named a missing or unsafe directory

        t_start = time.monotonic()

        # load_vec=True so the chunks_vec_ad cascade trigger works during empty-session
        # cleanup (DELETE FROM branches fires triggers that touch chunk_vec).
        try:
            with get_connection(settings, load_vec=True) as conn:
                t_conn = time.monotonic()
                logger.debug("connection opened in %.2fs", t_conn - t_start)
                index_failures, index_lock_failures = build_chunks_fts(conn, logger)
                lock_failures += index_lock_failures

                libc = try_load_libc()
                t_gc_total = 0.0

                def _reclaim() -> None:
                    nonlocal t_gc_total
                    t0 = time.monotonic()
                    reclaim_memory(libc)
                    t_gc_total += time.monotonic() - t0

                if project:
                    project_dir = projects_dir / project
                    if not project_dir.exists():
                        print(f"Project not found: {project_dir}")
                        project_rejected = True
                    elif not is_safe_project_dir(project_dir, projects_dir):
                        print(f"Unsafe project path: {project_dir}")
                        project_rejected = True
                    else:
                        project_counts = import_project_contained(conn, project_dir, exclude_projects, _reclaim)
                        if isinstance(project_counts, ProjectFailed):
                            project_failures += 1
                            lock_failures += project_counts.locked
                            print(f"Failed to import {project} — see ccrecall-import.log")
                        else:
                            sessions, messages, skipped = project_counts
                            total_sessions += sessions
                            total_messages += messages
                            total_skipped += skipped
                            print(f"Imported {project}: {sessions} branches, {messages} messages")
                else:
                    t_import_total = 0.0
                    project_count = 0

                    for project_dir in sorted(projects_dir.iterdir()):
                        if project_dir.is_symlink() or not project_dir.is_dir() or project_dir.name.startswith("."):
                            continue

                        project_count += 1
                        t0 = time.monotonic()
                        project_counts = import_project_contained(conn, project_dir, exclude_projects, _reclaim)
                        t_import_total += time.monotonic() - t0

                        if isinstance(project_counts, ProjectFailed):
                            project_failures += 1
                            lock_failures += project_counts.locked
                            print(f"Failed to import {project_dir.name} — see ccrecall-import.log")
                            continue

                        sessions, messages, skipped = project_counts
                        total_sessions += sessions
                        total_messages += messages
                        total_skipped += skipped

                        if sessions > 0 or messages > 0:
                            print(f"Imported {project_dir.name}: {sessions} branches, {messages} messages")

                    logger.debug(
                        "timing: %d projects, import+commit=%.2fs, gc=%.2fs",
                        project_count,
                        t_import_total,
                        t_gc_total,
                    )

                if repair_gaps:
                    repair_failures, repair_lock_failures = run_repair(conn, logger, _reclaim, db_path)
                    lock_failures += repair_lock_failures

            finished = True
        finally:
            t_end = time.monotonic()
            logger.debug("total wall time: %.2fs", t_end - t_start)
            # Log as well as print: the SessionStart-spawned import has stdout on DEVNULL.
            logger.log(
                logging.INFO if finished else logging.ERROR,
                "Import %s: %s branches, %s messages",
                "complete" if finished else "aborted",
                total_sessions,
                total_messages,
            )
            totals_line = (
                f"\nTotal: {total_sessions} branches, {total_messages} messages imported ({total_skipped} unchanged)"
            )
            if project_failures:
                totals_line += f", {project_failures} project(s) failed — see ccrecall-import.log"
            if index_failures:
                totals_line += ", exchange keyword index build failed — see ccrecall-import.log"
            if not finished:
                totals_line += ", aborted early — see ccrecall-import.log"
            print(totals_line)

        if db_path.exists():
            db_size = db_path.stat().st_size
            print(f"Database size: {db_size / BYTES_PER_MB:.2f} MB")

        total_failures = repair_failures + project_failures + index_failures
        if project_rejected:
            recorder.finish(run_history.OUTCOME_FAILED, run_history.REASON_ERROR)
        elif total_failures:
            busy = lock_failures == total_failures
            recorder.finish(
                run_history.OUTCOME_PARTIAL,
                run_history.REASON_DATABASE_BUSY if busy else run_history.REASON_ERROR,
            )
        else:
            recorder.finish(run_history.OUTCOME_OK)
    # A rejected --project is a failure too, so the exit code agrees with the record.
    return total_failures + int(project_rejected)
