#!/usr/bin/env python3
"""
memrem — transcript extractor + secret scrubber.

Reads Claude Code session transcripts (`*.jsonl`) from a project dir, filters to a
recency window, extracts the consolidation-relevant text (user prompts, assistant
text, and — on request, scrubbed — tool results), and prints it labeled for the skill to reason
over. Secrets are redacted ON INGEST so they never reach the model's context.

This is *best-effort mechanical redaction of common credential shapes* — not a
guarantee. PHI (names, diagnoses) is not regex-detectable and is left to the skill's
judgment (and a write-back re-scrub). Bias is intentionally toward over-redaction.

Usage:
    python3 extract_transcripts.py <transcripts_dir> [--days N] [--since-epoch F]
        [--max-chars N] [--max-total-chars N] [--include-tools]

Args:
    transcripts_dir      Dir containing <session>.jsonl (e.g. ~/.claude/projects/<slug>/)
    --days N             Only messages from the last N days (default 7). Must be >= 0.
    --since-epoch F      Override: only messages at or after F (epoch seconds). Takes
                         precedence over --days.
    --max-chars N        Truncate each emitted message to N chars (default 2000).
    --max-total-chars N  Cap on total message text (default 200000); the newest
                         messages are kept. Must be >= 0.
    --include-tools      Also emit (scrubbed) tool results. Off by default: they are
                         most of the volume and most of the secret/PHI surface.

Output (stdout): a header line
    memrem-extract:v1 window_start=<UTC ISO> run_started=<epoch>
(run_started is the next run's cutoff), an optional "(budget reached: …)" note, then
messages grouped by file, tagged [USER|ASSISTANT|TOOL YYYY-MM-DD HH:MMZ].
Skipped: harness records (isMeta, compaction summaries, side-chains), <system-reminder>
blocks, tool_use inputs, and tool results that contain an earlier memrem dump.
Diagnostics go to stderr. Exit 0 normally, 2 on a bad argument.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, NamedTuple

# --- Secret / structured-credential redaction (applied to every emitted string) ---
# Three passes, in order: specific shapes, then secret-named key/value pairs, then generic
# catch-alls. Policy: lean toward over-redacting secrets, but leave ordinary facts intact.

_PRIVATE_KEY_BEGIN = r'-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----'   # PEM and PGP
_PRIVATE_KEY_END = r'-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----'

# A quoted value: escaped JSON inside tool output (\"...\"), then "..." and '...' with
# backslash escapes, so an escaped quote inside the value does not end it early.
_QUOTED = (r'\\"(?:(?!\\")[^\n])*\\"'
           r'|"(?:[^"\\\n]|\\.)*"'
           r"|'(?:[^'\\\n]|\\.)*'")

_SCRUB_SHAPES: list[tuple[re.Pattern[str], str]] = [
    # Private key blocks (multiline; the whole JSONL line is in memory so [\s\S] is safe)
    (re.compile(_PRIVATE_KEY_BEGIN + r'[\s\S]*?' + _PRIVATE_KEY_END), '[REDACTED-PEM]'),
    # Unterminated block (END marker lost to length truncation): redact to the end of the text.
    (re.compile(_PRIVATE_KEY_BEGIN + r'[\s\S]*'), '[REDACTED-PEM]'),
    # Provider tokens. Stripe first so it keeps its own label.
    (re.compile(r'\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}'), '[REDACTED-STRIPE]'),
    # OpenAI / Anthropic: sk-, sk_, sk-proj-…, sk-ant-api03-…  The leading \b keeps
    # words like "risk-assessment" or "task_management" intact.
    (re.compile(r'\bsk[-_][A-Za-z0-9_-]{20,}'), '[REDACTED-KEY]'),
    (re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}'), '[REDACTED-SLACK]'),
    (re.compile(r'\bgithub_pat_[A-Za-z0-9_]{30,}'), '[REDACTED-GH]'),
    (re.compile(r'\bgh[pousr]_[A-Za-z0-9]{20,}'), '[REDACTED-GH]'),
    (re.compile(r'\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}'), '[REDACTED-SENDGRID]'),
    (re.compile(r'\bkey-[0-9a-f]{32}\b'), '[REDACTED-MAILGUN]'),
    (re.compile(r'\bAKIA[0-9A-Z]{16}\b'), '[REDACTED-AWS]'),
    (re.compile(r'(?i)\baws_secret_access_key\b\s*[=:]?\s*\S+'), 'aws_secret_access_key=[REDACTED]'),
    (re.compile(r'\bAIza[0-9A-Za-z_-]{20,}'), '[REDACTED-GOOGLE]'),
    (re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+'), '[REDACTED-JWT]'),
    # Bare Authorization header. The whole value goes ("Token <x>", "Basic <x>"), and \s*
    # also takes a value written on the next line. Quoted keys are handled by the key pass.
    (re.compile(r'(?i)\bAuthorization\s*:\s*[^\n]*'), 'Authorization: [REDACTED]'),
    # "Bearer <x>": capitalized form needs only length; any-case form also needs a digit,
    # so prose ("the bearer of bad news") survives.
    (re.compile(r'\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*'), 'Bearer [REDACTED]'),
    (re.compile(r'(?i)\bbearer\s+(?=[A-Za-z._~+/-]*\d)[A-Za-z0-9._~+/-]{8,}=*'), 'Bearer [REDACTED]'),
    # Connection strings + basic-auth-in-URL (user:pass@host)
    (re.compile(r'(?i)\b(?:postgres|postgresql|mysql|mongodb|redis|amqp)://\S+'), '[REDACTED-CONN]'),
    (re.compile(r'://[^/\s:@]+:[^/\s@]+@'), '://[REDACTED-AUTH]@'),
]

_SCRUB_GENERIC: list[tuple[re.Pattern[str], str]] = [
    # .env / shell UPPER_SNAKE assignment at line start (value-redact): DB_PASS=, APP_KEY=.
    # Case-sensitive on purpose: lowercase code like "version = 1.2.3" is not a secret.
    (re.compile(r'(?m)^([ \t]*(?:export[ \t]+)?[A-Z][A-Z0-9_]{2,}[ \t]*=[ \t]*)(?:' + _QUOTED + r'|\S+)'),
     r'\1[REDACTED]'),
    # High-entropy hex blobs (>=32 hex chars) — likely keys/hashes
    (re.compile(r'\b[0-9a-fA-F]{32,}\b'), '[REDACTED-HEX]'),
    # Emails: require an alphabetic TLD so version specs like foo@1.2.3 are NOT matched.
    # The lookbehind starts a match only at the beginning of a [\w.+-] run; the old \b start
    # rescanned the run from every word boundary (quadratic on "a.a.a…" or "token-token-…").
    (re.compile(r'(?<![\w.+-])[\w.+-]+@[\w-]+\.[a-zA-Z]{2,}\b'), '[REDACTED-EMAIL]'),
]

# --- Secret-named key/value pairs ---
# A key is one run of [A-Za-z0-9_-]; the lookbehind lets a match start only at the beginning
# of a run, which keeps matching linear (the old \b(?:[a-z0-9]+[_-])*… form backtracked
# cubically on long "token-token-…" runs). Whether the key is secret is decided in Python.
_ASSIGN = re.compile(r'(?<![\w-])([A-Za-z0-9_-]+)(\\?["\']?[ \t]*(?:=>|=|:)[ \t]*)')
# After "=" (shell, logs, query strings) an unquoted value ends at whitespace, so the next
# field survives. After ":" (YAML, headers, prose) it runs to the next field delimiter, so
# multi-word passwords go; a YAML block scalar (| or >) takes its indented lines.
_VALUE_AFTER_EQUALS = re.compile(_QUOTED + r'|[^\s,;&}\]]+')
_VALUE_AFTER_COLON = re.compile(_QUOTED
                                + r'|[|>][-+]?[ \t]*\n(?:[ \t]+[^\n]*(?:\n|$))+'
                                + r'|[^\s,;&}\]][^\n,;&}\]]*')

_SECRET_WORDS = frozenset({"password", "passwd", "pwd", "secret", "token", "auth",
                           "authorization", "credential", "credentials", "apikey"})
_SECRET_PAIRS = frozenset({("api", "key"), ("private", "key")})
# Joined upper-case env names (PGPASSWORD, MYSQL_ROOTPASSWORD): match on the suffix only,
# so MAX_TOKENS stays a fact.
_UPPER_SECRET_SUFFIX = re.compile(r'[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|APIKEY)')
_CAMEL_BOUNDARY = re.compile(r'([a-z0-9])([A-Z])')


def _is_secret_key(name: str) -> bool:
    """True when a key name has a secret word as a whole part: db_password, x-auth-token,
    clientSecret, apiKey, PGPASSWORD. Not: author, credits, maxTokens, OAuth."""
    if _UPPER_SECRET_SUFFIX.fullmatch(name):
        return True
    parts = _CAMEL_BOUNDARY.sub(r'\1_\2', name).lower().replace("-", "_").split("_")
    if any(p in _SECRET_WORDS for p in parts):
        return True
    return any(pair in _SECRET_PAIRS for pair in zip(parts, parts[1:]))


def _redact_secret_assignments(s: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _ASSIGN.finditer(s):
        if m.start() < pos or not _is_secret_key(m.group(1)):
            continue
        if s.startswith("[REDACTED", m.end()):
            continue  # an earlier rule already handled this value
        value_rx = _VALUE_AFTER_EQUALS if "=" in m.group(2) else _VALUE_AFTER_COLON
        v = value_rx.match(s, m.end())
        if not v:
            continue
        out.append(s[pos:m.end()])
        out.append("[REDACTED]")
        pos = v.end()
    out.append(s[pos:])
    return "".join(out)


# Bound the text we scrub per message so a 20MB single-line tool dump doesn't get
# fully regex-scanned; we only ever emit max_chars, so scanning a modest multiple is enough.
_RAW_SLACK = 4


def scrub(s: str) -> str:
    for rx, rep in _SCRUB_SHAPES:
        s = rx.sub(rep, s)
    s = _redact_secret_assignments(s)
    for rx, rep in _SCRUB_GENERIC:
        s = rx.sub(rep, s)
    return s


def _as_text(value: object) -> str:
    """A block's "text" as a string; anything else (None, numbers) counts as no text."""
    return value if isinstance(value, str) else ""


def _text_from(content: object) -> str:
    """Recursively pull human-readable text out of a message/tool_result content."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text":
            return _as_text(content.get("text"))
        # tool_result wrapper or unknown dict that carries nested content
        if "content" in content:
            return _text_from(content["content"])
        return _as_text(content.get("text"))
    if isinstance(content, list):
        return "\n".join(_text_from(b) for b in content)
    return ""


def extract_blocks(content: object) -> tuple[str, str]:
    """Return (user_text, tool_text) from a message content, branching on block TYPE
    rather than string-sniffing. NOTE: `tool_use` *input* args are intentionally NOT
    emitted (a command like `export TOKEN=...` in tool input is dropped, not surfaced).
    """
    if isinstance(content, str):
        return content, ""
    user_parts: list[str] = []
    tool_parts: list[str] = []
    if isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                user_parts.append(_as_text(b.get("text")))
            elif t == "tool_result":
                tool_parts.append(_text_from(b.get("content")))
            # tool_use / image / other: intentionally skipped
    elif isinstance(content, dict):
        return extract_blocks([content])
    return "\n".join(p for p in user_parts if p), "\n".join(p for p in tool_parts if p)


# First word of every run's output. A later run that finds it inside a tool result is
# looking at an earlier memrem dump (old facts, already consolidated) and drops it.
SENTINEL = "memrem-extract:v1"

# Harness-injected context (CLAUDE.md, hook output), not something the user said.
_REMINDER_OPEN = "<system-reminder>"
_REMINDER_CLOSE = "</system-reminder>"
# Records that repeat or replace real conversation: skill bodies and command output
# (isMeta), compaction summaries, subagent side-chains.
_NOISE_FLAGS = ("isMeta", "isCompactSummary", "isSidechain")


# Largest epoch datetime can render (9999-12-31T23:59:59Z).
_MAX_EPOCH = 253402300799


class Entry(NamedTuple):
    """One message ready to print: `text` is already cleaned and scrubbed."""
    file: str
    epoch: float | None
    role: str  # USER | ASSISTANT | TOOL
    text: str
    fallback_time: float = 0.0  # file mtime: ranks records that carry no timestamp

    @property
    def rank_time(self) -> float:
        return self.epoch if self.epoch is not None else self.fallback_time


def parse_ts(value: object) -> float | None:
    """ISO-8601 timestamp -> epoch seconds; None when missing or malformed.
    A trailing "Z" is rewritten because datetime.fromisoformat rejects it before 3.11."""
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = dt.timestamp()
    # A value can parse yet sit outside what can be rendered back (year 9999 with a
    # negative offset): treat it as undated rather than crash when tagging.
    return epoch if 0 <= epoch <= _MAX_EPOCH else None


def strip_system_reminders(text: str) -> str:
    """Remove closed <system-reminder> blocks. A str.find loop, not a lazy regex: with many
    unclosed openers the regex rescanned to the end of the text from each one (quadratic)."""
    out: list[str] = []
    pos = 0
    while True:
        start = text.find(_REMINDER_OPEN, pos)
        if start < 0:
            break
        end = text.find(_REMINDER_CLOSE, start)
        if end < 0:
            break  # no closing tag after this opener, so none after any later one either
        out.append(text[pos:start])
        pos = end + len(_REMINDER_CLOSE)
    out.append(text[pos:])
    return "".join(out)


# Message text may quote anything (web pages, files, other transcripts). Only the
# extractor may produce structure, so inside a message every role tag is marked as quoted
# and every continuation line is prefixed: no message line can start at column 0 and pose
# as a tag, a file header, the run header or the budget note.
_ROLE_TAG = re.compile(r'\[(USER|ASSISTANT|TOOL)\b')
CONTINUATION = "  | "


def quote_structure(text: str) -> str:
    text = _ROLE_TAG.sub(r'[quoted-\1', text)
    # splitlines() knows every line break a reader may honour (\r, \v, \f, \x1c-\x1e, \x85,
    #  ,  ), not just \n; each becomes a \n followed by the prefix.
    return ("\n" + CONTINUATION).join(text.splitlines())


def format_tag(entry: Entry) -> str:
    if entry.epoch is None:
        return f"[{entry.role}]"
    when = datetime.fromtimestamp(entry.epoch, timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    return f"[{entry.role} {when}]"


def clean(text: str, max_chars: int) -> str:
    """Strip, bound, scrub, truncate. Slicing generously before scrubbing bounds the regex
    work on huge dumps; scrubbing before the final cut guarantees the output is scrubbed."""
    text = strip_system_reminders(text).strip()
    if not text:
        return ""
    cap = max(max_chars * _RAW_SLACK, 8000)
    if len(text) > cap:
        text = text[:cap]
    text = scrub(text)
    if len(text) > max_chars:
        text = text[:max_chars] + " …[trunc]"
    return quote_structure(text)


def collect(path: Path, cutoff: float, max_chars: int, include_tools: bool) -> list[Entry]:
    """Messages in one transcript newer than `cutoff`. A record without a parsable
    timestamp is kept (the file itself is already inside the window)."""
    entries: list[Entry] = []
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0

    def add(epoch: float | None, role: str, raw: str) -> None:
        text = clean(raw, max_chars)
        if text:
            entries.append(Entry(path.name, epoch, role, text, mtime))

    try:
        fh = path.open(encoding="utf-8", errors="replace")
    except OSError as e:
        print(f"  (could not open {path.name}: {e})", file=sys.stderr)
        return entries
    with fh:
        for line in fh:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue  # valid JSON but not a transcript record — skip, don't crash
            if any(record.get(flag) for flag in _NOISE_FLAGS):
                continue
            msg = record.get("message")
            if not isinstance(msg, dict):
                msg = {}
            role = record.get("type")  # the record type decides: api-request-blob copies carry message roles too
            if role not in ("user", "assistant"):
                continue
            epoch = parse_ts(record.get("timestamp"))
            if epoch is not None and epoch < cutoff:
                continue
            text, tool_text = extract_blocks(msg.get("content"))
            if role == "assistant":
                add(epoch, "ASSISTANT", text)
            else:  # user turn: may carry a real prompt and/or tool results
                add(epoch, "USER", text)
                if include_tools and SENTINEL not in tool_text:
                    add(epoch, "TOOL", tool_text)
    return entries


def select_within_budget(entries: list[Entry], budget: int) -> tuple[list[Entry], int]:
    """Keep the newest messages (by message time, not file mtime) whose texts fit in
    `budget` chars, and return them in their original order plus the number omitted.
    Selection stops at the first message that does not fit, so the kept set is always
    "everything newer than X"."""
    newest_first = sorted(range(len(entries)), key=lambda i: (entries[i].rank_time, i), reverse=True)
    kept: set[int] = set()
    total = 0
    for i in newest_first:
        if total + len(entries[i].text) > budget:
            break
        kept.add(i)
        total += len(entries[i].text)
    return [e for i, e in enumerate(entries) if i in kept], len(entries) - len(kept)


def iter_recent(base: Path, cutoff: float) -> Iterable[Path]:
    paths: list[tuple[float, Path]] = []
    for p in base.glob("*.jsonl"):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue  # deleted between glob and stat (TOCTOU) — skip
        if mtime >= cutoff:
            paths.append((mtime, p))
    return [p for _, p in sorted(paths)]


def main(argv: list[str] | None = None) -> int:
    # Taken before any transcript is read: the next run's cutoff. Anything written while
    # this run works is newer than it, so the next run still sees it.
    run_started = int(time.time())
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("transcripts_dir")
    ap.add_argument("--days", type=int, default=7, help="only messages from the last N days (>= 0)")
    ap.add_argument("--since-epoch", type=float, default=None, help="only messages at or after this epoch (overrides --days)")
    ap.add_argument("--max-chars", type=int, default=2000, help="truncate each message to N chars")
    ap.add_argument("--max-total-chars", type=int, default=200_000,
                    help="cap on total message text; the newest messages are kept (>= 0)")
    ap.add_argument("--include-tools", action="store_true",
                    help="also emit (scrubbed) tool results; off by default")
    args = ap.parse_args(argv)

    if args.days < 0:
        print("ERROR: --days must be >= 0", file=sys.stderr)
        return 2
    if args.max_total_chars < 0:
        print("ERROR: --max-total-chars must be >= 0", file=sys.stderr)
        return 2

    base = Path(args.transcripts_dir).expanduser()
    if not base.is_dir():
        print(f"ERROR: not a directory: {base}", file=sys.stderr)
        return 2

    if args.since_epoch is not None and not (
            math.isfinite(args.since_epoch) and 0 <= args.since_epoch <= _MAX_EPOCH):
        print("ERROR: --since-epoch must be an epoch between 0 and 253402300799", file=sys.stderr)
        return 2

    # Clamped at 0 so a huge --days still yields a printable window start.
    cutoff = args.since_epoch if args.since_epoch is not None else max(0.0, time.time() - args.days * 86400)
    window_start = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{SENTINEL} window_start={window_start} run_started={run_started}")

    files = iter_recent(base, cutoff)
    if not files:
        print(f"(no transcripts modified since cutoff in {base})", file=sys.stderr)
        return 0

    entries: list[Entry] = []
    for path in files:
        entries.extend(collect(path, cutoff, args.max_chars, args.include_tools))
    kept, omitted = select_within_budget(entries, args.max_total_chars)
    if omitted:
        print(f"(budget reached: {omitted} older message(s) omitted)")
    current_file = None
    for entry in kept:
        if entry.file != current_file:
            current_file = entry.file
            print(f"\n########## {entry.file} ##########")
        print(f"\n{format_tag(entry)} {entry.text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
