#!/usr/bin/env python3
"""Retrieval benchmark for ccrecall, built from real recall lookups in past transcripts.

`mine` scans Claude Code transcripts for user turns where an agent ran `ccrecall search` or
`search-messages`, one of those searches returned a session, and the agent then opened it
(`tail <handle>` / `recent --session <handle>`). Each becomes a case: the user's question,
the agent's queries in order, the session it opened (the target), and when it was asked.

`run` replays every case against the current database and reports hit@k and MRR for the
target. It replays the agent's first query, its queries up to the one that first surfaced
the target, and the raw question as a query. Every replay is limited to sessions started
before the question was asked. Ranks leave out the session that asked unless a row says
otherwise. Per-case ranks are saved so `--compare` can show which cases moved.

Read the numbers as relative, for comparing two versions of search, not as absolute quality:
- Only lookups that succeeded become cases, so lookups the agent gave up on are missing.
- The replay is "as of" the question only by session start time. A target session's stored
  text includes anything it said after the question was asked.
- Replays ask for at least RANK_DEPTH results, not the agent's 5. The vector overfetch window scales
  with that, so fused ranks can differ slightly from what the agent saw.

Cases hold the user's own prompts, so they live under ~/.ccrecall/bench/ and never in the
repo. A case can be dropped from runs by hand-editing it to add "skip": true.
"""

import json
import re
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter
from whenever import Instant

from ccrecall.config import DEFAULT_PROJECTS_DIR, RUNTIME_DIR, load_settings
from ccrecall.content import extract_text_content
from ccrecall.dates import parse_instant, validate_date_boundaries
from ccrecall.db import get_connection, parse_project_filter
from ccrecall.db_vec import chunk_vec_queryable
from ccrecall.embeddings import model_available
from ccrecall.parsing import parse_jsonl_file
from ccrecall.schema import detect_fts_support
from ccrecall.search_conversations import search_messages, search_sessions
from ccrecall.search_query import ScopeFilter
from ccrecall.tail_pending import tool_use_blocks, typed_instruction

BENCH_DIR = RUNTIME_DIR / "bench"
DEFAULT_CASES = BENCH_DIR / "cases.jsonl"
RUNS_DIR = BENCH_DIR / "runs"

RANK_DEPTH = 20
MESSAGE_FETCH = RANK_DEPTH * 5
QUESTION_QUERY_CHARS = 300
SEARCH_MODES = ("search", "search-messages")
# Sessions run from a scratch dir are automated jobs (digests, test harnesses), not lookups.
SCRATCH_CWD_PREFIX = "/tmp/"  # noqa: S108 - matched against a path, nothing is written there

CCR_CALL = re.compile(r"\bccrecall\s+(?:--json\s+)?(search-messages|search|recent|tail)\b([^;&|\n]*)")
HANDLE = re.compile(r"\b([0-9a-f]{8})(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?\b")
CLI_ERROR = re.compile(r"(╭─ Error|Unknown option|Invalid value|Traceback|Usage: ccrecall)")
REDIRECT = re.compile(r"^\d*>")
DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Every flag `search` / `search-messages` accept. A command using any other flag is one the
# replay can't reproduce faithfully, so its query is dropped rather than guessed at.
SCOPE_FLAGS = {
    "--project": "project",
    "--path": "path",
    "--after": "after",
    "--before": "before",
    "--session": "session",
}
QUERY_FLAGS = {"--query", "-q"}
IGNORED_VALUE_FLAGS = {"--max-results", "-n", "--db"}
IGNORED_BOOL_FLAGS = {"--verbose", "-v", "--json", "--include-notifications", "--debug", "-d"}

app = App(help="Benchmark ccrecall search against real past recall lookups.")


def result_texts(path: Path) -> dict[str, tuple[str, bool]]:
    """Each tool_use_id's result text and error flag, so a step can be built complete in one go."""
    results = {}
    for entry in parse_jsonl_file(path):
        content = (entry.get("message") or {}).get("content")
        for block in content if entry.get("type") == "user" and isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = extract_text_content(block.get("content"))[0]
                results[block.get("tool_use_id")] = (text, bool(block.get("is_error")))
    return results


def make_step(command: str, result: tuple[str, bool] | None) -> dict:
    """One Bash call's ccrecall subcommands, plus the session handles its output listed, in order.

    A call that failed with a CLI error and printed no handles is marked so it isn't replayed:
    the agent didn't get results from it either.
    """
    out, is_error = result or ("", False)
    return {
        "command": command,
        "calls": CCR_CALL.findall(command),
        "handles": list(dict.fromkeys(HANDLE.findall(out))),
        "failed": is_error or bool(CLI_ERROR.search(out[:3000])),
    }


def iter_episodes(path: Path) -> Iterator[dict]:
    """Yield each user turn in a transcript that ran a ccrecall command, with its steps in order."""
    results = result_texts(path)
    prompt, prompt_at, episode = "", None, None
    for entry in parse_jsonl_file(path):
        typed = typed_instruction(entry)
        if typed is not None:
            if episode:
                yield episode
            prompt, prompt_at, episode = typed, entry.get("timestamp"), None
            continue
        for block in tool_use_blocks(entry, "Bash"):
            command = (block.get("input") or {}).get("command")
            if not isinstance(command, str) or not CCR_CALL.search(command):
                continue
            if episode is None:
                episode = {
                    "session": path.stem,
                    "cwd": entry.get("cwd") or "",
                    "asked_at": prompt_at or entry.get("timestamp"),
                    "prompt": prompt,
                    "steps": [],
                }
            episode["steps"].append(make_step(command, results.get(block.get("id"))))
    if episode:
        yield episode


def parse_query(args: str) -> dict | None:
    """The query and scope of one `ccrecall search` call's arguments, or None if it can't be replayed."""
    try:
        tokens = shlex.split(args)
    except ValueError:
        return None
    parsed: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if REDIRECT.match(tok):
            break
        flag, eq, inline_value = tok.partition("=")
        value = inline_value if eq else (tokens[i + 1] if i + 1 < len(tokens) else None)
        step = 1 if eq else 2
        if flag in SCOPE_FLAGS and value is not None:
            parsed[SCOPE_FLAGS[flag]] = value
            i += step
        elif flag in QUERY_FLAGS and value is not None:
            parsed["query"] = value
            i += step
        elif flag in IGNORED_VALUE_FLAGS:
            i += step
        elif tok == "--keyword-only":
            parsed["keyword_only"] = True
            i += 1
        elif tok in IGNORED_BOOL_FLAGS:
            i += 1
        elif tok.startswith("-"):
            return None
        elif "query" not in parsed:
            parsed["query"] = tok
            i += 1
        else:
            return None
    query = parsed.get("query", "")
    if not query.strip() or "$" in query:
        return None
    try:
        validate_date_boundaries(parsed.get("before"), parsed.get("after"))
    except ValueError:
        return None  # the CLI rejected these dates too, so the agent got no results from it
    return parsed


def opens_session(sub: str, args: str) -> bool:
    return sub == "tail" or (sub == "recent" and "--session" in args)


def opened_handle(steps: list[dict], own_handle: str) -> str | None:
    """The last session the agent opened with `tail <h>` or `recent --session <h>`, other than its own."""
    for step in reversed(steps):
        for sub, args in reversed(step["calls"]):
            if opens_session(sub, args):
                for handle in HANDLE.findall(args):
                    if handle != own_handle:
                        return handle
    return None


def to_case(ep: dict) -> dict | None:
    """A case for an episode that opened a session one of its searches had returned, else None."""
    if not ep["prompt"] or ep["cwd"].startswith(SCRATCH_CWD_PREFIX):
        return None
    # `uv run ccrecall` and `--help` mean someone was developing or learning the CLI, not recalling.
    if any("uv run ccrecall" in s["command"] or "--help" in s["command"] for s in ep["steps"]):
        return None
    target = opened_handle(ep["steps"], own_handle=ep["session"][:8])
    if not target:
        return None
    queries, surfaced_at = [], None
    for step in ep["steps"]:
        if step["failed"] and not step["handles"]:
            continue
        searches = [
            q | {"mode": sub}
            for sub, args in step["calls"]
            if sub in SEARCH_MODES and (q := parse_query(args)) is not None
        ]
        queries.extend(searches)
        # A step that also opens a session prints that session's handle, so its output can't
        # show which handles the searches returned. Searches chained in one step all count:
        # the agent wrote them together, before seeing any of their results.
        opened = [HANDLE.findall(args) for sub, args in step["calls"] if opens_session(sub, args)]
        if searches and not opened and surfaced_at is None and target in step["handles"]:
            surfaced_at = len(queries)
        # Opened before any search returned it: later searches were written from its contents.
        if surfaced_at is None and any(target in handles for handles in opened):
            return None
    if surfaced_at is None:
        return None
    return {
        "id": f"{ep['session'][:8]}-{ep['asked_at']}",
        "asked_at": ep["asked_at"],
        "origin": ep["session"],
        "question": ep["prompt"][:2000],
        "queries": queries,
        "surfaced_at": surfaced_at,
        "target_handle": target,
    }


@app.command
def mine(
    out: Annotated[Path, Parameter(help="Where to write the cases (JSONL).")] = DEFAULT_CASES,
    projects_dir: Path = DEFAULT_PROJECTS_DIR,
) -> None:
    """Build benchmark cases from top-level transcripts (subagent transcripts aren't scanned)."""
    cases, unresolved = [], 0
    with get_connection(load_settings()) as conn:
        for path in sorted(projects_dir.glob("*/*.jsonl")):
            if "ccrecall" not in path.read_text(errors="replace"):
                continue
            for ep in iter_episodes(path):
                case = to_case(ep)
                if case is None:
                    continue
                rows = conn.execute(
                    "SELECT uuid FROM sessions WHERE uuid LIKE ? || '%'", (case["target_handle"],)
                ).fetchall()
                if len(rows) != 1:
                    unresolved += 1
                    continue
                cases.append(case | {"target": rows[0][0]})
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as f:
        for case in cases:
            f.write(json.dumps(case) + "\n")
    print(f"wrote {len(cases)} cases to {out} ({unresolved} skipped: target handle not in the database)")


def rank_sessions(conn, fts_level: str | None, q: dict, scope: ScopeFilter) -> list[str]:
    """Session UUIDs in result order, deduplicated, for one replayed query.

    Fetches past RANK_DEPTH so that leaving out the asking session still leaves RANK_DEPTH
    others: one extra session for `search`, and MESSAGE_FETCH snippets for `search-messages`,
    where the asking session can fill many snippet slots on its own.
    """
    if q["mode"] == "search":
        cards, _ = search_sessions(
            conn,
            q["query"],
            fts_level,
            max_results=RANK_DEPTH + 1,
            scope=scope,
            keyword_only=q.get("keyword_only", False),
        )
        return [c["session_uuid"] for c in cards]
    snippets, _ = search_messages(conn, q["query"], max_results=MESSAGE_FETCH, scope=scope)
    return list(dict.fromkeys(s["session_uuid"] for s in snippets))


def rank_of(target: str, uuids: list[str], leave_out: str | None) -> int | None:
    kept = [u for u in uuids if u != leave_out][:RANK_DEPTH]
    return kept.index(target) + 1 if target in kept else None


def scope_for(q: dict, asked_at: str) -> ScopeFilter:
    """The query's own filters, with --before pulled back to the moment the question was asked."""
    before = q.get("before")
    if not before or not before_question(before, asked_at):
        before = asked_at
    before, after = validate_date_boundaries(before, q.get("after"))
    return ScopeFilter(
        projects=parse_project_filter(q.get("project")),
        session_id=q.get("session"),
        path=q.get("path"),
        before=before,
        after=after,
    )


def before_question(boundary: str, asked_at: str) -> bool:
    """Whether an agent's --before (a full instant or a bare YYYY-MM-DD) falls before the question."""
    given, asked = parse_instant(boundary), parse_instant(asked_at)
    if given is not None and asked is not None:
        return given < asked
    if DATE_ONLY.match(boundary) and asked is not None:
        return boundary <= asked.format_iso()[:10]
    return False


def replay(conn, fts_level: str | None, case: dict, q: dict) -> dict:
    uuids = rank_sessions(conn, fts_level, q, scope_for(q, case["asked_at"]))
    return {
        "mode": q["mode"],
        "query": q["query"],
        "rank": rank_of(case["target"], uuids, leave_out=case["origin"]),
        "rank_incl_origin": rank_of(case["target"], uuids, leave_out=None),
        "origin_first": bool(uuids) and uuids[0] == case["origin"],
    }


def score_case(conn, fts_level: str | None, case: dict) -> dict:
    attempts = [replay(conn, fts_level, case, q) for q in case["queries"]]
    # Queries written after the target surfaced are often tuned to it, so "best" stops there.
    found = [a for a in attempts[: case["surfaced_at"]] if a["rank"]]
    question = {"query": " ".join(case["question"].split())[:QUESTION_QUERY_CHARS]}
    return {
        "first": attempts[0],
        "best": min(found, key=lambda a: a["rank"]) if found else {"query": None, "rank": None},
        **{f"question:{mode}": replay(conn, fts_level, case, question | {"mode": mode}) for mode in SEARCH_MODES},
        "attempts": attempts,
    }


def summarize(label: str, ranks: list[int | None]) -> str:
    n = len(ranks)
    if not n:
        return f"{label:30} n=0"
    hits = "  ".join(f"hit@{k}={sum(1 for r in ranks if r and r <= k) / n:5.1%}" for k in (1, 3, 5, RANK_DEPTH))
    mrr = sum(1 / r for r in ranks if r) / n
    return f"{label:30} n={n:<4} {hits}  MRR={mrr:.3f}"


@app.command
def run(
    cases: Annotated[Path, Parameter(help="Cases file written by `mine`.")] = DEFAULT_CASES,
    compare: Annotated[Path | None, Parameter(help="An earlier run's JSON to diff first-query ranks against.")] = None,
    label: Annotated[str, Parameter(help="Name for this run, used in the saved file name.")] = "run",
) -> None:
    """Replay every case against the current database and report hit@k and MRR."""
    loaded = [json.loads(line) for line in cases.read_text().splitlines() if line.strip()]
    loaded = [c for c in loaded if not c.get("skip")]
    per_case = {}
    with get_connection(load_settings(), load_vec=True) as conn:
        if not model_available() or not chunk_vec_queryable(conn):
            sys.exit("vector search is unavailable (model or sqlite-vec); a run now would measure keyword-only search")
        fts_level = detect_fts_support(conn)
        for i, case in enumerate(loaded, 1):
            per_case[case["id"]] = score_case(conn, fts_level, case)
            if i % 25 == 0:
                print(f"  {i}/{len(loaded)}", file=sys.stderr)

    rows = list(per_case.values())
    print(f"\n{len(rows)} cases. Ranks leave out the session that asked, except where noted.\n")
    print(summarize("agent's first query", [r["first"]["rank"] for r in rows]))
    print(summarize("  same, asking session kept", [r["first"]["rank_incl_origin"] for r in rows]))
    print(summarize("best query until it surfaced", [r["best"]["rank"] for r in rows]))
    for mode in SEARCH_MODES:
        print(summarize(f"first query was {mode}", [r["first"]["rank"] for r in rows if r["first"]["mode"] == mode]))
    for mode in SEARCH_MODES:
        print(summarize(f"question as {mode}", [r[f"question:{mode}"]["rank"] for r in rows]))
    replayed = [a for r in rows for a in r["attempts"]]
    print(
        f"\nasking session ranked #1 in {sum(a['origin_first'] for a in replayed)} of {len(replayed)} replayed queries"
    )

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = Instant.now().format_iso(unit="second").replace(":", "")
    saved = RUNS_DIR / f"{stamp}-{label}.json"
    saved.write_text(json.dumps(per_case, indent=1))
    print(f"saved {saved}")

    if compare:
        diff_runs(json.loads(compare.read_text()), per_case, {c["id"]: c for c in loaded})


def miss_last(rank: int | None) -> int:
    """Sort key that puts a miss (None) after every real rank."""
    return rank if rank is not None else RANK_DEPTH + 1


def diff_runs(baseline: dict, current: dict, cases: dict) -> None:
    shared = [cid for cid in current if cid in baseline]
    moved = []
    for cid in shared:
        old, new = baseline[cid]["first"]["rank"], current[cid]["first"]["rank"]
        if miss_last(old) != miss_last(new):
            moved.append((miss_last(new) - miss_last(old), cid, old, new))
    regressed = sorted(m for m in moved if m[0] > 0)[::-1]
    improved = sorted(m for m in moved if m[0] < 0)
    unmatched = len(current) - len(shared)
    print(
        f"\nvs baseline, {len(shared)} shared cases ({unmatched} only in this run): "
        f"{len(improved)} improved, {len(regressed)} regressed (first-query rank)"
    )
    for title, items in (("regressed", regressed), ("improved", improved)):
        for _delta, cid, old, new in items[:10]:
            print(f"  {title:9} {old or 'miss':>4} -> {new or 'miss':<4} {cases[cid]['queries'][0]['query'][:70]}")


if __name__ == "__main__":
    app()
