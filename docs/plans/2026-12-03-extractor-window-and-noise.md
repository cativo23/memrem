# Extractor: time window, self-ingestion and noise — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The extractor emits only what a consolidation run needs: messages newer than the cutoff, with their time, without memrem's own past runs or harness noise, within a fixed size budget.

**Architecture:** `extract_transcripts.py` stays one stdlib script. `main()` is split into collect (per file → list of `Entry`, already cleaned and scrubbed), budget selection (newest first), and print. The SKILL reads a header line to store the next cutoff.

**Tech Stack:** Python 3.10–3.13 stdlib, `unittest`.

**Spec:** `docs/specs/2026-06-02-memrem-design.md` (§6 Phase 2, §8a, §9) plus the audit of 2026-12-03, findings below.

## Requirements (audit findings this plan closes)

- **L1** Window is by file mtime, so a long session touched after the cutoff re-emits everything since it began. → filter each record by its `timestamp` (`2026-12-03T15:07:36.918Z`; present on 2491/2491 user/assistant records sampled).
- **L2** memrem re-ingests its own runs: the SKILL body arrives as an `isMeta` user record (12/12 sampled) and the extractor dump comes back as a `tool_result`. → skip `isMeta`; mark output with a sentinel and drop any tool result that contains it.
- **L3** The SKILL stamps `last_consolidated_epoch` at the end of the run, so messages written by other sessions between extraction and write are never seen. → the script reports when it started; the SKILL stores that.
- **L4** No timestamps in the output, so "recency wins" cannot be applied. → each message tag carries its UTC time.
- **Noise/size** One 7-day window on a real project was 531 KB, 70% `[TOOL]`. → skip `isCompactSummary` and `isSidechain` records, strip `<system-reminder>` blocks, make tool results opt-in, cap total output.

## Global Constraints

- Stdlib only; must pass on Python 3.10, 3.12, 3.13 (CI matrix). Note `datetime.fromisoformat` rejects a trailing `Z` before 3.11.
- Every emitted string goes through `scrub()`; scrubbing happens before truncation is final (existing `_RAW_SLACK` behaviour stays).
- The script never writes files. Exit 0 normally, 2 on bad arguments.
- `tool_use` inputs stay dropped.

## Decisions (made here, flagged for review)

- **Tool results become opt-in** (`--include-tools`). Default off: 70% of the volume, the main PHI/secret surface, and preferences/corrections live in user and assistant text. This reverses spec §9's "ingest `tool_result` with redaction"; the spec gets updated in block 4.
- **Default budget 200,000 chars** (`--max-total-chars`), roughly 50K tokens at ~4 chars/token (estimate). When exceeded, the newest messages are kept.
- **Records without a parsable timestamp are kept** (no silent data loss); they are tagged without a time.
- Sentinel string: `memrem-extract:v1`.

## Review Focus

1. Timestamps with `Z`, with `+00:00`, without fraction, or malformed → parse the first three, treat malformed as "no timestamp" (kept). Test in Task 1.
2. A recent file whose records are all older than the cutoff → no empty `##########` section printed. Test in Task 1.
3. Budget smaller than one message, or 0 → header plus omitted note, exit 0. Test in Task 3.
4. A user message that quotes the sentinel (a dev session about memrem) → user text kept, only tool results with the sentinel dropped. Test in Task 2.
5. No transcripts in the window → header still printed on stdout (the SKILL always needs `run_started`). Test in Task 2.

---

### Task 1: Per-record window and timestamped tags

**Files:**
- Modify: `plugins/memrem/skills/memrem/scripts/extract_transcripts.py` (`emit`, `main`; add `parse_ts`, `Entry`, `collect`, `clean`)
- Test: `tests/test_extract_transcripts.py`

**Interfaces:**
- Produces:
  - `parse_ts(value: object) -> float | None` — ISO-8601 → epoch seconds; `None` for missing/malformed.
  - `class Entry(NamedTuple): file: str; epoch: float | None; role: str; text: str` — `role` in `USER|ASSISTANT|TOOL`; `text` already cleaned and scrubbed.
  - `clean(text: str, max_chars: int) -> str` — strip, cap at `max(max_chars * _RAW_SLACK, 8000)`, scrub, truncate with ` …[trunc]`; returns `""` for empty input. Replaces `emit`'s body; `emit` is removed.
  - `collect(path: Path, cutoff: float, max_chars: int, include_tools: bool) -> list[Entry]`
  - `format_tag(entry: Entry) -> str` → `[USER 2026-12-03 15:07Z]`, or `[USER]` when `epoch is None`.

- [ ] **Step 1: Write the failing tests** (class `TestWindow`)
  - `test_parse_ts_formats`: `parse_ts("2026-12-03T15:07:36.918Z") == parse_ts("2026-12-03T15:07:36.918+00:00") == 1796310456.918`; `parse_ts("2026-12-03T15:07:36Z") == 1796310456.0`; `parse_ts("garbage") is None`; `parse_ts(None) is None`; `parse_ts(5) is None`.
  - `test_old_record_in_recent_file_is_excluded`: one file, mtime now, two user records stamped `now-30d` ("old fact") and `now-1h` ("new fact"); `main([dir, "--days", "7"])` output contains "new fact", not "old fact".
  - `test_record_without_timestamp_is_kept`: record with no `timestamp` in a recent file → text present, tag is exactly `[USER]`.
  - `test_tag_carries_utc_time`: record stamped `2026-12-03T15:07:36.918Z`, `--since-epoch 0` → output contains `[USER 2026-12-03 15:07Z] `.
  - `test_file_with_only_old_records_prints_no_section`: recent file, all records `now-30d` → `"##########"` not in output.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_extract_transcripts.TestWindow -v` — expected: FAIL / ERROR (`parse_ts` missing, old fact present, no time in tag).

- [ ] **Step 3: Implement** `parse_ts`, `Entry`, `clean`, `collect`, `format_tag`; `main` prints `########## <file> ##########` only for files with ≥1 entry, then `\n<tag> <text>` per entry. `parse_ts`: replace a trailing `Z` with `+00:00` before `datetime.fromisoformat`, catch `ValueError`/`TypeError`. Records with `epoch is not None and epoch < cutoff` are skipped.

- [ ] **Step 4: Run** `python3 -m unittest discover -s tests` — expected: all pass (existing `TestEndToEnd` cases use records without timestamps, so they keep passing).

- [ ] **Step 5: Commit** `fix(extractor): filter by message time, not file mtime, and tag each message with it`

### Task 2: Drop memrem's own runs and harness noise

**Files:**
- Modify: `extract_transcripts.py` (`collect`, `clean`, `main`; add `SENTINEL`)
- Test: `tests/test_extract_transcripts.py`

**Interfaces:**
- Consumes: `collect`, `clean`, `Entry` from Task 1.
- Produces:
  - `SENTINEL = "memrem-extract:v1"`
  - First stdout line, always (also when no file is in the window): `memrem-extract:v1 window_start=<YYYY-MM-DDTHH:MM:SSZ> run_started=<int epoch>` where `window_start` is the cutoff and `run_started` is `int(time.time())` taken before any file is read.

- [ ] **Step 1: Write the failing tests** (class `TestNoise`)
  - `test_meta_records_skipped`: user record with `"isMeta": true` and text "Base directory for this skill" → absent.
  - `test_compact_summary_and_sidechain_skipped`: records with `"isCompactSummary": true` / `"isSidechain": true` → their text absent; a normal record in the same file present.
  - `test_system_reminder_blocks_stripped`: user text `"keep <system-reminder>drop me</system-reminder> this"` → output contains `keep` and `this`, not `drop me`.
  - `test_tool_result_with_sentinel_dropped`: with `--include-tools`, a tool_result containing `SENTINEL` → absent; another tool_result without it → present.
  - `test_user_text_quoting_sentinel_kept`: user text containing `SENTINEL` → present.
  - `test_header_first_line_even_when_empty`: empty dir → stdout's first line matches `^memrem-extract:v1 window_start=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ run_started=\d+$`, exit 0.
  - `test_run_started_is_taken_before_reading`: `run_started` ≤ `int(time.time())` after the call and ≥ the value before it.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_extract_transcripts.TestNoise -v` — expected: FAIL. (`test_tool_result_with_sentinel_dropped` ERRORs on the unknown flag until Task 3; accept that here, or add the flag as a no-op parse in this step.)

- [ ] **Step 3: Implement.** In `collect`, skip records where any of `isMeta`, `isCompactSummary`, `isSidechain` is truthy. In `clean`, remove `<system-reminder>[\s\S]*?</system-reminder>` before stripping. Drop a TOOL text that contains `SENTINEL`. `main` prints the header before scanning; the "no transcripts" note stays on stderr.

- [ ] **Step 4: Run** the full suite — all pass.

- [ ] **Step 5: Commit** `fix(extractor): skip memrem's own runs and harness noise`

### Task 3: Tool results opt-in and total size budget

**Files:**
- Modify: `extract_transcripts.py` (`main`, module docstring Usage; add `select_within_budget`)
- Test: `tests/test_extract_transcripts.py`; update `TestEndToEnd.test_secret_in_transcript_is_scrubbed_on_emit` and `test_pem_cut_by_length_cap_does_not_leak_body` to pass `--include-tools` (their secrets live in tool results).

**Interfaces:**
- Consumes: `Entry`, `collect` (its `include_tools` parameter, already in the signature).
- Produces:
  - CLI: `--include-tools` (store_true, default off); `--max-total-chars N` (int, default `200000`, `< 0` → exit 2 with `ERROR: --max-total-chars must be >= 0`).
  - `select_within_budget(entries: list[Entry], budget: int) -> tuple[list[Entry], int]` — ranks entries by message time (file mtime for records without a timestamp), keeps the newest while the running total of `len(text)` stays ≤ `budget`, returns kept entries in original order plus the count omitted. (Corrected after final review: the first version ranked by file order.)
  - When entries are omitted, the line `(budget reached: N older message(s) omitted)` is printed right after the header.

- [ ] **Step 1: Write the failing tests** (class `TestBudget`)
  - `test_tools_off_by_default`: tool_result "tool says hi" absent without the flag, present with `--include-tools`.
  - `test_budget_keeps_newest`: three user messages of 100 chars in files with increasing mtime, `--max-total-chars 250` → newest two present, oldest absent, `(budget reached: 1 older message(s) omitted)` present.
  - `test_budget_zero`: `--max-total-chars 0` → header plus `(budget reached: 3 older message(s) omitted)`, exit 0.
  - `test_negative_budget_rejected`: `--max-total-chars -1` → exit 2.
  - `test_select_within_budget_unit`: `select_within_budget([Entry("a",None,"USER","x"*10)]*3, 25) == ([Entry(...)]*2, 1)`.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_extract_transcripts.TestBudget -v` — expected: FAIL.

- [ ] **Step 3: Implement** flags, `select_within_budget`, and the omitted note; update the docstring Usage block.

- [ ] **Step 4: Run** the full suite — all pass. Then on a real project: `python3 -I <script> ~/.claude/projects/<slug>/ --days 8 | wc -c` before/after; expected well under the previous ~530 KB and ≤ ~200 KB.

- [ ] **Step 5: Commit** `feat(extractor): make tool results opt-in and cap total output`

### Task 4: SKILL uses the new window contract

**Files:**
- Modify: `plugins/memrem/skills/memrem/SKILL.md` (Phase 2 step 1, Phase 4 step 7)
- Test: `tests/test_manifests.py`

**Interfaces:**
- Consumes: the header line from Task 2, the flags from Task 3.

- [ ] **Step 1: Write the failing test** in `TestSkillFrontmatter`: `test_skill_stores_run_started_as_next_cutoff` — SKILL text contains `run_started` and `--include-tools`.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_manifests -v` — expected: FAIL.

- [ ] **Step 3: Edit SKILL.md.** Phase 2.1: describe the header line, that output is user/assistant text with `[ROLE YYYY-MM-DD HH:MMZ]` tags, that tool results are off unless the user asks for them (`--include-tools`), and that a `(budget reached …)` note means older messages were skipped. Phase 4.7: `last_consolidated_epoch` = the header's `run_started`, `last_consolidated` = its date — not the time of writing. Keep every other line as is (the full rewrite is block 4).

- [ ] **Step 4: Run** the full suite — all pass; `claude plugin validate .` passes.

- [ ] **Step 5: Commit** `fix(skill): take the next cutoff from the extractor's start time`

---

After Task 4: independent review of the branch (different agent), fixes, PR to `main` without a version bump.
