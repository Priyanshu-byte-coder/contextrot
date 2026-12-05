"""Tests for the Goose SQLite adapter.

Every fixture database is built here with the stdlib ``sqlite3`` module, so nothing
real or private is committed. The schema mirrors the tables and columns Goose
creates at ``CURRENT_SCHEMA_VERSION = 18`` (crates/goose/src/session/session_manager.rs),
and message content is serialized the way Goose's serde types write it:
``toolRequest``/``toolResponse`` blocks wrapping ``{"status": ..., "value": ...}``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from contextrot.adapters import ADAPTERS
from contextrot.adapters.goose import GooseAdapter, _connect
from contextrot.signals import extract_signals

_SCHEMA = """
CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TIMESTAMP);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    session_type TEXT NOT NULL DEFAULT 'user',
    working_dir TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    input_tokens INTEGER,
    accumulated_input_tokens INTEGER,
    accumulated_output_tokens INTEGER,
    accumulated_total_tokens INTEGER,
    accumulated_cache_read_tokens INTEGER,
    accumulated_cache_write_tokens INTEGER,
    model_config_json TEXT,
    parent_session_id TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_timestamp INTEGER NOT NULL,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    tokens INTEGER,
    metadata_json TEXT
);
CREATE TABLE usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    created_timestamp INTEGER NOT NULL,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    cost REAL,
    cost_source TEXT,
    is_compaction INTEGER DEFAULT 0
);
INSERT INTO schema_version (version) VALUES (18);
"""

T0 = 1_760_000_000  # seconds, as Goose's strftime('%s','now') writes them


# ---------------------------------------------------------------------------
# Fixture builder
# ---------------------------------------------------------------------------
class _Builder:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.t = T0

    def tick(self) -> int:
        self.t += 5
        return self.t

    def session(self, sid: str, *, working_dir: str = "/home/user/myapp",
                session_type: str = "user", parent: str | None = None,
                created_at: str = "2026-01-01 00:00:00", accumulated: int | None = None,
                model: str = "claude-sonnet-4-6") -> None:
        self.conn.execute(
            "INSERT INTO sessions (id, session_type, working_dir, created_at, "
            "accumulated_input_tokens, model_config_json, parent_session_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (sid, session_type, working_dir, created_at, accumulated,
             json.dumps({"model_name": model}), parent),
        )

    def message(self, sid: str, role: str, content: list | str, meta: dict | None = None,
                ts: int | None = None) -> None:
        raw = content if isinstance(content, str) else json.dumps(content)
        self.conn.execute(
            "INSERT INTO messages (session_id, role, content_json, created_timestamp, "
            "metadata_json) VALUES (?,?,?,?,?)",
            (sid, role, raw, ts if ts is not None else self.tick(),
             json.dumps(meta if meta is not None else {"userVisible": True,
                                                        "agentVisible": True})),
        )

    def prompt(self, sid: str, text: str) -> None:
        self.message(sid, "user", [{"type": "text", "text": text}])

    def assistant(self, sid: str, blocks: list, usage: dict | None = None,
                  model: str | None = None) -> None:
        meta: dict = {"userVisible": True, "agentVisible": True}
        if usage is not None:
            meta["usage"] = usage
        if model is not None:
            meta["inference"] = {"provider": "anthropic", "requestedModel": model}
        self.message(sid, "assistant", blocks, meta)

    def tool_result(self, sid: str, call_id: str, text: str = "", *,
                    error: str | None = None, is_error: bool = False) -> None:
        if error is not None:
            result: dict = {"status": "error", "error": error}
        else:
            result = {"status": "success",
                      "value": {"content": [{"type": "text", "text": text}],
                                "isError": is_error}}
        self.message(sid, "user", [{"type": "toolResponse", "id": call_id,
                                    "toolResult": result}])

    def ledger(self, sid: str, *, inp: int | None, out: int | None,
               cache_read: int | None = 0, cache_write: int | None = 0,
               model: str | None = "claude-sonnet-4-6", cost_source: str | None = "estimated",
               compaction: int = 0, ts: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO usage_ledger (session_id, created_timestamp, model, input_tokens, "
            "output_tokens, total_tokens, cache_read_tokens, cache_write_tokens, cost, "
            "cost_source, is_compaction) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sid, ts if ts is not None else self.t, model, inp, out,
             None if inp is None or out is None else inp + out,
             cache_read, cache_write, 0.01, cost_source, compaction),
        )


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def tool_req(call_id: str, name: str, **args: object) -> dict:
    return {"type": "toolRequest", "id": call_id,
            "toolCall": {"status": "success", "value": {"name": name, "arguments": args}}}


def usage(inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> dict:
    """MessageUsage as Goose serializes it into metadata_json (camelCase)."""
    return {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out,
            "cacheReadTokens": cache_read, "cacheWriteTokens": cache_write}


def _main_session(b: _Builder) -> None:
    """A three-request session with a failed edit, a retry, and a sub-agent."""
    b.session("ses_main")
    b.prompt("ses_main", "please fix the bug in a.py")

    # Request 1: read a.py. Goose's input_tokens include cache: 10 fresh + 20000 write.
    b.assistant("ses_main", [text("Looking at the file."),
                             tool_req("t1", "developer__text_editor", command="view",
                                      path="/home/user/myapp/a.py")],
                usage=usage(20010, 80, 0, 20000))
    b.ledger("ses_main", inp=20010, out=80, cache_read=0, cache_write=20000)
    b.tool_result("ses_main", "t1", "def f():\n    return 1\n")

    # Request 2: an edit that fails.
    b.assistant("ses_main", [tool_req("t2", "developer__edit", path="/home/user/myapp/a.py",
                                      before="x", after="y")],
                usage=usage(30000, 60, 20000, 9960))
    b.ledger("ses_main", inp=30000, out=60, cache_read=20000, cache_write=9960)
    b.tool_result("ses_main", "t2", error="-32602: before text not found in file")

    # Request 3: self-corrected retry of the same edit, on another model.
    b.assistant("ses_main", [text("I apologize, let me fix that."),
                             tool_req("t3", "developer__edit", path="/home/user/myapp/a.py",
                                      before="return 1", after="return 2")],
                usage=usage(140000, 30, 130000, 9978))
    b.ledger("ses_main", inp=140000, out=30, cache_read=130000, cache_write=9978,
             model="claude-opus-4-6")
    b.tool_result("ses_main", "t3", "ok")

    # A second human prompt opens a new turn; request 4 runs a failing shell command.
    b.prompt("ses_main", "now run the tests")
    b.assistant("ses_main", [tool_req("t4", "developer__shell",
                                      command="pytest -q\nsecond line")],
                usage=usage(141000, 20, 140000, 900))
    b.ledger("ses_main", inp=141000, out=20, cache_read=140000, cache_write=900)
    b.tool_result("ses_main", "t4", "1 failed", is_error=True)

    # Rows that are not model calls and must not become steps.
    b.ledger("ses_main", inp=500000, out=900, cost_source="carried_forward", model=None)
    b.ledger("ses_main", inp=90000, out=400, compaction=1)

    # Sub-agent spawned by ses_main (two requests) and a grandchild (one).
    b.session("ses_child", session_type="sub_agent", parent="ses_main",
              created_at="2026-01-01 00:01:00")
    b.ledger("ses_child", inp=100, out=10)
    b.ledger("ses_child", inp=200, out=10)
    b.session("ses_grandchild", session_type="sub_agent", parent="ses_child",
              created_at="2026-01-01 00:02:00")
    b.ledger("ses_grandchild", inp=50, out=5)


def _build(path: Path, populate=_main_session, schema: str = _SCHEMA) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(schema)
        populate(_Builder(conn))
        conn.commit()
    finally:
        conn.close()
    return path


def _db(tmp_path: Path, populate=_main_session) -> Path:
    return _build(tmp_path / "sessions" / "sessions.db", populate)


def _parse_all(tmp_path: Path, data_dir: Path | None = None):
    adapter = GooseAdapter()
    paths = adapter.discover(data_dir if data_dir is not None else tmp_path)
    return [adapter.parse(p) for p in paths]


def _main(tmp_path: Path):
    _db(tmp_path)
    [session] = _parse_all(tmp_path)
    assert session is not None
    return session


@pytest.fixture
def no_goose_env(monkeypatch, tmp_path: Path):
    """Point every default location at an empty temp home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in ("GOOSE_PATH_ROOT", "XDG_DATA_HOME", "APPDATA"):
        monkeypatch.delenv(var, raising=False)
    return home


# ---------------------------------------------------------------------------
# 1-2. Discovery
# ---------------------------------------------------------------------------
def test_registered():
    assert isinstance(ADAPTERS["goose"], GooseAdapter)


def test_discovers_default_xdg_location(no_goose_env: Path):
    db = _build(no_goose_env / ".local" / "share" / "goose" / "sessions" / "sessions.db")
    paths = GooseAdapter().discover()
    assert paths == [db]  # one top-level session; sub-agents excluded


def test_discovers_goose_path_root(no_goose_env: Path, tmp_path: Path, monkeypatch):
    root = tmp_path / "goose-root"
    db = _build(root / "data" / "sessions" / "sessions.db")
    monkeypatch.setenv("GOOSE_PATH_ROOT", str(root))
    assert GooseAdapter().discover() == [db]


def test_relative_goose_path_root_is_ignored(no_goose_env: Path, monkeypatch):
    # Goose itself only honours an absolute GOOSE_PATH_ROOT.
    monkeypatch.setenv("GOOSE_PATH_ROOT", "relative/root")
    assert GooseAdapter().discover() == []


def test_discovers_xdg_data_home(no_goose_env: Path, tmp_path: Path, monkeypatch):
    xdg = tmp_path / "xdg"
    db = _build(xdg / "goose" / "sessions" / "sessions.db")
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    assert GooseAdapter().discover() == [db]


def test_discovers_windows_appdata(no_goose_env: Path, tmp_path: Path, monkeypatch):
    appdata = tmp_path / "AppData" / "Roaming"
    db = _build(appdata / "Block" / "goose" / "data" / "sessions" / "sessions.db")
    monkeypatch.setenv("APPDATA", str(appdata))
    assert GooseAdapter().discover() == [db]


def test_discovers_macos_application_support(no_goose_env: Path):
    db = _build(no_goose_env / "Library" / "Application Support" / "Block" / "goose"
                / "sessions" / "sessions.db")
    assert GooseAdapter().discover() == [db]


@pytest.mark.parametrize("which", ["data_dir", "sessions_dir", "db_file"])
def test_explicit_data_dir_override(tmp_path: Path, no_goose_env: Path, which: str):
    db = _db(tmp_path / "custom")
    target = {
        "data_dir": tmp_path / "custom",
        "sessions_dir": tmp_path / "custom" / "sessions",
        "db_file": db,
    }[which]
    adapter = GooseAdapter()
    paths = adapter.discover(target)
    assert paths == [db]
    session = adapter.parse(paths[0])
    assert session is not None and session.session_id == "ses_main"


def test_explicit_data_dir_does_not_fall_back_to_defaults(no_goose_env: Path, tmp_path: Path):
    _build(no_goose_env / ".local" / "share" / "goose" / "sessions" / "sessions.db")
    empty = tmp_path / "elsewhere"
    empty.mkdir()
    assert GooseAdapter().discover(empty) == []


# ---------------------------------------------------------------------------
# 3. Read-only access, including WAL
# ---------------------------------------------------------------------------
def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_never_modifies_database(tmp_path: Path):
    db = _db(tmp_path)
    before = (_digest(db), db.stat().st_mtime_ns)
    sessions = _parse_all(tmp_path)
    GooseAdapter().unreadable_note(tmp_path)
    assert sessions and sessions[0] is not None
    assert (_digest(db), db.stat().st_mtime_ns) == before
    assert sorted(p.name for p in db.parent.iterdir()) == ["sessions.db"]


def test_connection_refuses_writes(tmp_path: Path):
    conn = _connect(_db(tmp_path))
    assert conn is not None
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM usage_ledger")
    finally:
        conn.close()


def test_reads_uncheckpointed_wal_while_goose_is_open(tmp_path: Path):
    db = tmp_path / "sessions" / "sessions.db"
    db.parent.mkdir(parents=True)
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.executescript(_SCHEMA)
        _main_session(_Builder(writer))
        writer.commit()
        # Committed but not checkpointed: the rows live only in sessions.db-wal.
        assert (db.parent / "sessions.db-wal").stat().st_size > 0
        main_file = _digest(db)
        [session] = _parse_all(tmp_path)
        assert session is not None and len(session.steps) == 4
        assert _digest(db) == main_file
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# 4. Multiple sessions
# ---------------------------------------------------------------------------
def test_multiple_sessions_pair_in_discovery_order(tmp_path: Path):
    def populate(b: _Builder) -> None:
        _main_session(b)
        b.session("ses_second", working_dir="/home/user/other",
                  created_at="2026-02-01 00:00:00")
        b.prompt("ses_second", "hello")
        for _ in range(3):
            b.assistant("ses_second", [text("hi")], usage=usage(1000, 5))
            b.ledger("ses_second", inp=1000, out=5, model="gpt-5")

    _db(tmp_path, populate)
    sessions = _parse_all(tmp_path)
    assert [s.session_id for s in sessions if s] == ["ses_main", "ses_second"]
    assert sessions[1] is not None
    assert sessions[1].project == "/home/user/other"
    assert {s.model for s in sessions[1].steps} == {"gpt-5"}


def test_parse_without_jobs_returns_none(tmp_path: Path):
    assert GooseAdapter().parse(_db(tmp_path)) is None


# ---------------------------------------------------------------------------
# 5-7. Ledger parsing, cache accounting, model and timestamp
# ---------------------------------------------------------------------------
def test_one_step_per_ledger_request(tmp_path: Path):
    session = _main(tmp_path)
    assert session.source == "goose"
    assert session.session_id == "ses_main"
    assert session.project == "/home/user/myapp"
    # carried_forward and compaction rows are not model calls.
    assert len(session.steps) == 4


def test_cache_tokens_are_not_double_counted(tmp_path: Path):
    s1, s2, s3, s4 = _main(tmp_path).steps
    # Goose's input_tokens already include both cache figures.
    assert (s1.input_tokens, s1.cache_creation_tokens, s1.cache_read_tokens) == (10, 20000, 0)
    assert s1.prompt_tokens == 20010
    assert (s2.input_tokens, s2.cache_read_tokens, s2.cache_creation_tokens) == (40, 20000, 9960)
    assert s2.prompt_tokens == 30000
    assert s3.prompt_tokens == 140000
    assert s3.input_tokens == 22
    assert s4.prompt_tokens == 141000
    assert s3.output_tokens == 30


def test_cache_larger_than_input_clamps_fresh_to_zero(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "x")
        b.assistant("s", [text("y")], usage=usage(100, 1, 80, 50))
        b.ledger("s", inp=100, out=1, cache_read=80, cache_write=50)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    assert session.steps[0].input_tokens == 0


def test_model_and_timestamps_come_from_ledger(tmp_path: Path):
    session = _main(tmp_path)
    assert [s.model for s in session.steps] == [
        "claude-sonnet-4-6", "claude-sonnet-4-6", "claude-opus-4-6", "claude-sonnet-4-6",
    ]
    stamps = [s.timestamp for s in session.steps]
    assert all(t is not None and t.tzinfo is not None for t in stamps)
    assert stamps == sorted(stamps)
    assert stamps[0] is not None and stamps[0] > datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert session.started_at == stamps[0]
    assert session.ended_at == stamps[-1]


def test_millisecond_message_timestamps_are_normalised(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.message("s", "user", [text("go")], ts=T0 * 1000)
        b.message("s", "assistant", [text("done")], meta={"usage": usage(10, 1)},
                  ts=(T0 + 5) * 1000)

    # No ledger rows: steps come from message usage, timestamps from messages.
    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    assert session.steps[0].timestamp == datetime.fromtimestamp(T0 + 5, tz=timezone.utc)


# ---------------------------------------------------------------------------
# 8-10. Tool calls, targets and outcomes
# ---------------------------------------------------------------------------
def test_tool_calls_targets_and_outcomes(tmp_path: Path):
    s1, s2, s3, s4 = _main(tmp_path).steps

    [read] = s1.tool_calls
    assert read.name == "read"  # legacy text_editor view -> read
    assert read.tool_use_id == "t1"
    assert read.target == "/home/user/myapp/a.py"
    assert not read.is_error
    assert read.result_chars == len("def f():\n    return 1\n")
    assert s1.assistant_text == "Looking at the file."

    [failed] = s2.tool_calls
    assert failed.name == "edit"  # extension prefix stripped
    assert failed.is_error
    assert "not found" in failed.error_text

    [retry] = s3.tool_calls
    assert (retry.name, retry.target, retry.is_error) == ("edit", failed.target, False)
    assert "I apologize" in s3.assistant_text

    [shell] = s4.tool_calls
    assert shell.name == "shell"
    assert shell.target == "pytest -q"  # first line only
    assert shell.is_error  # CallToolResult.isError
    assert shell.error_text == "1 failed"


def test_signals_see_retry_and_failures(tmp_path: Path):
    sigs = extract_signals(_main(tmp_path), 200_000).steps
    assert sigs[1].tool_error and sigs[1].edit_failure
    assert sigs[2].retry
    assert sigs[2].self_correction


def test_unparseable_tool_call_is_an_error(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "go")
        bad = {"type": "toolRequest", "id": "bad",
               "toolCall": {"status": "error", "error": "invalid JSON arguments"}}
        b.assistant("s", [bad], usage=usage(10, 1))
        b.ledger("s", inp=10, out=1)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    [call] = session.steps[0].tool_calls
    assert call.is_error and call.name == "unknown"
    assert "invalid JSON" in call.error_text


# ---------------------------------------------------------------------------
# 11-12. User messages and turns
# ---------------------------------------------------------------------------
def test_user_message_chars_count_prompts_not_tool_results(tmp_path: Path):
    session = _main(tmp_path)
    assert session.user_message_chars == len("please fix the bug in a.py") + len(
        "now run the tests"
    )


def test_turn_boundaries(tmp_path: Path):
    session = _main(tmp_path)
    assert [s.starts_turn for s in session.steps] == [True, False, False, True]


def test_hidden_user_messages_do_not_open_turns(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "real prompt")
        b.assistant("s", [text("a")], usage=usage(10, 1))
        b.ledger("s", inp=10, out=1)
        b.message("s", "user", [text("internal nudge")],
                  meta={"userVisible": False, "agentVisible": True})
        b.assistant("s", [text("b")], usage=usage(20, 1))
        b.ledger("s", inp=20, out=1)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    assert [s.starts_turn for s in session.steps] == [True, False]
    assert session.user_message_chars == len("real prompt")


def test_request_split_across_messages_is_one_step(tmp_path: Path):
    # Usage sits on the request's last assistant message; earlier ones join it.
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "go")
        b.assistant("s", [text("thinking out loud")])
        b.assistant("s", [tool_req("c1", "developer__shell", command="ls")],
                    usage=usage(500, 9))
        b.ledger("s", inp=500, out=9)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    [step] = session.steps
    assert step.assistant_text == "thinking out loud"
    assert [c.target for c in step.tool_calls] == ["ls"]


def test_count_mismatch_keeps_every_ledger_row(tmp_path: Path):
    # An errored request left a message without usage; tokens must still be exact.
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "go")
        b.assistant("s", [tool_req("c1", "developer__shell", command="ls")],
                    usage=usage(100, 1))
        b.ledger("s", inp=100, out=1)
        b.prompt("s", "again")
        b.assistant("s", [text("provider error")])  # no usage, no ledger row
        b.prompt("s", "once more")
        b.assistant("s", [tool_req("c2", "developer__shell", command="pwd")],
                    usage=usage(300, 2))
        b.ledger("s", inp=300, out=2)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    assert [s.prompt_tokens for s in session.steps] == [100, 300]
    assert [c.target for s in session.steps for c in s.tool_calls] == ["ls", "pwd"]
    assert session.steps[1].starts_turn


# ---------------------------------------------------------------------------
# 13. Sub-agents
# ---------------------------------------------------------------------------
def test_subagents_excluded_and_counted_as_sidechain(tmp_path: Path):
    session = _main(tmp_path)
    # Two child requests plus one grandchild request, at any depth.
    assert session.sidechain_steps == 3


def test_subagent_type_without_parent_is_excluded(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("orphan", session_type="sub_agent")
        b.prompt("orphan", "x")
        b.assistant("orphan", [text("y")], usage=usage(10, 1))
        b.ledger("orphan", inp=10, out=1)

    _db(tmp_path, populate)
    assert GooseAdapter().discover(tmp_path) == []


# ---------------------------------------------------------------------------
# 14-18. Robustness
# ---------------------------------------------------------------------------
def test_missing_database(tmp_path: Path, no_goose_env: Path):
    assert GooseAdapter().discover(tmp_path / "nope") == []
    assert GooseAdapter().discover() == []
    assert GooseAdapter().unreadable_note(tmp_path / "nope") is None


def test_not_a_database(tmp_path: Path):
    bogus = tmp_path / "sessions" / "sessions.db"
    bogus.parent.mkdir()
    bogus.write_bytes(b"this is not sqlite at all" * 100)
    assert GooseAdapter().discover(tmp_path) == []


@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE unrelated (x INTEGER);",
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, working_dir TEXT);",  # no messages
    ],
)
def test_missing_tables(tmp_path: Path, schema: str):
    _build(tmp_path / "sessions" / "sessions.db", lambda b: None, schema)
    assert GooseAdapter().discover(tmp_path) == []


def test_unsupported_old_schema_without_ledger_or_usage(tmp_path: Path):
    # A pre-v3 layout: no metadata_json, no ledger. Nothing to measure.
    schema = """
    CREATE TABLE sessions (id TEXT PRIMARY KEY, working_dir TEXT NOT NULL);
    CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,
                           content_json TEXT, created_timestamp INTEGER);
    INSERT INTO sessions VALUES ('old', '/tmp/p');
    INSERT INTO messages VALUES (1, 'old', 'user', '[{"type":"text","text":"hi"}]', 1);
    INSERT INTO messages VALUES (2, 'old', 'assistant', '[{"type":"text","text":"yo"}]', 2);
    """
    _build(tmp_path / "sessions" / "sessions.db", lambda b: None, schema)
    adapter = GooseAdapter()
    paths = adapter.discover(tmp_path)
    assert len(paths) == 1
    assert adapter.parse(paths[0]) is None


def test_message_usage_used_when_ledger_table_absent(tmp_path: Path):
    schema = _SCHEMA.replace("CREATE TABLE usage_ledger", "CREATE TABLE not_the_ledger")

    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "go")
        b.assistant("s", [text("a")], usage=usage(1000, 5, 600, 300), model="gpt-5.1")
        b.assistant("s", [text("b")], usage=usage(2000, 5, 1900, 50))

    _build(tmp_path / "sessions" / "sessions.db", populate, schema)
    [session] = _parse_all(tmp_path)
    assert session is not None
    assert [s.prompt_tokens for s in session.steps] == [1000, 2000]
    assert session.steps[0].input_tokens == 100
    assert session.steps[0].model == "gpt-5.1"
    assert session.steps[1].model == "claude-sonnet-4-6"  # from model_config_json


def test_malformed_json_is_skipped(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.message("s", "user", "{not json", meta=None)
        b.prompt("s", "real prompt")
        b.message("s", "assistant", "[truncated")
        b.conn.execute(
            "INSERT INTO messages (session_id, role, content_json, created_timestamp, "
            "metadata_json) VALUES ('s', 'assistant', ?, ?, '{oops')",
            (json.dumps([tool_req("c1", "developer__shell", command="ls")]), b.tick()),
        )
        b.assistant("s", [text("fine"), "not-a-block", {"type": "text", "text": 5}],
                    usage=usage(10, 1))
        b.ledger("s", inp=10, out=1)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    [step] = session.steps
    assert step.prompt_tokens == 10
    assert step.assistant_text == "fine"
    assert [c.target for c in step.tool_calls] == ["ls"]


def test_null_token_values(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("s")
        b.prompt("s", "go")
        b.assistant("s", [text("a")], usage={"inputTokens": None})
        b.ledger("s", inp=None, out=None, cache_read=None, cache_write=None, model=None)
        b.assistant("s", [text("b")], usage=usage(50, 2))
        b.ledger("s", inp=50, out=None, cache_read=None, cache_write=20)

    _db(tmp_path, populate)
    [session] = _parse_all(tmp_path)
    assert session is not None
    first, second = session.steps
    assert (first.prompt_tokens, first.output_tokens, first.model) == (0, 0, "unknown")
    assert (second.input_tokens, second.cache_creation_tokens, second.output_tokens) == (30, 20, 0)


def test_empty_session_returns_none(tmp_path: Path):
    def populate(b: _Builder) -> None:
        b.session("empty")

    _db(tmp_path, populate)
    adapter = GooseAdapter()
    paths = adapter.discover(tmp_path)
    assert len(paths) == 1
    assert adapter.parse(paths[0]) is None


# ---------------------------------------------------------------------------
# Unreadable data (pre-ledger sessions and legacy .jsonl files)
# ---------------------------------------------------------------------------
def test_unreadable_note_reports_pre_ledger_and_legacy_sessions(tmp_path: Path):
    def populate(b: _Builder) -> None:
        _main_session(b)
        b.session("ses_pre_ledger", accumulated=12345)

    db = _db(tmp_path, populate)
    (db.parent / "20250101_120000.jsonl").write_text('{"working_dir": "/x"}\n')
    note = GooseAdapter().unreadable_note(tmp_path)
    assert note is not None
    assert note.startswith("2 Goose sessions predate")


def test_unreadable_note_silent_when_everything_is_readable(tmp_path: Path):
    _db(tmp_path)
    assert GooseAdapter().unreadable_note(tmp_path) is None
