"""Goose transcript adapter.

Goose (github.com/block/goose) has stored sessions in one SQLite database since
v1.10.0: ``{data_dir}/sessions/sessions.db``. ``data_dir`` is
``$GOOSE_PATH_ROOT/data`` when that variable holds an absolute path; otherwise
it comes from the ``etcetera`` crate's app strategy for ``Block``/``goose``,
which gives ``$XDG_DATA_HOME/goose`` (default ``~/.local/share/goose``) on Linux
and macOS and ``%APPDATA%\\Block\\goose\\data`` on Windows. Older macOS builds
used ``~/Library/Application Support/Block/goose``, which is probed too.

Tables read (schema as of ``CURRENT_SCHEMA_VERSION = 18`` in
``crates/goose/src/session/session_manager.rs``; every column access tolerates
older schemas):

- ``sessions`` — ``id``, ``working_dir``, ``session_type`` (``sub_agent`` marks a
  sub-agent, v5+), ``parent_session_id`` (v15+), ``model_config_json``.
- ``messages`` — ``session_id``, ``role``, ``content_json`` (a JSON list of
  content blocks tagged by ``type``: ``text``, ``toolRequest``,
  ``toolResponse``, ...), ``created_timestamp`` (seconds, or milliseconds on
  some rows — Goose itself normalises with a 10^10 threshold), and
  ``metadata_json`` (v3+; may carry the request's ``usage`` and ``inference``).
- ``usage_ledger`` (v15+) — **one row per model request**: ``created_timestamp``
  (seconds), ``model``, ``input_tokens``, ``output_tokens``,
  ``cache_read_tokens``, ``cache_write_tokens``, ``cost_source``,
  ``is_compaction``.

Token accounting. The ``sessions`` table's ``input_tokens``/``accumulated_*``
columns are the *last* request and the *running total* respectively — neither is
a per-call figure, so they are never turned into steps. Steps come from the
ledger. Two kinds of ledger row are not model calls and are dropped:
``cost_source = 'carried_forward'`` rows, which Goose inserts to back-fill the
difference between a pre-ledger session's accumulated counters and the ledger,
and ``is_compaction = 1`` rows, the out-of-band summarisation call made when
Goose compacts a conversation.

Goose normalises every provider's usage so that ``input_tokens`` already
*includes* cache reads and cache writes (``Usage::input_tokens`` is documented as
"All prompt tokens, including any served from or written to cache", and the
Anthropic parser builds it with ``Usage::from_cache_exclusive_input``). The fresh
input is therefore ``input - cache_read - cache_write``; mapping ``input``
straight across would double-count every cached token.

Turns and tool calls come from ``messages``. A ``user`` message whose content is
``toolResponse`` blocks is a tool result, not a prompt; a ``user`` message with
text is a real prompt and opens a turn. Assistant messages are grouped into one
segment per model request: the request's last assistant message carries
``metadata.usage``, which closes the segment. Segments are paired with ledger
rows in order when the counts agree, and by timestamp when they don't.

Sessions written before the ledger existed (and legacy pre-1.10 ``*.jsonl``
files, which Goose imports into the database without per-request usage) only
have session-level totals, so they can't be split into steps. They are reported
by ``unreadable_note`` rather than guessed at.

Reads are local and strictly read-only (``mode=ro``, falling back to
``immutable=1`` only when a read-only WAL open is impossible); no network
access.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from contextrot.adapters.base import SessionAdapter
from contextrot.models import Session, Step, ToolCall

DB_NAME = "sessions.db"

# Tool argument keys used as the retry/re-read "target", in priority order. Goose's
# developer tools take ``path`` (write/edit/tree, and the older text_editor) and
# ``command`` (shell); the rest cover common MCP extension shapes.
_TARGET_KEYS = (
    "path",
    "file_path",
    "filePath",
    "url",
    "pattern",
    "command",
    "query",
)

# The pre-2025 ``developer__text_editor`` tool multiplexed by ``command``. Map it to
# the read/edit vocabulary the signals layer matches on.
_TEXT_EDITOR_COMMANDS = {
    "view": "read",
    "write": "write",
    "str_replace": "edit",
    "insert": "edit",
    "undo_edit": "edit",
}

# Goose stores some timestamps in milliseconds; it normalises with this threshold.
_MS_THRESHOLD = 10_000_000_000


# ---------------------------------------------------------------------------
# Data-dir resolution
# ---------------------------------------------------------------------------
def _candidate_data_dirs() -> list[Path]:
    """Every plausible Goose data directory on this machine, in priority order."""
    out: list[Path] = []

    def add(p: Path) -> None:
        if p not in out:
            out.append(p)

    root = os.environ.get("GOOSE_PATH_ROOT")
    if root and Path(root).is_absolute():
        # Goose ignores a relative GOOSE_PATH_ROOT, so we do too.
        add(Path(root) / "data")
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and Path(xdg).is_absolute():
        add(Path(xdg) / "goose")
    home = Path.home()
    add(home / ".local" / "share" / "goose")  # Linux, and macOS (XDG strategy)
    add(home / "Library" / "Application Support" / "Block" / "goose")  # older macOS
    appdata = os.environ.get("APPDATA")
    if appdata:
        add(Path(appdata) / "Block" / "goose" / "data")  # Windows
    return out


def _db_in(directory: Path) -> Path | None:
    """The sessions.db under a data dir, its sessions/ folder, or the dir itself."""
    for candidate in (
        directory / "sessions" / DB_NAME,
        directory / DB_NAME,
        directory / "data" / "sessions" / DB_NAME,  # a GOOSE_PATH_ROOT passed as-is
    ):
        if candidate.is_file():
            return candidate
    return None


def _sessions_dirs(directory: Path) -> list[Path]:
    """Folders that may hold legacy ``*.jsonl`` sessions under a data dir."""
    return [
        d
        for d in (directory / "sessions", directory, directory / "data" / "sessions")
        if d.is_dir()
    ]


# ---------------------------------------------------------------------------
# Parsed intermediate records
# ---------------------------------------------------------------------------
@dataclass
class _LedgerRow:
    timestamp: datetime | None
    model: str
    input_tokens: int
    cache_read: int
    cache_write: int
    output_tokens: int

    def step(self) -> Step:
        # Goose's input_tokens already include both cache figures (see module
        # docstring); strip them so prompt_tokens isn't double-counted.
        fresh = max(0, self.input_tokens - self.cache_read - self.cache_write)
        return Step(
            timestamp=self.timestamp,
            model=self.model,
            input_tokens=fresh,
            cache_creation_tokens=self.cache_write,
            cache_read_tokens=self.cache_read,
            output_tokens=self.output_tokens,
        )


@dataclass
class _Segment:
    """The assistant output of one model request, plus what preceded it."""

    starts_turn: bool = False
    timestamp: datetime | None = None
    texts: list[str] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    usage: _LedgerRow | None = None  # from message metadata, when present
    # True when the segment is known to be one model request: closed by its usage
    # metadata, or (in databases with no usage metadata) one assistant message.
    request: bool = False


class GooseAdapter(SessionAdapter):
    name = "goose"

    def __init__(self) -> None:
        # Parse jobs queued by discover(), consumed one-per-path by parse():
        # (database, session_id). discover() returns the database path once per
        # session, the same contract as OpenCode's single-database mode.
        self._jobs: deque[tuple[Path, str]] = deque()

    # -- discovery ----------------------------------------------------------
    def _databases(self, data_dir: Path | None) -> list[Path]:
        if data_dir is not None:
            data_dir = Path(data_dir)
            if data_dir.is_file():
                return [data_dir] if data_dir.name.endswith(".db") else []
            db = _db_in(data_dir)
            return [db] if db is not None else []
        out: list[Path] = []
        seen: set[str] = set()
        for directory in _candidate_data_dirs():
            db = _db_in(directory)
            if db is None:
                continue
            try:
                key = str(db.resolve())
            except OSError:
                key = str(db)
            if key not in seen:
                seen.add(key)
                out.append(db)
        return out

    def discover(self, data_dir: Path | None = None) -> list[Path]:
        self._jobs.clear()
        paths: list[Path] = []
        for db in self._databases(data_dir):
            for sid in _top_level_session_ids(db):
                self._jobs.append((db, sid))
                paths.append(db)
        return paths

    # -- parsing ------------------------------------------------------------
    def parse(self, path: Path) -> Session | None:
        if not self._jobs:
            return None
        db, session_id = self._jobs.popleft()
        conn = _connect(db)
        if conn is None:
            return None
        try:
            return self._parse_session(conn, session_id)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def unreadable_note(self, data_dir: Path | None = None) -> str | None:
        """Sessions that only carry session-level totals, so can't become steps."""
        if data_dir is not None:
            data_dir = Path(data_dir)
            dirs = [] if data_dir.is_file() else [data_dir]
        else:
            dirs = _candidate_data_dirs()
        legacy = {
            str(f)
            for d in dirs
            for sessions in _sessions_dirs(d)
            for f in sessions.glob("*.jsonl")
        }
        pre_ledger = sum(_pre_ledger_sessions(db) for db in self._databases(data_dir))
        n = len(legacy) + pre_ledger
        if not n:
            return None
        return (
            f"{n} Goose session{'s' if n != 1 else ''} predate{'' if n != 1 else 's'} "
            "Goose's per-request usage ledger and only record session totals, so "
            "they can't be split into steps; sessions recorded since are counted."
        )

    def _parse_session(self, conn: sqlite3.Connection, session_id: str) -> Session | None:
        info = _session_row(conn, session_id)
        session = Session(
            session_id=session_id,
            source=self.name,
            project=str(info.get("working_dir") or session_id),
        )
        fallback_model = _model_from_config(info.get("model_config_json"))

        segments = self._segments(conn, session, session_id, fallback_model)
        ledger = _ledger_rows(conn, session_id)

        if ledger:
            steps = _pair(ledger, segments)
        else:
            # Pre-ledger database, but the messages carry per-request usage.
            steps = [
                _with_segment(seg.usage.step(), seg)
                for seg in segments
                if seg.usage is not None
            ]
        for starts_turn, step in steps:
            if starts_turn:
                session.mark_turn_start()
            session.add_step(step)

        if not session.steps:
            return None
        stamps = [s.timestamp for s in session.steps if s.timestamp is not None]
        if stamps:
            session.started_at = min(stamps)
            session.ended_at = max(stamps)
        session.sidechain_steps = _sidechain_steps(conn, session_id)
        return session

    def _segments(
        self,
        conn: sqlite3.Connection,
        session: Session,
        session_id: str,
        fallback_model: str,
    ) -> list[_Segment]:
        """Walk messages in order, grouping assistant output per model request."""
        cols = _columns(conn, "messages")
        if not {"session_id", "role", "content_json"} <= cols:
            return []
        meta_col = "metadata_json" if "metadata_json" in cols else "NULL"
        ts_col = "created_timestamp" if "created_timestamp" in cols else "NULL"
        rows = conn.execute(
            f"SELECT role, content_json, {meta_col}, {ts_col} FROM messages "
            f"WHERE session_id = ? ORDER BY {ts_col} ASC, rowid ASC",
            (session_id,),
        ).fetchall()

        # Usage on the message is how a request boundary is known. A database
        # where no message carries it (older Goose) treats each assistant message
        # as its own request.
        parsed = [
            (role, _as_list(_load_json(content)), _as_dict(_load_json(meta)), ts)
            for role, content, meta, ts in rows
        ]
        usage_marks = any(
            role == "assistant" and isinstance(meta.get("usage"), dict)
            for role, _content, meta, _ts in parsed
        )

        segments: list[_Segment] = []
        open_seg: _Segment | None = None
        pending_turn = False
        calls_by_id: dict[str, ToolCall] = {}

        def close() -> None:
            nonlocal open_seg
            if open_seg is not None:
                segments.append(open_seg)
                open_seg = None

        for role, content, meta, raw_ts in parsed:
            if role == "user":
                responses = [b for b in content if _type_of(b) == "toolresponse"]
                for block in responses:
                    _apply_tool_response(block, calls_by_id)
                text = _joined_text(content)
                if not responses and text.strip() and meta.get("userVisible", True) is not False:
                    close()
                    session.user_message_chars += len(text)
                    pending_turn = True
            elif role == "assistant":
                if open_seg is None:
                    open_seg = _Segment(starts_turn=pending_turn)
                    pending_turn = False
                open_seg.timestamp = _ts(raw_ts) or open_seg.timestamp
                text = _joined_text(content)
                if text:
                    open_seg.texts.append(text)
                for block in content:
                    if _type_of(block) == "toolrequest":
                        call = _tool_call(block)
                        open_seg.calls.append(call)
                        if call.tool_use_id:
                            calls_by_id[call.tool_use_id] = call
                usage = _as_dict(meta.get("usage"))
                if usage and not usage.get("isCompaction"):
                    open_seg.usage = _usage_from_metadata(
                        usage, meta, open_seg.timestamp, fallback_model
                    )
                if usage or not usage_marks:
                    open_seg.request = True
                    close()
        close()
        return segments


# ---------------------------------------------------------------------------
# Pairing ledger rows (tokens) with message segments (tools, text, turns)
# ---------------------------------------------------------------------------
def _with_segment(step: Step, seg: _Segment) -> tuple[bool, Step]:
    step.tool_calls = list(seg.calls)
    step.assistant_text = "\n".join(seg.texts)
    return seg.starts_turn, step


def _pair(ledger: list[_LedgerRow], segments: list[_Segment]) -> list[tuple[bool, Step]]:
    """One step per ledger row, carrying the tool calls of its request.

    When every segment is a known request and the counts agree, pair one-to-one in
    order — the normal case, since Goose writes a ledger row and an assistant
    message for every successful request. Otherwise (a request that errored and
    left a message but no usage, or a ledger row whose message was never saved)
    each segment goes to the next unused ledger row recorded at or after it, so
    every tool call and turn boundary still lands on some step. Ledger rows are
    never dropped or duplicated: tokens stay exact even when tools can't be.
    """
    if len(ledger) == len(segments) and all(seg.request for seg in segments):
        return [_with_segment(row.step(), seg) for row, seg in zip(ledger, segments)]

    steps = [row.step() for row in ledger]
    starts = [False] * len(ledger)
    texts: list[list[str]] = [[] for _ in ledger]
    last = len(ledger) - 1
    nxt = 0  # first ledger row not yet claimed by a request
    for seg in segments:
        j = nxt
        floor = seg.timestamp.replace(microsecond=0) if seg.timestamp else None
        while j < last and floor is not None:
            row_ts = ledger[j].timestamp
            if row_ts is None or row_ts >= floor:
                break
            j += 1  # recorded before this segment: its own message was lost
        steps[j].tool_calls.extend(seg.calls)
        texts[j].extend(seg.texts)
        starts[j] = starts[j] or seg.starts_turn
        if seg.request:
            nxt = min(j + 1, last)
    for step, parts in zip(steps, texts):
        step.assistant_text = "\n".join(parts)
    return list(zip(starts, steps))


# ---------------------------------------------------------------------------
# SQLite queries (each tolerant of older or partial schemas)
# ---------------------------------------------------------------------------
def _top_level_session_ids(db: Path) -> list[str]:
    conn = _connect(db)
    if conn is None:
        return []
    try:
        cols = _columns(conn, "sessions")
        if "id" not in cols or "messages" not in _tables(conn):
            return []
        where = []
        if "parent_session_id" in cols:
            where.append("(parent_session_id IS NULL OR parent_session_id = '')")
        if "session_type" in cols:
            where.append("COALESCE(session_type, 'user') != 'sub_agent'")
        order = "created_at ASC, rowid ASC" if "created_at" in cols else "rowid ASC"
        sql = "SELECT id FROM sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = conn.execute(f"{sql} ORDER BY {order}").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(r[0]) for r in rows if r[0] is not None]


def _pre_ledger_sessions(db: Path) -> int:
    """Top-level sessions with recorded usage but not a single ledger row.

    Goose imports legacy ``.jsonl`` sessions into the database too, so a user who
    upgraded is reported here rather than under the file count.
    """
    conn = _connect(db)
    if conn is None:
        return 0
    try:
        cols = _columns(conn, "sessions")
        # Without a ledger table (a database Goose hasn't migrated to v15 yet) the
        # messages may still carry usage; don't claim sessions are unreadable.
        if "accumulated_input_tokens" not in cols or not {
            "session_id",
            "cost_source",
        } <= _columns(conn, "usage_ledger"):
            return 0
        sql = (
            "SELECT COUNT(*) FROM sessions s WHERE "
            "COALESCE(s.accumulated_input_tokens, 0) > 0"
            " AND NOT EXISTS (SELECT 1 FROM usage_ledger l WHERE l.session_id = s.id"
            " AND COALESCE(l.cost_source, '') != 'carried_forward')"
        )
        if "parent_session_id" in cols:
            sql += " AND (s.parent_session_id IS NULL OR s.parent_session_id = '')"
        row = conn.execute(sql).fetchone()
    except sqlite3.Error:
        return 0
    finally:
        conn.close()
    return int(row[0]) if row and row[0] else 0


def _session_row(conn: sqlite3.Connection, session_id: str) -> dict:
    cols = _columns(conn, "sessions") & {"working_dir", "model_config_json"}
    if not cols:
        return {}
    names = sorted(cols)
    row = conn.execute(
        f"SELECT {', '.join(names)} FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return dict(zip(names, row)) if row else {}


def _ledger_rows(conn: sqlite3.Connection, session_id: str) -> list[_LedgerRow]:
    cols = _columns(conn, "usage_ledger")
    needed = {"session_id", "input_tokens", "output_tokens"}
    if not needed <= cols:
        return []

    def col(name: str) -> str:
        return name if name in cols else "NULL"

    rows = conn.execute(
        f"SELECT {col('created_timestamp')}, {col('model')}, input_tokens, "
        f"{col('cache_read_tokens')}, {col('cache_write_tokens')}, output_tokens, "
        f"{col('cost_source')}, {col('is_compaction')} "
        "FROM usage_ledger WHERE session_id = ? ORDER BY rowid ASC",
        (session_id,),
    ).fetchall()
    out: list[_LedgerRow] = []
    for ts, model, inp, c_read, c_write, outp, cost_source, compaction in rows:
        if cost_source == "carried_forward" or _int(compaction):
            continue
        out.append(
            _LedgerRow(
                timestamp=_ts(ts),
                model=str(model) if model else "unknown",
                input_tokens=_int(inp),
                cache_read=_int(c_read),
                cache_write=_int(c_write),
                output_tokens=_int(outp),
            )
        )
    return out


def _sidechain_steps(conn: sqlite3.Connection, session_id: str) -> int:
    """Model requests made by this session's sub-agents, at any depth."""
    cols = _columns(conn, "sessions")
    if "parent_session_id" not in cols:
        return 0
    children: dict[str, list[str]] = {}
    for sid, parent in conn.execute(
        "SELECT id, parent_session_id FROM sessions WHERE parent_session_id IS NOT NULL"
    ).fetchall():
        children.setdefault(str(parent), []).append(str(sid))
    total = 0
    stack = list(children.get(session_id, []))
    seen: set[str] = {session_id}
    while stack:
        sid = stack.pop()
        if sid in seen:
            continue
        seen.add(sid)
        total += len(_ledger_rows(conn, sid))
        stack.extend(children.get(sid, []))
    return total


# ---------------------------------------------------------------------------
# Message content -> model
# ---------------------------------------------------------------------------
def _type_of(block: object) -> str:
    if not isinstance(block, dict):
        return ""
    # Serde tags are camelCase today; accept snake_case defensively.
    return str(block.get("type") or "").replace("_", "").lower()


def _joined_text(content: list) -> str:
    return "\n".join(
        b["text"]
        for b in content
        if _type_of(b) == "text" and isinstance(b.get("text"), str) and b["text"]
    )


def _tool_call(block: dict) -> ToolCall:
    wrapper = _as_dict(block.get("toolCall") or block.get("tool_call"))
    # Serialized as {"status": "success", "value": {name, arguments}} or
    # {"status": "error", "error": "..."} when the model sent an unparseable call.
    value = _as_dict(wrapper.get("value")) if "status" in wrapper else wrapper
    raw_name = str(value.get("name") or "unknown")
    args = _as_dict(value.get("arguments"))
    is_error = wrapper.get("status") == "error"
    return ToolCall(
        name=_tool_name(raw_name, args),
        tool_use_id=str(block.get("id") or ""),
        target=_target_of(args),
        is_error=is_error,
        error_text=str(wrapper.get("error") or "")[:500] if is_error else "",
    )


def _tool_name(raw: str, args: dict) -> str:
    """Strip Goose's ``extension__`` prefix so names line up with other agents."""
    name = raw.rsplit("__", 1)[-1] if "__" in raw else raw
    if name == "text_editor":
        mapped = _TEXT_EDITOR_COMMANDS.get(str(args.get("command") or ""))
        if mapped:
            return mapped
    return name


def _target_of(args: dict) -> str | None:
    for key in _TARGET_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val:
            # For shell commands, the first line is enough to identify a retry.
            return val.split("\n", 1)[0][:300]
    return None


def _apply_tool_response(block: dict, calls_by_id: dict[str, ToolCall]) -> None:
    call = calls_by_id.get(str(block.get("id") or ""))
    if call is None:
        return
    result = _as_dict(block.get("toolResult") or block.get("tool_result"))
    if result.get("status") == "error":
        call.is_error = True
        call.error_text = str(result.get("error") or "")[:500]
        return
    value = result.get("value")
    # CallToolResult {content: [...], isError} today; a bare content list in
    # older builds.
    if isinstance(value, dict):
        items = _as_list(value.get("content"))
        if value.get("isError") is True or value.get("is_error") is True:
            call.is_error = True
            call.error_text = _joined_text(items)[:500]
    else:
        items = _as_list(value)
    call.result_chars = sum(
        len(i["text"]) for i in items if isinstance(i, dict) and isinstance(i.get("text"), str)
    )


def _usage_from_metadata(
    usage: dict, meta: dict, timestamp: datetime | None, fallback_model: str
) -> _LedgerRow:
    inference = _as_dict(meta.get("inference"))
    model = (
        inference.get("resolvedModel")
        or inference.get("requestedModel")
        or fallback_model
        or "unknown"
    )
    return _LedgerRow(
        timestamp=timestamp,
        model=str(model),
        input_tokens=_int(usage.get("inputTokens")),
        cache_read=_int(usage.get("cacheReadTokens")),
        cache_write=_int(usage.get("cacheWriteTokens")),
        output_tokens=_int(usage.get("outputTokens")),
    )


def _model_from_config(raw: object) -> str:
    cfg = _as_dict(_load_json(raw))
    model = cfg.get("model_name") or cfg.get("model")
    return str(model) if isinstance(model, str) and model else ""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _connect(db: Path) -> sqlite3.Connection | None:
    """Open strictly read-only.

    ``mode=ro`` reads committed WAL frames, so a session Goose is writing right
    now is seen as of its last commit. It can fail on a WAL database when the
    ``-shm`` file is missing and can't be created (read-only media); there
    ``immutable=1`` still reads the checkpointed data. Neither ever writes.
    """
    try:
        uri = db.resolve().as_uri()
    except (OSError, ValueError):
        return None
    for params in ("mode=ro", "mode=ro&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(f"{uri}?{params}", uri=True)
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            return conn
        except sqlite3.Error:
            if conn is not None:
                conn.close()
    return None


def _tables(conn: sqlite3.Connection) -> set[str]:
    try:
        return {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error:
        return set()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if table not in _tables(conn):
        return set()
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _ts(raw: object) -> datetime | None:
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError:
            return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    seconds = raw / 1000 if raw > _MS_THRESHOLD else raw
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _load_json(raw: object) -> object:
    if not isinstance(raw, (str, bytes, bytearray)):
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0
