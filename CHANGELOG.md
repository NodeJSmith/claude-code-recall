# Changelog

## [0.29.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.29.0...v0.29.1) (2027-01-01)


### Bug Fixes

* **deps:** update dependency claude-agent-sdk to v0.2.198 ([#301](https://github.com/NodeJSmith/claude-code-recall/issues/301)) ([67cfafc](https://github.com/NodeJSmith/claude-code-recall/commit/67cfafc4941d8ce786e37867a9e8fc82563a70c4))
* **deps:** update dependency claude-agent-sdk to v0.2.199 ([#304](https://github.com/NodeJSmith/claude-code-recall/issues/304)) ([280ab7e](https://github.com/NodeJSmith/claude-code-recall/commit/280ab7ecb97ee568f2cb2fefb4e08a2077e81c72))
* **deps:** update dependency claude-agent-sdk to v0.2.200 ([#306](https://github.com/NodeJSmith/claude-code-recall/issues/306)) ([aeb26e6](https://github.com/NodeJSmith/claude-code-recall/commit/aeb26e6dec25d0ca2185100d05089de9e468e675))
* **deps:** update dependency claude-agent-sdk to v0.2.205 ([#311](https://github.com/NodeJSmith/claude-code-recall/issues/311)) ([d9a3c2a](https://github.com/NodeJSmith/claude-code-recall/commit/d9a3c2ad87e439993daedbd0074294afc0781631))
* **deps:** update dependency numpy to v2.6.0 ([#313](https://github.com/NodeJSmith/claude-code-recall/issues/313)) ([9375f58](https://github.com/NodeJSmith/claude-code-recall/commit/9375f580bd517e2101638a0318b20643bf5672a3))
* **deps:** update dependency whenever to v0.11.1 ([#305](https://github.com/NodeJSmith/claude-code-recall/issues/305)) ([79a75aa](https://github.com/NodeJSmith/claude-code-recall/commit/79a75aa9e5190ace3812a72560a5cab7f24c7cd9))

## [0.29.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.28.1...v0.29.0) (2026-12-19)

### You Can Now Delete

- **Checks that treat an empty `search-messages` result as a possible failed search.** If your instructions or scripts read an empty result or `ranked: false` as "maybe the search didn't run", you can drop that hedge. A search that couldn't run now exits 1 with an error, and one that ran with only half its ranking says why in `caveat`. (#300)

### Search

- **`search-messages` now finds exact terms.** It used to rank exchanges by meaning alone, which is weak at the identifiers, error strings, file paths and issue numbers people search their history for. It now combines a keyword index with the meaning-based ranking, the same way `search` does. On a benchmark of real past lookups, the right exchange is in the top five 51% of the time instead of 38%. The keyword index covers the same exchanges as the meaning-based half: those that have been embedded. (#300)
- **The keyword index is built in the background after you upgrade.** The first background import builds it, which takes a few seconds on a large history (about 8.5 s for 36,000 exchanges). Until then `search-messages` works as before, using meaning-based ranking only, and its result carries a caveat saying so. If the build fails, `ccrecall doctor` and the session-start alert report a partial import. (#300)
- **Searches say when they couldn't fully run.** When the keyword or meaning-based half of a search can't run, the result says why in `caveat` (`no_model`, `no_vector_table`, `embed_failed`, `knn_error`, `no_keyword_index`). `search` already had this field; `search-messages --json` now has it too. A broken vector search now falls back to keyword results with a `knn_error` caveat instead of returning nothing. (#300)
- **`search-messages` exits 1 when it can't search at all.** It used to print an empty result and exit 0, which read as "no matches". It now prints a `search_unavailable` error on stderr. Likewise, `search` exits 1 on a database error while building fused results instead of quietly showing keyword-only results. (#300)
- **Rewound exchanges leave search sooner.** Exchanges removed by a rewind now drop out of search results on the next sync, even when embedding is deferred or fails. (#300)

### Dependencies

- `claude-agent-sdk` is now pinned to 0.2.195, and `fastembed` to 0.10.0. (#295, #296, #298)

## [0.28.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.28.0...v0.28.1) (2026-12-18)

### You Can Now Delete

- **Filters that drop the current session from search results.** If your own instructions or scripts tell Claude to ignore the session it's running in when it reads `ccrecall search`, `search-messages` or `recent` output, or strip that session from `--json` results, they're no longer needed. Those commands now leave it out themselves. (#292)
- **Explicit session ids passed to `ccrecall tail` to dodge a wrong pick.** With no argument, `tail` now finds the previous session correctly even when other sessions in the same project are newer. (#294)

### Search

- **Search no longer returns the session you're searching from.** When run inside Claude Code, `search`, `search-messages` and `recent` leave out the session running them, which Claude Code names in `CLAUDE_CODE_SESSION_ID`. That session has just discussed the topic you're searching for, so it used to rank first and use up one of the `--max-results` slots. You still get N past sessions. Pass `--include-current` to keep it, or `--session <id>` to read it. Run from a terminal, nothing changes. (#292)
- **The best keyword match no longer gets buried.** Search merges its keyword and meaning-based rankings, and a session that ranked moderately on both used to outscore the best keyword match. Keyword ranking now counts three times as much, and the top keyword match always takes one of the slots shown. On a benchmark of 195 real past lookups, the right session comes first more often: 48% of the time instead of 45%. This applies only with FTS5, where keyword matches are ranked by relevance; the FTS4 and LIKE fallbacks order them by date, so they keep equal weighting. (#291)
- **Filtered searches keep their meaning-based results.** A search narrowed with `--project`, `--path`, `--before`/`--after` or `--session` could silently lose its meaning-based half when few vector matches passed the filter: `search` fell back to keyword-only results and `search-messages` returned nothing. It now widens its search up to sqlite-vec's limit of 4,096 nearest matches and uses what it finds. (#289)
- **Filtered searches are faster.** Counting the matches available to a filtered search took about 2 seconds on a large database, and now takes about 0.15 s. (#292)

### Resuming Sessions

- **`ccrecall tail` picks the right previous session when several share a project.** With no argument, `tail` used to treat the newest transcript as the running session and show the one before it, which is wrong when another session in the same project wrote more recently. It now identifies the running session by its id and shows the newest other one, and `tail --list` marks the right session `<- current`. `/ccr-resume` relies on both. Outside Claude Code it still guesses, and `--list` says so. (#294)

### Dependencies

- `claude-agent-sdk` is now pinned to 0.2.193 and `pydantic` to 2.14.4. (#266, #272, #279)

## [0.28.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.27.1...v0.28.0) (2026-11-15)


### Session Recaps

- **New `ccrecall backfill recaps` writes a short recap for each session.** A recap is one or two sentences saying what a session was for and where it stopped, for a session picker or anything else that lists past sessions. The command is opt-in: it imports first, then makes one Claude call per session that has at least three user turns, has been idle for `--idle-minutes` (default 30; `0` for a run at boot) and was active in the last `--days` (default 7). Each run makes at most `--limit` calls (default 20), newest sessions first. Calls go through your Claude Code login and send only the session's prose, never tool calls or subagent reports, and never a project listed in `exclude_projects`. A failure that would hit every session, such as being logged out or rate limited, stops the run and the next run retries; a failure in one session skips it for a day. (#264)
- **Claude Code's own recaps are now stored.** Claude Code writes a recap when you step away from a session, and ccrecall now keeps the latest one for each session. The database upgrades to schema v10 automatically; an older ccrecall pointed at it afterwards prints a schema warning but still runs. (#264)
- **New `ccrecall show-recaps <id>...` reads recaps without calling Claude.** It takes full session ids or 8-character prefixes and shows whichever recap is newer, Claude Code's or the generated one. With `--json` it prints `{"recaps": [{"session_id", "text", "source", "current", "as_of"}]}`, where `current` is false once the session has moved past its recap. (#264)
- **`ccrecall doctor` reports failed recap runs** as `recaps-failed` or `recaps-killed`, with the reason. (#264)
- **ccrecall now depends on `claude-agent-sdk`,** pinned to one exact version because recap isolation relies on the behavior of the `claude` CLI it bundles. It may conflict with another version installed in the same environment; installing ccrecall as its own tool (`uv tool install`) or plugin avoids that. (#264)

## [0.27.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.27.0...v0.27.1) (2026-11-14)

### Skills

- **`/ccr-resume` handles the three common pickups.** It covers resuming after a `/clear`, after a crash or shutdown, and producing a standing summary of a session that's done and waiting on CI or review. That summary is written to make sense on its own hours later. It now checks what actually landed in the repo against what the prior session was doing, and anything the prior session was watching, such as a CI run or a merge-when-green, is checked again instead of assumed finished. A question the prior session left open is still asked again rather than answered for you, and it no longer suppresses the summary. (#263)
- **`/ccr-recall` answers at the size of the question.** A "what did we decide about X" lookup gets the decision and the session it came from, not a fixed four-section report. The lens modes and their canned searches are gone, and the skill tells Claude to search ccrecall instead of grepping transcript files, which Claude Code eventually deletes. (#263)
- **The skills no longer refer to skills outside this plugin.** (#263)

## [0.27.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.26.3...v0.27.0) (2026-11-09)


### Breaking Changes

- **`ccrecall status --json` has a new shape.** It now returns `verdict`, `findings` and `summary`, the same shape as `ccrecall doctor --json`. The `database`, `schema`, `ingestion`, `tool_content`, `embeddings`, `db_path`, `db_size_bytes` and `days` fields are gone. The session count, percent embedded and last sync are in `summary`; nothing replaces the path or the size. A missing database no longer prints `{"error": "database_not_found", ...}`: it reports a `no-database` finding with verdict `needs-attention` and still exits 1, so scripts testing `.error` should test for that finding instead. (#247)
- **`ccrecall status --days` and `--check-ingestion` are removed.** Passing either one is an unknown-option error. Run `ccrecall doctor` for the ingestion check. (#247)
- **`ccrecall search --status` and `ccrecall backfill embeddings --status` are removed,** including the latter's `--json` output, and passing either flag is now a usage error. Use `ccrecall status` for a one-line verdict, `ccrecall doctor` for the full report, and `ccrecall --json status` / `ccrecall --json doctor` for machine-readable output. `doctor` counts embeddings per session rather than per branch or chunk, has no equivalent of the old `remaining` branch count, and has no `--days` window. `backfill tool-content --status` is unchanged. (#256)

### Health and Diagnostics

- **New `ccrecall doctor` command tells you what's wrong and how to fix it.** It lists every finding under what to do about it (needs action, working on it, nothing to do), and each needs-action finding comes with a command that fixes it. It exits 0 when healthy or working, 1 when something needs attention and 2 when the database is unreadable, so scripts can gate on it. `doctor --list <id>` names the sessions behind a finding. It opens the database read-only and changes nothing. (#247)
- **`ccrecall status` is now a one-glance verdict.** It prints the verdict and one line of numbers, such as `7,514 sessions · 98% embedded · last sync 2 min ago`, drawn from the same findings as `doctor`, so the two can't disagree. (#247)
- **Background runs now leave a record.** Import, repair, sync and embedding backfill each record how they finished in `<db>.runs.json`, beside the database. `doctor` reads it to report runs that failed, got stuck or were killed. (#247)
- **Duplicate background jobs no longer stack up.** Each background job holds a lock while it runs, so a second copy skips instead of starting. A second embedding backfill, for example, can no longer add another ~8 GB memory peak on top of the first. (#247)

### Errors and Alerts

- **Database errors print one line instead of a traceback.** When a database or file error escapes any command, ccrecall writes one JSON error line to stderr naming the cause (database newer than this install, locked, disk full, damaged file, or other) with a fix, logs the full traceback to that process's log file, and exits 1. (#254)
- **A failed background import now raises a SessionStart alert.** It fires when the last import aborted or skipped projects, names the cause, and points to `ccrecall-import.log`, `ccrecall doctor` and `ccrecall import`. A busy database doesn't trigger it, and it clears after the next clean import. (#254)

### Documentation

- **The README explains what runs when and how you'd notice a failure.** A new table lists each background job, what triggers it, and whether a failure shows up in `doctor`, as a SessionStart alert, or only in its log. It also corrects when sync runs (after every response, not at session end) and covers what ccrecall doesn't store. (#250)
- **CLI help uses plain wording.** Help for `search-messages`, `backfill embeddings`, `backfill schedule` and `import --repair-gaps` says what each command does instead of using internal terms like "watermark" or "chunk-KNN". (#255)

## [0.26.3](https://github.com/NodeJSmith/claude-code-recall/compare/v0.26.2...v0.26.3) (2026-11-02)


### Bug Fixes

- **Embedding no longer locks the database.** Sync and `ccrecall backfill embeddings` held the write lock during inference, so other writers failed with `database is locked`. Inference now runs with no transaction open: on 8 branches with the real model, the longest lock fell from 524.6 s to 0.11 s, and backfill took about the same time. A failed embed now leaves existing vectors intact. Sync skips inference while a backfill is running, and a later sync or backfill fills those vectors in. In backfill, `--limit` now counts branches attempted, `embedded` counts only branches that finished, and the completion line and `--json` output add `not_updated`. Three lock timeouts in a row abort the run. (#246)
- **A locked database no longer aborts imports.** `ccrecall import` could fail immediately if another process committed while it ran. It now waits for the lock, and only takes it when it has something to write. A lock that outlasts the 30 s wait costs one project or repair candidate, which the next run retries, and the run exits 1 with a summary. Other database errors, such as a full disk, still stop the run. An import started while another is running now skips with a message and exits 0, and every run prints its totals, even on an early exit. (#245)
- **Sessions wrongly marked as embedded can now recover their search vectors.** A session could be marked as fully embedded with exchanges that never got a vector, which left them out of semantic search while `ccrecall status` still counted them. `ccrecall backfill embeddings` now finds these at the start of each run and embeds them. Recovery needs that manual run: until then, `status` and `backfill --status` keep counting these sessions as embedded. (#243)

## [0.26.2](https://github.com/NodeJSmith/claude-code-recall/compare/v0.26.1...v0.26.2) (2026-11-01)


### Bug Fixes

- **Conversation history from before a compaction is now indexed.** A compacted session used to lose everything before its last compaction from message counts, keyword search and embeddings. Existing sessions repair automatically: the first background import after upgrading re-parses every transcript once at lowered priority, and later imports skip unchanged ones. Recovered history gets keyword search right away; run `ccrecall backfill embeddings` to add it to semantic search. (#230)
- **ccrecall now warns when the database is newer than your install.** An older ccrecall running against a database that a newer version already migrated could fail with an obscure SQLite error, with only a log line as a hint. You now get a SessionStart alert naming both schema versions, and CLI commands print a one-line warning on stderr, so `--json` output stays parseable. Commands still run, because most schema changes are compatible with older code. (#228)

## [0.26.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.26.0...v0.26.1) (2026-10-30)


### Bug Fixes

- **Moved repos no longer break imports.** A repo moved to a path already recorded for another project used to abort every `ccrecall import` with an `IntegrityError`. A project is now identified by its key, and its stored path updates when the repo moves. The database upgrades automatically; after that, older ccrecall versions fail when they try to add a new project. (#224)
- **One failing project no longer stops the whole import.** `ccrecall import` rolls back the failed project, retries it on the next run, and continues with the rest. It prints each failure and a failure count, then exits 1. Database-level errors such as a full disk or a locked database still stop the run. (#224)
- **Known vulnerabilities fixed in dependencies.** Upgrades `fastembed` to 0.9.1, `pillow` to 13.0.0, `urllib3` to 2.8.0, `filelock` to 4.2.5, `fsspec` to 2026.9.0, and `certifi` to 2026.10.23. Existing embeddings stay valid, so no re-embed is needed. If your model cache came from an earlier ccrecall, `fastembed` now prints a harmless `Xenova/... is not usable` line to stderr when it loads the model. (#227)

## [0.26.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.25.1...v0.26.0) (2026-09-26)


### Features

- **`ccrecall tail` now shows which skills the prior session invoked.** A new SKILLS INVOKED block lists them most recent first, with repeat count, last load time and last args. `/ccr-resume` uses it to name the workflow skill the prior session was in and re-invoke it after `/clear`, rather than continuing from memory. (#217)

## [0.25.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.25.0...v0.25.1) (2026-09-18)


### Bug Fixes

- **`ccrecall status` no longer overcounts backfillable sessions when transcripts are gone.** A session synced by the hook whose transcript was later deleted was reported as backfillable, even though the backfill could never resolve it. These sessions now count as missing. (#214)

## [0.25.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.24.2...v0.25.0) (2026-09-17)


### Features

- **`ccrecall import --repair-gaps` repairs sessions that have fallen behind their transcripts.** A plain import skips any file whose size and modified time match its import record, so a session missing messages stayed that way however often you imported. The new opt-in flag force-reimports the sessions that `ccrecall status --check-ingestion` reports as `stale_tail` or `ingestion_gap`, across all projects, and reports repaired, unrepairable and failed totals. One bad transcript doesn't lose the other repairs, and the run skips with a notice if another import is active. (#212)

## [0.24.2](https://github.com/NodeJSmith/claude-code-recall/compare/v0.24.1...v0.24.2) (2026-09-16)


### Bug Fixes

- **Tool-content status no longer overcounts backfillable sessions.** `ccrecall status` and `ccrecall backfill tool-content --status` counted sessions whose transcript exists but has no usable branch, which the backfill can only skip. They now report these separately, including a new `pending_no_usable_branch_sessions` field in `--json` output. (#207)

## [0.24.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.24.0...v0.24.1) (2026-09-03)

### Hooks

* fix the SessionStart hook loading the full embedding stack (numpy/fastembed/onnxruntime) just to check background-job status, adding unnecessary startup latency (#200)

### Backfill

* fix summary backfill getting stuck retrying the same bad conversation branch forever instead of skipping it (#202)
* fix embeddings backfill getting stuck on one bad conversation branch, blocking every branch behind it from ever being embedded (#204)

### Bug Fixes

* fix a crash in task/teammate-notification detection when a transcript message's `text` field was present but null (#198)
* fix a false-positive "unresolved question" alert triggered by a system-generated notice that happened to quote a command tag (#198)
* fix import silently reporting success while a disk or database error caused it to skip every remaining file in a project (#198)
* fix a race between a manual backfill and the automatic sync that could hide a real "embeddings unavailable" alert (#198)
* correct PyPI package metadata to list only the platforms ccrecall actually supports (Linux, macOS) (#198)

## [0.24.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.23.0...v0.24.0) (2026-09-03)

### Search

* `search` and `search-messages` now accept the query positionally (`ccrecall search "auth bug"`), alongside the existing `--query`/`-q`; `--max-results` can also go up to 20 instead of 10 (#191)

### Sync

* fix an import crash where one malformed transcript file could permanently block every transcript sorting after it from ever being imported again (#194)
* fix crashes on transcripts containing a null message or a null text field, instead of producing garbage output (#193)
* fix conversation branch links silently failing to write, which could lose part of a conversation's history with no error (#188)

### Hooks

* fix the session-start hook crashing with no warning, instead of showing its usual alert, when `~/.ccrecall` is unwritable (#187)
* fix a stale "embeddings unavailable" alert getting cleared by an unrelated sync, hiding a real embedding-model problem (#186)
* fix the session-start summary sometimes showing the same exchanges twice, or a bogus "N earlier exchanges" gap (#189)
* fix the "unresolved decision" warning still appearing after you already moved on by running a slash command (#192)

### Performance Improvements

* sync no longer re-checks every already-synced message for missing tool content on every run, cutting redundant work on long sessions (#190)

### Bug Fixes

* fix `ccrecall recent --sort-order asc` returning the oldest sessions in the database instead of the most recent sessions in oldest-first order (#185)

## [0.23.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.22.1...v0.23.0) (2026-08-24)

### Breaking Changes

* the opt-in LLM summary enrichment subsystem is removed entirely: `ccrecall backfill llm-summaries`, the `ccrecall-llm-summaries` console script, and its six `llm_summary_*` config keys are gone, and `display_title`/`summary_preview` no longer appear in `ccrecall --json search`/`search-messages` output. Unknown keys left over in `config.json` are ignored, so stale config entries are harmless (#134)

### Bug Fixes

* surface previously-silent parsing, database, and hook failures to the per-process log files instead of failing silently (#154)
* fix a memory spike in sync-current that could freeze the machine (7.5 GB observed) by capping sync-path embedding at 4096 tokens, dropping the worst-case peak to ~4 GB (#166)
* fix `exclude_projects` failing to match hyphenated project names on the lossy project-name fallback path (#135)
* fix the next schema migration bricking every database that has ever produced embeddings, by loading the sqlite-vec extension before every migration instead of only the first one; also fix an infinite loop on a corrupted transcript, and a non-atomic handoff-file write that could lose the handoff on a fresh machine (#132)
* warn when a database's schema version is ahead of what the running code expects, instead of silently treating it as fully migrated (#167)

### Refactoring

* drop the redundant `--n` long-form alias from `search`/`search-messages`/`tail` (keep `-n`); rename `recent`'s `--n` to `--limit`; add `--verbose` to `search-messages` and `--db` to all `backfill` subcommands (#150)

## [0.22.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.22.0...v0.22.1) (2026-08-09)

### Bug Fixes

* fix false-positive capability check failures caused by unrelated, concurrent Claude Code sessions (#112)

## [0.22.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.21.1...v0.22.0) (2026-08-09)

### Features

* add opt-in Claude-powered Branch Resume Brief enrichment (#106)

## [0.21.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.21.0...v0.21.1) (2026-08-04)

### Bug Fixes

* recover scoped vector matches beyond the initial KNN window (#102)

### Performance Improvements

* cache confirmed-OK ingestion checks for faster repeated status audits (#105)

## 2026-08-24

- fix a memory spike in sync-current that could freeze the machine (7.5 GB observed) by capping sync-path embedding at 4096 tokens, dropping the worst-case peak to ~4 GB (#166)
- warn when a database's schema version is ahead of what the running code expects, instead of silently treating it as fully migrated (#167)

## 2026-08-19

- surface previously-silent parsing, database, and hook failures to the per-process log files instead of failing silently (#154)

## 2026-08-14

- fix a crash on upgrading pre-v4 databases caused by an index referencing a column added by a later migration (#136)

## 2026-08-09

- fix false-positive capability check failures caused by unrelated, concurrent Claude Code sessions (#112)

## 2026-08-08

- add opt-in Claude-powered Branch Resume Brief enrichment (#106)
- harden transcript discovery and capability-gated enrichment fallback (#106)

## 2026-08-04

- cache confirmed-OK ingestion checks for faster repeated status audits (#105)
- recover scoped vector matches beyond the initial KNN window (#102)

## [0.21.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.20.0...v0.21.0) (2026-08-03)

### Breaking Changes

* the deprecated `ccrecall stats` command is removed; its CLI wrapper never forwarded `--json`/`--days`/`--check-ingestion` (it always printed markdown regardless of the global `--json` flag), and `ccrecall status` already provides everything it did. Use `ccrecall status` instead (#97)

### Features

* add `--before`/`--after` date filters to `search`/`search-messages` (#99)

## [0.20.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.19.4...v0.20.0) (2026-07-30)

### Features

* add a consolidated ingestion status report (#93)

## [0.19.4](https://github.com/NodeJSmith/claude-code-recall/compare/v0.19.3...v0.19.4) (2026-07-28)

### Bug Fixes

* fix embedding inference memory usage that could kill the machine with OOM (#90)

## [0.19.3](https://github.com/NodeJSmith/claude-code-recall/compare/v0.19.2...v0.19.3) (2026-07-26)

### Bug Fixes

* fix `ccrecall tail` picking the wrong session in worktrees by falling back branch-aware (#88)

## [0.19.2](https://github.com/NodeJSmith/claude-code-recall/compare/v0.19.1...v0.19.2) (2026-07-24)

### Bug Fixes

* fix `ccrecall backfill tool-content` aborting the entire run on a transient database-lock error instead of retrying and skipping the stuck session; batch embedding inference for speed; make the backfill progress ETA reflect actual work remaining instead of branch count; and add a session-start alert when older sessions still need a tool-content backfill (#85)

## [0.19.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.19.0...v0.19.1) (2026-07-23)

### Bug Fixes

* fix pending-question detection producing false positives when Claude Code's answer-confirmation wording changed; now uses the tool result's own `is_error` field instead of matching text, and correctly treats a rejected or abandoned question as resolved once the user gives a new instruction (#79)

## [0.19.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.18.1...v0.19.0) (2026-07-23)

### Features

* make tool-use turns (not just prose) searchable via `search`/`search-messages`/`/ccr-recall` (#77)

## [0.18.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.18.0...v0.18.1) (2026-07-20)

### Bug Fixes

* fix transcript directory resolution to respect `CLAUDE_CONFIG_DIR` (#75)

## [0.18.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.17.1...v0.18.0) (2026-07-17)

### Features

* show tool call detail in `ccrecall tail` output instead of bare tool names (#73)

## [0.17.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.17.0...v0.17.1) (2026-07-14)

### Bug Fixes

* fix `ccrecall tail` selecting the wrong session by scoping selection to the current worktree's cwd (#71)

## [0.17.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.16.0...v0.17.0) (2026-07-13)

### Features

* add `-n`/`--n` aliases to `search`/`search-messages`, a `--lines` alias to `tail`, a `--full` flag on `tail` for untruncated output, structured JSON error envelopes across `tail`/`search`/`search-messages`/`recent`, JSON output keys documented in `--help`, and a `--progress-every` fix on `backfill embeddings` so small values actually fire (#69)

## [0.16.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.15.0...v0.16.0) (2026-07-11)

### Features

* `ccrecall tail` now falls back to a global search when the given selector isn't found in the current project (#64)

## [0.15.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.14.1...v0.15.0) (2026-07-10)

### Features

* fix import running out of memory and being slow on large transcript sets (#62)

## [0.14.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.14.0...v0.14.1) (2026-07-10)

### Bug Fixes

* fix `ccrecall import` crashing with `no such module: vec0` when re-importing a session that filters to zero messages but has existing embedded chunks from a prior run (#60)

## [0.14.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.13.4...v0.14.0) (2026-07-08)

### Features

* add session ID to supplementary context blocks (#57)

## [0.13.4](https://github.com/NodeJSmith/claude-code-recall/compare/v0.13.3...v0.13.4) (2026-07-06)

### Bug Fixes

* fix `ccrecall tail` ordering sessions by filesystem mtime instead of in-file event timestamps, which could surface the wrong prior session after a reboot (#56)

## [0.13.3](https://github.com/NodeJSmith/claude-code-recall/compare/v0.13.2...v0.13.3) (2026-06-30)

### Bug Fixes

* fix the clear-handoff hook not printing the required stdout envelope (#51)

## [0.13.2](https://github.com/NodeJSmith/claude-code-recall/compare/v0.13.1...v0.13.2) (2026-06-30)

### Bug Fixes

* fix import running out of memory on the first sync of a large project directory (#49)

## [0.13.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.13.0...v0.13.1) (2026-06-29)

### Bug Fixes

* fix incorrect "IN_PROGRESS" status labels; 57% of sessions were falsely labeled because the heuristic defaulted to in-progress for anything not matching a narrow completion pattern (#46)

## [0.13.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.12.0...v0.13.0) (2026-06-28)

### Features

* add proactive startup alerts and reactive search-result caveats for when embeddings or vector search are unhealthy (#44)
* show accurate per-branch embedding coverage in `ccrecall stats`/`--status` instead of an inflated estimate (#43)

### Bug Fixes

* fix embedding-complete tracking for branches with zero exchanges (#41)

## [0.12.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.11.1...v0.12.0) (2026-06-26)

### Features

* switch search to chunk-level embeddings (one vector per exchange, fused with keyword scoring) instead of one embedding per branch (#36)

### Bug Fixes

* fix token-cost analytics pricing Opus 4.7/4.8 at the wrong tier (#38)

## [0.11.1](https://github.com/NodeJSmith/claude-code-recall/compare/v0.11.0...v0.11.1) (2026-06-24)

### Documentation

* `/ccr-resume` now also detects an open question left in prose, not just a structured `AskUserQuestion`, and reinterprets its argument accordingly

## [0.11.0](https://github.com/NodeJSmith/claude-code-recall/compare/v0.10.0...v0.11.0) (2026-06-22)

### Features

* auto-migrate existing installs from `~/.claude-memory` to `~/.ccrecall` after the project rename (#25)

## 0.10.0 (2026-06-22)

Initial public release. ccrecall brings conversation history and semantic search to Claude Code, shipped both as a PyPI package (the `ccrecall` CLI plus hook entry points) and as a Claude Code plugin. Highlights:

- Per-session sync of transcripts to a local SQLite database.
- Start-of-session context injection summarizing your previous session.
- Fused keyword + vector search over past conversations, via `/ccr-recall`.
- Prior-session resume that recovers intent and unresolved decisions from the transcript tail, via `/ccr-resume`.
- Token-cost analytics with an interactive HTML dashboard, via `/ccr-tokens`.
