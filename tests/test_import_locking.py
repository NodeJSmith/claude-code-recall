"""How `ccrecall import` behaves when another process is using the database (#233)."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import locked_error, make_jsonl_entry, seed_stale_tail_session, write_jsonl

from ccrecall import job_lock, run_history
from ccrecall.config import JOB_KEY_IMPORT
from ccrecall.db import get_connection
from ccrecall.db_base import chunks_fts_exists
from ccrecall.hooks import import_conversations, import_repair
from ccrecall.hooks.import_conversations import ProjectFailed, import_project_contained, run
from ccrecall.hooks.import_repair import repair_sessions
from ccrecall.import_log_ops import import_log_source_index
from ccrecall.ingestion_status import find_repairable_sessions
from ccrecall.schema import detect_fts_support

PROJECT_KEY = "-Users-sam-project"


def write_session(project_dir: Path, name: str) -> Path:
    filepath = project_dir / f"{name}.jsonl"
    write_jsonl(
        filepath,
        [
            make_jsonl_entry(f"{name}-u1", None, "2026-01-01T10:00:00Z", "user", "first question"),
            make_jsonl_entry(f"{name}-a1", f"{name}-u1", "2026-01-01T10:00:01Z", "assistant", "first answer"),
        ],
    )
    return filepath


@pytest.fixture
def db_conn(tmp_path) -> Iterator[sqlite3.Connection]:
    """A real on-disk WAL database, since locking can't be reproduced on :memory:.

    No busy_timeout, so a test that hits a lock fails at once instead of waiting.
    """
    with get_connection({"db_path": str(tmp_path / "memory.db")}) as conn:
        conn.execute("PRAGMA busy_timeout = 0")
        yield conn


@pytest.fixture
def competitor(tmp_path, db_conn) -> Iterator[sqlite3.Connection]:
    """A second connection, standing in for another process's writes."""
    conn = sqlite3.connect(tmp_path / "memory.db", isolation_level=None, timeout=0)
    yield conn
    conn.close()


@pytest.fixture
def project_dir(tmp_path) -> Path:
    path = tmp_path / "projects" / PROJECT_KEY
    path.mkdir(parents=True)
    return path


def imported_sessions(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT uuid FROM sessions")}


def test_commit_by_another_process_during_the_scan_does_not_fail_the_import(
    db_conn, competitor, project_dir, monkeypatch
):
    """A commit between the import's reads and its first write must not fail the import.

    In a deferred transaction that write would fail at once on a stale read snapshot.

    has_pending_tool_content is the first read after upsert_project, so it marks
    that window. The inserted row is arbitrary: only the other process's commit matters.
    """
    write_session(project_dir, "sess-known")
    assert not isinstance(import_project_contained(db_conn, project_dir, None), ProjectFailed)
    write_session(project_dir, "sess-new")

    real_check = import_conversations.has_pending_tool_content
    commits = []

    def commit_once_then_check(cursor, filepath):
        if not commits:
            commits.append(filepath)
            competitor.execute(
                "INSERT INTO projects (path, key, name) VALUES ('/elsewhere', '-elsewhere', 'elsewhere')"
            )
        return real_check(cursor, filepath)

    monkeypatch.setattr(import_conversations, "has_pending_tool_content", commit_once_then_check)

    assert not isinstance(import_project_contained(db_conn, project_dir, None), ProjectFailed)
    assert commits, "the competing commit must actually have happened"
    assert imported_sessions(db_conn) == {"sess-known", "sess-new"}


def test_unchanged_project_imports_while_another_process_holds_the_write_lock(db_conn, competitor, project_dir):
    """A project with nothing new has nothing to write, so it must not need the lock."""
    write_session(project_dir, "sess-known")
    assert not isinstance(import_project_contained(db_conn, project_dir, None), ProjectFailed)

    competitor.execute("BEGIN IMMEDIATE")
    try:
        assert import_project_contained(db_conn, project_dir, None) == (0, 0, 1)
    finally:
        competitor.execute("ROLLBACK")


def test_locked_project_fails_alone_and_imports_on_the_next_run(db_conn, competitor, project_dir):
    """Running out of busy_timeout costs that project, not the rest of the run."""
    write_session(project_dir, "sess-new")

    competitor.execute("BEGIN IMMEDIATE")
    try:
        assert import_project_contained(db_conn, project_dir, None) == ProjectFailed(locked=True)
    finally:
        competitor.execute("ROLLBACK")

    assert not db_conn.in_transaction
    assert imported_sessions(db_conn) == set()

    assert not isinstance(import_project_contained(db_conn, project_dir, None), ProjectFailed)
    assert imported_sessions(db_conn) == {"sess-new"}


def test_other_database_errors_still_abort_a_project_import(db_conn, project_dir, monkeypatch):
    write_session(project_dir, "sess-new")

    def disk_full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(import_conversations, "import_session", disk_full)

    with pytest.raises(sqlite3.OperationalError, match="disk is full"):
        import_project_contained(db_conn, project_dir, None)


def seed_two_repair_candidates(memory_db, project_id, tmp_path) -> list:
    for uuid in ("sess-first", "sess-second"):
        seed_stale_tail_session(memory_db, project_id, tmp_path / f"{uuid}.jsonl", uuid=uuid)
    candidates = find_repairable_sessions(memory_db, sources=import_log_source_index(memory_db.cursor()))
    assert {c[0] for c in candidates} == {"sess-first", "sess-second"}
    return candidates


def fail_first_session(monkeypatch, error: Exception) -> None:
    real_import = import_conversations.import_session
    calls = []

    def fail_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise error
        return real_import(*args, **kwargs)

    monkeypatch.setattr(import_conversations, "import_session", fail_once)


def test_locked_repair_candidate_is_counted_failed_and_the_batch_continues(
    memory_db, project_id, tmp_path, monkeypatch
):
    candidates = seed_two_repair_candidates(memory_db, project_id, tmp_path)
    fail_first_session(monkeypatch, locked_error())

    counts = repair_sessions(memory_db, candidates)
    assert counts[:4] == (1, 1, 1, 0)
    assert counts.locked == 1, "the lock failure is told apart from other failures"


def test_other_database_errors_abort_the_repair_batch_with_its_counts(memory_db, project_id, tmp_path, monkeypatch):
    candidates = seed_two_repair_candidates(memory_db, project_id, tmp_path)
    real_import = import_conversations.import_session
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database or disk is full")
        return real_import(*args, **kwargs)

    monkeypatch.setattr(import_conversations, "import_session", fail_second)

    messages_before = memory_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    with pytest.raises(import_repair.RepairAborted, match="disk is full") as excinfo:
        repair_sessions(memory_db, candidates)

    assert excinfo.value.counts[:4] == (1, 1, 0, 0)
    # What get_connection does when the abort propagates. The reported work must survive.
    memory_db.rollback()
    assert memory_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == messages_before + 1


class TestRun:
    """Whole runs: the overlap guard and the summary. Projects import in sorted order."""

    @pytest.fixture
    def projects_dir(self, tmp_path) -> Path:
        path = tmp_path / "projects"
        for key in ("-aaa-first", "-zzz-second"):
            (path / key).mkdir(parents=True)
            write_session(path / key, f"sess{key}")
        return path

    @pytest.fixture(autouse=True)
    def shared_connection(self, memory_db, monkeypatch) -> None:
        @contextmanager
        def fake_connection(*_args, **_kwargs):
            yield memory_db

        monkeypatch.setattr(import_conversations, "get_connection", fake_connection)
        monkeypatch.setattr(import_conversations, "lower_scheduling_priority", lambda _level: None)

    def test_import_builds_a_missing_exchange_keyword_index(self, memory_db, tmp_path, projects_dir):
        """The background import is where chunks_fts gets built, since filling it is too slow for a hook."""
        if detect_fts_support(memory_db) != "fts5":
            pytest.skip("FTS5 not available")
        for name in ("chunks_fts_ai", "chunks_fts_ad", "chunks_fts_au"):
            memory_db.execute(f"DROP TRIGGER {name}")
        memory_db.execute("DROP TABLE chunks_fts")
        memory_db.commit()

        run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert chunks_fts_exists(memory_db)

    def test_plain_import_skips_while_another_import_runs(
        self, memory_db, tmp_path, projects_dir, capsys, hold_job_lock
    ):
        holder = hold_job_lock(JOB_KEY_IMPORT)

        run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert "another import is already running" in capsys.readouterr().out
        assert imported_sessions(memory_db) == set()
        state = job_lock.probe(JOB_KEY_IMPORT)
        assert state is not None
        assert (state.running, state.pid) == (True, holder), "run() must not touch a lock it did not acquire"

    def test_plain_import_holds_the_lock_with_its_scope_then_releases(
        self, memory_db, tmp_path, projects_dir, monkeypatch
    ):
        seen: list[job_lock.JobState | None] = []
        real_import = import_conversations.import_project_contained

        def probing_import(*args, **kwargs):
            seen.append(job_lock.probe(JOB_KEY_IMPORT))
            return real_import(*args, **kwargs)

        monkeypatch.setattr(import_conversations, "import_project_contained", probing_import)

        run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert imported_sessions(memory_db) == {"sess-aaa-first", "sess-zzz-second"}
        assert seen[0] is not None
        assert seen[0].running
        assert seen[0].scope == {"repair_gaps": False, "db": str((tmp_path / "memory.db").resolve())}
        assert job_lock.probe(JOB_KEY_IMPORT) is None

    def test_aborted_run_still_reports_what_it_imported(self, tmp_path, projects_dir, monkeypatch, capsys):
        real_import = import_conversations.import_session

        def fail_on_second_project(conn, filepath, project_id, *, force=False):
            if filepath.parent.name == "-zzz-second":
                raise sqlite3.OperationalError("database or disk is full")
            return real_import(conn, filepath, project_id, force=force)

        monkeypatch.setattr(import_conversations, "import_session", fail_on_second_project)

        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        out = capsys.readouterr().out
        assert "Total: 1 branches, 2 messages imported" in out
        assert "aborted" in out

    def test_aborted_repair_still_reports_what_it_repaired(self, tmp_path, projects_dir, monkeypatch, capsys):
        def abort_after_one(_conn, candidates, on_reclaim):
            raise import_repair.RepairAborted("database or disk is full", import_repair.RepairCounts(1, 3, 0, 0))

        monkeypatch.setattr(import_repair, "repair_sessions", abort_after_one)
        monkeypatch.setattr(import_conversations.ingestion_status, "find_repairable_sessions", lambda _conn: [])

        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert "Repaired 1 session(s), recovered 3 message(s)" in capsys.readouterr().out

    def test_locked_repair_scan_skips_repair_and_reports_it(self, tmp_path, projects_dir, monkeypatch, capsys):
        def locked_scan(_conn):
            raise locked_error()

        monkeypatch.setattr(import_conversations.ingestion_status, "find_repairable_sessions", locked_scan)

        with pytest.raises(SystemExit) as excinfo:
            run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert excinfo.value.code == 1
        out = capsys.readouterr().out
        assert "Skipped gap repair" in out
        assert "Total: 2 branches, 4 messages imported" in out

    def test_locked_project_is_reported_and_later_projects_still_import(
        self, memory_db, tmp_path, projects_dir, monkeypatch, capsys
    ):
        real_import = import_conversations.import_session

        def lock_first_project(conn, filepath, project_id, *, force=False):
            if filepath.parent.name == "-aaa-first":
                raise locked_error()
            return real_import(conn, filepath, project_id, force=force)

        monkeypatch.setattr(import_conversations, "import_session", lock_first_project)

        with pytest.raises(SystemExit) as excinfo:
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert excinfo.value.code == 1
        assert imported_sessions(memory_db) == {"sess-zzz-second"}
        out = capsys.readouterr().out
        assert "Failed to import -aaa-first" in out
        assert "1 project(s) failed" in out


class TestRunRecording:
    """Each import, and each repair inside it, leaves one record beside the database (#234)."""

    projects_dir = TestRun.projects_dir
    shared_connection = TestRun.shared_connection

    def last(self, tmp_path, kind):
        return run_history.read_runs(tmp_path / "memory.db")[kind]["last"]

    def test_clean_import_records_ok(self, tmp_path, projects_dir):
        run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert self.last(tmp_path, "import")["outcome"] == "ok"
        assert "repair" not in run_history.read_runs(tmp_path / "memory.db")

    def test_repair_gaps_records_import_and_repair(self, tmp_path, projects_dir):
        run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert self.last(tmp_path, "import")["outcome"] == "ok"
        assert self.last(tmp_path, "repair")["outcome"] == "ok"

    def test_skipped_import_records_nothing(self, tmp_path, projects_dir, hold_job_lock):
        hold_job_lock(JOB_KEY_IMPORT)

        run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        assert run_history.read_runs(tmp_path / "memory.db") == {}

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (sqlite3.OperationalError("disk I/O error"), "error"),
            (locked_error(), "database_busy"),
        ],
    )
    def test_failed_keyword_index_build_records_a_partial_import(
        self, tmp_path, projects_dir, monkeypatch, error, reason
    ):
        """A build that keeps failing must show up in doctor, not leave search vector-only in silence."""

        def _fail(_conn):
            raise error

        monkeypatch.setattr(import_conversations, "ensure_chunks_fts", _fail)
        with pytest.raises(SystemExit):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        last = self.last(tmp_path, "import")
        assert (last["outcome"], last["reason"]) == ("partial", reason)

    def test_only_lock_failures_record_partial_database_busy(self, tmp_path, projects_dir, monkeypatch):
        real_import = import_conversations.import_session

        def lock_first_project(conn, filepath, project_id, *, force=False):
            if filepath.parent.name == "-aaa-first":
                raise locked_error()
            return real_import(conn, filepath, project_id, force=force)

        monkeypatch.setattr(import_conversations, "import_session", lock_first_project)

        with pytest.raises(SystemExit):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        last = self.last(tmp_path, "import")
        assert (last["outcome"], last["reason"]) == ("partial", "database_busy")

    def test_any_other_failure_records_partial_error(self, tmp_path, projects_dir, monkeypatch):
        real_import = import_conversations.import_project

        def break_first_project(conn, project_dir, *args, **kwargs):
            if project_dir.name == "-aaa-first":
                raise ValueError("bad project")
            return real_import(conn, project_dir, *args, **kwargs)

        monkeypatch.setattr(import_conversations, "import_project", break_first_project)

        with pytest.raises(SystemExit):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        last = self.last(tmp_path, "import")
        assert (last["outcome"], last["reason"]) == ("partial", "error")

    def test_aborted_import_records_failed(self, tmp_path, projects_dir, monkeypatch):
        def full_disk(*_args, **_kwargs):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(import_conversations, "import_session", full_disk)

        with pytest.raises(sqlite3.OperationalError):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir)

        last = self.last(tmp_path, "import")
        assert (last["outcome"], last["reason"]) == ("failed", "error")

    def test_locked_repair_scan_records_a_busy_repair(self, tmp_path, projects_dir, monkeypatch):
        def locked_scan(_conn):
            raise locked_error()

        monkeypatch.setattr(import_conversations.ingestion_status, "find_repairable_sessions", locked_scan)

        with pytest.raises(SystemExit):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        repair = self.last(tmp_path, "repair")
        assert (repair["outcome"], repair["reason"]) == ("failed", "database_busy")
        assert self.last(tmp_path, "import")["reason"] == "database_busy"

    def test_completed_repair_replaces_the_unfixable_list(self, tmp_path, projects_dir, monkeypatch):
        run_history.write_unfixable(tmp_path / "memory.db", {"old": "fp"}, replace=True)

        def one_unfixable(_conn, _candidates, on_reclaim):
            return import_repair.RepairCounts(0, 0, 0, 1, unfixable=(("sess-x", "fp-x"),))

        monkeypatch.setattr(import_repair, "repair_sessions", one_unfixable)

        run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert run_history.read_unfixable(tmp_path / "memory.db") == {"sess-x": "fp-x"}

    def test_repair_with_failures_only_adds_to_the_unfixable_list(self, tmp_path, projects_dir, monkeypatch):
        # A session that failed this run wasn't re-tested, so its earlier entry must survive.
        run_history.write_unfixable(tmp_path / "memory.db", {"old": "fp"}, replace=True)

        def one_failed(_conn, _candidates, on_reclaim):
            return import_repair.RepairCounts(0, 0, 1, 1, locked=1, unfixable=(("sess-x", "fp-x"),))

        monkeypatch.setattr(import_repair, "repair_sessions", one_failed)

        with pytest.raises(SystemExit):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert run_history.read_unfixable(tmp_path / "memory.db") == {"old": "fp", "sess-x": "fp-x"}

    def test_aborted_repair_only_adds_to_the_unfixable_list(self, tmp_path, projects_dir, monkeypatch):
        run_history.write_unfixable(tmp_path / "memory.db", {"old": "fp"}, replace=True)

        def abort(_conn, _candidates, on_reclaim):
            counts = import_repair.RepairCounts(0, 0, 0, 1, unfixable=(("sess-x", "fp-x"),))
            raise import_repair.RepairAborted("database or disk is full", counts)

        monkeypatch.setattr(import_repair, "repair_sessions", abort)

        with pytest.raises(sqlite3.OperationalError):
            run(db=tmp_path / "memory.db", projects_dir=projects_dir, repair_gaps=True)

        assert run_history.read_unfixable(tmp_path / "memory.db") == {"old": "fp", "sess-x": "fp-x"}
        assert self.last(tmp_path, "repair")["outcome"] == "failed"
