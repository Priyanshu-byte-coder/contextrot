"""Tests for the OpenTelemetry GenAI spans adapter.

Fixtures are OTLP JSON Lines written by the tests themselves, in the shape the
Collector's ``file`` exporter produces with ``format: json``: one ``TracesData``
object per line, camelCase field names, hex trace/span ids, 64-bit integers as
decimal strings and attributes as ``{"key", "value": AnyValue}`` lists. Nothing
real or private is committed.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from contextrot.adapters import ADAPTERS
from contextrot.adapters.otel_genai import OtelGenAIAdapter
from contextrot.analysis import load_sessions
from contextrot.signals import extract_signals

T0 = 1_760_000_000 * 10**9  # nanoseconds
TRACE_A = "0af7651916cd43dd8448eb211c80319c"
TRACE_B = "4bf92f3577b34da6a3ce929d0e0e4736"


# ---------------------------------------------------------------------------
# OTLP JSON builders
# ---------------------------------------------------------------------------
def anyv(value: object) -> dict:
    """Python value -> OTLP AnyValue, using the encodings the exporter emits."""
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}  # int64 as a decimal string
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, list):
        return {"arrayValue": {"values": [anyv(v) for v in value]}}
    if isinstance(value, dict):
        return {"kvlistValue": {"values": [{"key": k, "value": anyv(v)}
                                           for k, v in value.items()]}}
    return {"stringValue": str(value)}


def attrs(**kv: object) -> list[dict]:
    return [{"key": k.replace("__", "."), "value": anyv(v)} for k, v in kv.items()]


def span(span_id: str, *, trace: str = TRACE_A, parent: str = "", start: int = 0,
         dur: int = 1, kind: int = 3, status: dict | None = None, **kv: object) -> dict:
    out: dict = {
        "traceId": trace,
        "spanId": span_id,
        "name": str(kv.get("gen_ai__operation__name", "span")),
        "kind": kind,
        "startTimeUnixNano": str(T0 + start * 10**9),
        "endTimeUnixNano": str(T0 + (start + dur) * 10**9),
        "attributes": attrs(**kv),
        "status": status or {},
        "events": [],
        "links": [],
    }
    if parent:
        out["parentSpanId"] = parent
    return out


def chat(span_id: str, inp: int | None, out: int | None = 10, *, cache_read: int | None = None,
         cache_write: int | None = None, model: str | None = "claude-sonnet-4-6",
         op: str = "chat", **kw: object) -> dict:
    kv: dict = {"gen_ai__operation__name": op, "gen_ai__provider__name": "anthropic"}
    if model is not None:
        kv["gen_ai__request__model"] = model
    if inp is not None:
        kv["gen_ai__usage__input_tokens"] = inp
    if out is not None:
        kv["gen_ai__usage__output_tokens"] = out
    if cache_read is not None:
        kv["gen_ai__usage__cache_read__input_tokens"] = cache_read
    if cache_write is not None:
        kv["gen_ai__usage__cache_write__input_tokens"] = cache_write
    extra = {k: v for k, v in kw.items()
             if k in ("trace", "parent", "start", "dur", "kind", "status")}
    kv.update({k: v for k, v in kw.items() if k not in extra})
    return span(span_id, **extra, **kv)


def tool(span_id: str, name: str, *, call_id: str | None = None, args: object = None,
         result: object = None, error: str | None = None, **kw: object) -> dict:
    kv: dict = {"gen_ai__operation__name": "execute_tool", "gen_ai__tool__name": name}
    if call_id is not None:
        kv["gen_ai__tool__call__id"] = call_id
    if args is not None:
        kv["gen_ai__tool__call__arguments"] = args
    if result is not None:
        kv["gen_ai__tool__call__result"] = result
    status = None
    if error is not None:
        kv["error__type"] = error
        status = {"code": 2, "message": "tool failed"}
    return span(span_id, kind=1, status=status, **kw, **kv)


def agent(span_id: str, **kw: object) -> dict:
    return span(span_id, kind=1, gen_ai__operation__name="invoke_agent",
                gen_ai__agent__name="coder", **kw)


def record(*spans: dict, service: str = "my-agent", scopes: int = 1) -> dict:
    """One exporter line: TracesData with the spans split over ``scopes`` scopeSpans."""
    chunks = [list(spans[i::scopes]) for i in range(scopes)]
    return {"resourceSpans": [{
        "resource": {"attributes": attrs(service__name=service)},
        "scopeSpans": [{"scope": {"name": f"instr-{i}", "version": "1.0"}, "spans": chunk}
                       for i, chunk in enumerate(chunks)],
    }]}


def write(path: Path, *records: object, raw_tail: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n" + raw_tail, encoding="utf-8")
    return path


def agent_run() -> list[dict]:
    """A typical agent loop: invoke_agent > [chat, tool, chat, tool, chat] as siblings."""
    return [
        agent("a0", start=0, dur=60, gen_ai__conversation__id="conv-1"),
        chat("c1", 20010, 80, cache_read=0, cache_write=20000, parent="a0", start=1),
        tool("t1", "read_file", call_id="call_1", args={"path": "/work/a.py"},
             result="def f():\n    return 1\n", parent="a0", start=3),
        chat("c2", 30000, 60, cache_read=20000, cache_write=9960, parent="a0", start=5),
        tool("t2", "edit_file", call_id="call_2",
             args=json.dumps({"path": "/work/a.py", "old": "x"}),
             error="FileNotFound", parent="a0", start=7),
        chat("c3", 140000, 30, cache_read=130000, cache_write=9978, parent="a0", start=9,
             model="claude-opus-4-6"),
        tool("t3", "edit_file", call_id="call_3", args={"path": "/work/a.py"},
             result="ok", parent="a0", start=11),
        tool("t4", "shell", args={"command": "pytest -q\n--tb=short"}, parent="a0", start=12),
    ]


def parse_all(target: Path | None) -> list:
    adapter = OtelGenAIAdapter()
    return [adapter.parse(p) for p in adapter.discover(target)]


def one(target: Path):
    [session] = parse_all(target)
    assert session is not None
    return session


@pytest.fixture
def clean_env(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in ("CONTEXTROT_OTEL_FILE", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture
def run_file(tmp_path: Path) -> Path:
    return write(tmp_path / "otel" / "traces.jsonl", record(*agent_run()))


# ---------------------------------------------------------------------------
# 1-6. Registration and discovery
# ---------------------------------------------------------------------------
def test_registered():
    assert isinstance(ADAPTERS["otel-genai"], OtelGenAIAdapter)


def test_default_location(clean_env: Path):
    path = write(clean_env / ".contextrot" / "otel" / "contextrot-otel-traces.jsonl",
                 record(*agent_run()))
    assert OtelGenAIAdapter().discover() == [path]


def test_xdg_and_localappdata_locations(clean_env: Path, tmp_path: Path, monkeypatch):
    xdg = tmp_path / "xdg"
    path = write(xdg / "contextrot" / "otel" / "t.jsonl", record(*agent_run()))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    assert OtelGenAIAdapter().discover() == [path]
    monkeypatch.delenv("XDG_DATA_HOME")
    local = tmp_path / "Local"
    path2 = write(local / "contextrot" / "otel" / "t.jsonl", record(*agent_run()))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert OtelGenAIAdapter().discover() == [path2]


def test_nothing_found_by_default(clean_env: Path):
    assert OtelGenAIAdapter().discover() == []


def test_explicit_data_dir(run_file: Path, clean_env: Path):
    assert OtelGenAIAdapter().discover(run_file.parent) == [run_file]
    # A parent holding an otel/ folder, like the default layout.
    assert OtelGenAIAdapter().discover(run_file.parent.parent) == [run_file]


def test_explicit_file(run_file: Path, clean_env: Path):
    session = one(run_file)
    assert session.source == "otel-genai"


def test_env_var_override(run_file: Path, clean_env: Path, monkeypatch):
    monkeypatch.setenv("CONTEXTROT_OTEL_FILE", str(run_file))
    assert OtelGenAIAdapter().discover() == [run_file]
    monkeypatch.setenv("CONTEXTROT_OTEL_FILE", str(run_file.parent))
    assert OtelGenAIAdapter().discover() == [run_file]


def test_rotated_files_are_read_together(tmp_path: Path):
    spans = agent_run()
    d = tmp_path / "otel"
    # The rotated backup holds the first half of the run, the live file the rest.
    write(d / "contextrot-otel-traces-2026-12-01T10-00-00.000.jsonl", record(*spans[:3]))
    live = write(d / "contextrot-otel-traces.jsonl", record(*spans[3:]))
    session = one(d)
    assert len(session.steps) == 3
    assert [c.tool_use_id for c in session.steps[0].tool_calls] == ["call_1"]
    # One session, reported at whichever of its files is newest.
    rotated = d / "contextrot-otel-traces-2026-12-01T10-00-00.000.jsonl"
    assert OtelGenAIAdapter().discover(d) in ([live], [rotated])


def test_unrelated_jsonl_is_ignored(tmp_path: Path):
    d = tmp_path / "otel"
    write(d / "claude.jsonl", {"type": "user", "message": {"content": "hi"}})
    write(d / "metrics.jsonl", {"resourceMetrics": []})
    path = write(d / "traces.jsonl", record(*agent_run()))
    assert OtelGenAIAdapter().discover(d) == [path]
    assert OtelGenAIAdapter().discover(d / "claude.jsonl") == []


# ---------------------------------------------------------------------------
# 7-11. OTLP structure, multiple traces and spans, models
# ---------------------------------------------------------------------------
def test_resource_spans_and_multiple_scopes(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(*agent_run(), scopes=3, service="svc"))
    session = one(path)
    assert session.project == "svc"
    assert len(session.steps) == 3


def test_multiple_resource_spans_in_one_line(tmp_path: Path):
    line = record(*agent_run())
    other = record(chat("x1", 500, trace=TRACE_B, start=100), service="other")
    line["resourceSpans"].extend(other["resourceSpans"])
    sessions = parse_all(write(tmp_path / "t.jsonl", line))
    assert sorted(s.project for s in sessions) == ["my-agent", "other"]


def test_multiple_traces_are_separate_sessions(tmp_path: Path):
    path = write(tmp_path / "t.jsonl",
                 record(chat("a1", 100, trace=TRACE_A, start=0),
                        chat("a2", 200, trace=TRACE_A, start=2)),
                 record(chat("b1", 300, trace=TRACE_B, start=50)))
    sessions = parse_all(path)
    assert [s.session_id for s in sessions] == [f"otel-trace-{TRACE_A}", f"otel-trace-{TRACE_B}"]
    assert [len(s.steps) for s in sessions] == [2, 1]


def test_models(run_file: Path):
    session = one(run_file)
    assert [s.model for s in session.steps] == [
        "claude-sonnet-4-6", "claude-sonnet-4-6", "claude-opus-4-6",
    ]


def test_response_model_fallback_and_missing_model(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, model=None, gen_ai__response__model="gpt-5-2026-01-01", start=0),
        chat("c2", 200, model=None, start=1),
    ))
    assert [s.model for s in one(path).steps] == ["gpt-5-2026-01-01", "unknown"]


def test_timestamps(run_file: Path):
    session = one(run_file)
    assert session.steps[0].timestamp == datetime.fromtimestamp(T0 / 1e9 + 1, tz=timezone.utc)
    assert session.started_at == session.steps[0].timestamp
    assert session.ended_at == session.steps[-1].timestamp


# ---------------------------------------------------------------------------
# 12-18. Token accounting
# ---------------------------------------------------------------------------
def test_prompt_tokens_equal_recorded_input(run_file: Path):
    s1, s2, s3 = one(run_file).steps
    assert [s.prompt_tokens for s in (s1, s2, s3)] == [20010, 30000, 140000]
    assert [s.output_tokens for s in (s1, s2, s3)] == [80, 60, 30]


def test_cache_read_and_write_are_subtracted_not_added(run_file: Path):
    s1, s2, s3 = one(run_file).steps
    assert (s1.input_tokens, s1.cache_read_tokens, s1.cache_creation_tokens) == (10, 0, 20000)
    assert (s2.input_tokens, s2.cache_read_tokens, s2.cache_creation_tokens) == (40, 20000, 9960)
    assert (s3.input_tokens, s3.cache_read_tokens, s3.cache_creation_tokens) == (22, 130000, 9978)


def test_legacy_cache_creation_alias(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(chat(
        "c1", 1000, cache_read=600,
        gen_ai__usage__cache_creation__input_tokens=300)))
    step = one(path).steps[0]
    assert (step.input_tokens, step.cache_read_tokens) == (100, 600)
    assert step.cache_creation_tokens == 300
    assert step.prompt_tokens == 1000


def test_inconsistent_cache_breakdown_is_clamped(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 1000, cache_read=900, cache_write=500, start=0),
        chat("c2", 1000, cache_read=5000, start=1),
    ))
    s1, s2 = one(path).steps
    assert (s1.input_tokens, s1.cache_read_tokens, s1.cache_creation_tokens) == (0, 900, 100)
    assert (s2.input_tokens, s2.cache_read_tokens) == (0, 1000)
    assert s1.prompt_tokens == s2.prompt_tokens == 1000


def test_spans_without_input_usage_are_skipped_and_reported(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", None, 50, start=0),  # no usage recorded
        chat("c2", 500, None, start=1),  # output missing: still a step
        chat("c3", None, start=2, gen_ai__usage__input_tokens="n/a"),
    ))
    [step] = one(path).steps
    assert (step.prompt_tokens, step.output_tokens) == (500, 0)
    note = OtelGenAIAdapter().unreadable_note(path)
    assert note is not None and note.startswith("2 GenAI inference spans")


def test_no_note_when_all_spans_measured(run_file: Path):
    assert OtelGenAIAdapter().unreadable_note(run_file) is None


def test_non_inference_operations_are_not_steps(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        agent("a0", start=0, dur=10),
        chat("e1", 900, op="embeddings", start=1),
        chat("r1", 900, op="retrieval", start=2),
        chat("x1", 900, op="invoke_agent", start=3),
        chat("g1", 100, op="generate_content", start=4),
        chat("t1", 200, op="text_completion", start=5),
        chat("rt", 300, op="realtime_inference", start=6),
        # Named like a chat span, but the operation attribute says otherwise.
        span("n1", start=7, gen_ai__operation__name="embeddings",
             gen_ai__usage__input_tokens=5000),
    ))
    assert [s.prompt_tokens for s in one(path).steps] == [100, 200, 300]


# ---------------------------------------------------------------------------
# 19-24. Tools
# ---------------------------------------------------------------------------
def test_tool_calls_targets_ids_outcomes(run_file: Path):
    s1, s2, s3 = one(run_file).steps
    [read] = s1.tool_calls
    assert (read.name, read.tool_use_id, read.target) == ("read_file", "call_1", "/work/a.py")
    assert not read.is_error
    assert read.result_chars == len("def f():\n    return 1\n")

    [failed] = s2.tool_calls
    assert failed.target == "/work/a.py"  # arguments given as a JSON string
    assert failed.is_error
    assert failed.error_text == "FileNotFound: tool failed"
    assert failed.result_chars == 0

    edit, shell = s3.tool_calls
    assert (edit.name, edit.target, edit.is_error) == ("edit_file", "/work/a.py", False)
    assert shell.target == "pytest -q"
    assert shell.tool_use_id == "span:t4"  # no gen_ai.tool.call.id: span-derived


def test_error_from_status_only_and_structured_result(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, start=0),
        span("t1", start=1, status={"code": "STATUS_CODE_ERROR", "message": "boom"},
             gen_ai__operation__name="execute_tool", gen_ai__tool__name="shell",
             gen_ai__tool__call__result={"exit": 1, "out": "x"}),
    ))
    [call] = one(path).steps[0].tool_calls
    assert call.is_error and call.error_text == "boom"
    assert call.result_chars == len(json.dumps({"exit": 1, "out": "x"}))


def test_signals_see_failure_and_retry(run_file: Path):
    sigs = extract_signals(one(run_file), 200_000).steps
    assert sigs[1].tool_error
    assert sigs[2].retry  # same (tool, target) as the failed edit


def test_tool_child_of_inference_span_uses_parent(tmp_path: Path):
    # Instrumentation that nests tools under the model call: the parent wins even
    # though a later model call started before the tool.
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, start=0, dur=20),
        chat("c2", 200, start=5),
        tool("t1", "read_file", args={"path": "a"}, parent="c1", start=10),
    ))
    s1, s2 = one(path).steps
    assert [c.target for c in s1.tool_calls] == ["a"]
    assert s2.tool_calls == []


def test_tool_with_missing_parent_falls_back_within_trace(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, start=0),
        tool("t1", "read_file", args={"path": "a"}, parent="not-exported", start=2),
        chat("c2", 200, start=4),
    ))
    s1, s2 = one(path).steps
    assert [c.target for c in s1.tool_calls] == ["a"]


def test_tool_never_attached_across_traces(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, trace=TRACE_A, start=0),
        tool("t1", "read_file", args={"path": "a"}, trace=TRACE_B, start=2),
    ))
    [session] = parse_all(path)
    assert session.steps[0].tool_calls == []


def test_tool_before_any_model_call_is_dropped(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        tool("t0", "shell", args={"command": "ls"}, start=0),
        chat("c1", 100, start=5),
    ))
    assert one(path).steps[0].tool_calls == []


def test_tool_output_not_retained(run_file: Path):
    session = one(run_file)
    blob = repr(session)
    assert "return 1" not in blob  # result reduced to its size
    assert '"old"' not in blob  # arguments read only for the target


# ---------------------------------------------------------------------------
# 25-29. Sessions, turns, ordering
# ---------------------------------------------------------------------------
def test_conversation_id_groups_traces_and_opens_turns(tmp_path: Path):
    path = write(tmp_path / "t.jsonl",
                 record(agent("a0", trace=TRACE_A, start=0, dur=10,
                              gen_ai__conversation__id="conv-9"),
                        chat("c1", 100, trace=TRACE_A, parent="a0", start=1),
                        chat("c2", 200, trace=TRACE_A, parent="a0", start=3)),
                 record(chat("c3", 300, trace=TRACE_B, start=60,
                             gen_ai__conversation__id="conv-9")))
    session = one(path)
    assert session.session_id == "conv-9"  # inherited from the invoke_agent parent
    assert [s.prompt_tokens for s in session.steps] == [100, 200, 300]
    assert [s.starts_turn for s in session.steps] == [True, False, True]


def test_same_conversation_id_in_different_services_is_not_merged(tmp_path: Path):
    path = write(tmp_path / "t.jsonl",
                 record(chat("c1", 100, gen_ai__conversation__id="c"), service="svc-a"),
                 record(chat("c2", 100, trace=TRACE_B, gen_ai__conversation__id="c"),
                        service="svc-b"))
    assert sorted(s.project for s in parse_all(path)) == ["svc-a", "svc-b"]


def test_trace_fallback_grouping_one_turn_per_trace(tmp_path: Path):
    path = write(tmp_path / "t.jsonl", record(
        chat("c1", 100, start=0), chat("c2", 200, start=1), chat("c3", 300, start=2)))
    session = one(path)
    assert session.session_id == f"otel-trace-{TRACE_A}"
    assert [s.starts_turn for s in session.steps] == [True, False, False]
    assert session.sidechain_steps == 0


def test_out_of_order_spans_are_sorted(tmp_path: Path):
    spans = agent_run()
    path = write(tmp_path / "t.jsonl", record(*reversed(spans[4:])), record(*spans[:4]))
    session = one(path)
    assert [s.prompt_tokens for s in session.steps] == [20010, 30000, 140000]
    assert [c.tool_use_id for c in session.steps[0].tool_calls] == ["call_1"]


def test_duplicate_exports_are_counted_once(tmp_path: Path):
    line = record(*agent_run())
    path = write(tmp_path / "t.jsonl", line, line)
    session = one(path)
    assert len(session.steps) == 3
    assert len(session.steps[2].tool_calls) == 2


def test_missing_trace_id_spans_stand_alone(tmp_path: Path):
    a = chat("c1", 100, start=0)
    b = chat("c2", 200, start=1)
    a["traceId"] = ""
    del b["traceId"]
    sessions = parse_all(write(tmp_path / "t.jsonl", record(a, b)))
    assert sorted(len(s.steps) for s in sessions) == [1, 1]


def test_invalid_timestamps_and_unknown_kinds(tmp_path: Path):
    a = chat("c1", 100, start=0, kind=99)
    a["startTimeUnixNano"] = "not-a-number"
    b = chat("c2", 200, start=5)
    b["startTimeUnixNano"] = int(b["startTimeUnixNano"])  # integer encoding works too
    session = one(write(tmp_path / "t.jsonl", record(a, b)))
    assert [s.prompt_tokens for s in session.steps] == [200, 100]  # untimed sorts last
    assert session.steps[1].timestamp is None


# ---------------------------------------------------------------------------
# 30-34. Robustness, no network, files untouched
# ---------------------------------------------------------------------------
def test_malformed_and_unsupported_lines(tmp_path: Path):
    path = write(tmp_path / "t.jsonl",
                 "{not json",
                 "[1, 2, 3]",
                 "",
                 json.dumps({"resourceSpans": "nope"}),
                 json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": ["x", 5]}]}]}),
                 json.dumps({"resourceLogs": []}),
                 record(chat("c1", 100, gen_ai__weird__attr={"nested": [1, 2.5, True]},
                             gen_ai__unknown="x")))
    assert [s.prompt_tokens for s in one(path).steps] == [100]


def test_incomplete_final_line(tmp_path: Path):
    whole = record(chat("c1", 100, start=0))
    partial = json.dumps(record(chat("c2", 200, start=1)))[:-25]
    path = write(tmp_path / "t.jsonl", whole, raw_tail=partial)
    assert [s.prompt_tokens for s in one(path).steps] == [100]


def test_empty_file(tmp_path: Path):
    path = tmp_path / "t.jsonl"
    path.write_text("")
    assert OtelGenAIAdapter().discover(path) == []
    assert OtelGenAIAdapter().parse(path) is None


def test_no_network(run_file: Path, monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    assert len(one(run_file).steps) == 3
    source = Path(__import__("contextrot.adapters.otel_genai", fromlist=["x"]).__file__)
    text = source.read_text(encoding="utf-8")
    for module in ("socket", "urllib", "http.client", "requests", "grpc"):
        assert f"import {module}" not in text


def test_export_files_unchanged(tmp_path: Path):
    d = tmp_path / "otel"
    a = write(d / "a.jsonl", record(*agent_run()))
    b = write(d / "b.jsonl", "{broken", raw_tail='{"resourceSpans":[')
    before = {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
              for p in (a, b)}
    adapter = OtelGenAIAdapter()
    for p in adapter.discover(d):
        adapter.parse(p)
    adapter.unreadable_note(d)
    after = {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
             for p in (a, b)}
    assert before == after
    assert sorted(p.name for p in d.iterdir()) == ["a.jsonl", "b.jsonl"]


# ---------------------------------------------------------------------------
# Session <-> file mapping (the loader skips paths by mtime before parse())
# ---------------------------------------------------------------------------
def _run_at(trace: str, prefix: str, base_tokens: int, seconds_ago: int) -> dict:
    """Three inference steps that ran ``seconds_ago`` seconds before now."""
    start = int(time.time() - T0 / 1e9) - seconds_ago
    return record(*[chat(f"{prefix}{i}", base_tokens + i, trace=trace, start=start + i)
                    for i in range(3)])


def _age(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


def test_load_sessions_skips_old_file_and_loads_recent_one(tmp_path: Path):
    d = tmp_path / "otel"
    old = write(d / "a-old.jsonl", _run_at(TRACE_A, "o", 100, 60 * 86400))
    write(d / "b-new.jsonl", _run_at(TRACE_B, "n", 900, 3600))
    _age(old, 60)  # the loader's mtime pre-filter skips this file before parse()

    sessions, _ = load_sessions(data_dir=d, days=30)
    otel = [s for s in sessions if s.source == "otel-genai"]
    assert [s.session_id for s in otel] == [f"otel-trace-{TRACE_B}"]
    assert [st.prompt_tokens for st in otel[0].steps] == [900, 901, 902]
    assert f"otel-trace-{TRACE_A}" not in {s.session_id for s in sessions}


def test_sessions_sharing_a_file_each_parse_once(tmp_path: Path):
    path = write(tmp_path / "t.jsonl",
                 record(chat("a1", 100, trace=TRACE_A, start=0),
                        chat("a2", 110, trace=TRACE_A, start=1)),
                 record(chat("b1", 200, trace=TRACE_B, start=50)))
    adapter = OtelGenAIAdapter()
    paths = adapter.discover(path)
    assert paths == [path, path]  # one entry per session, same file
    first, second = adapter.parse(path), adapter.parse(path)
    assert first is not None and second is not None
    assert [first.session_id, second.session_id] == [
        f"otel-trace-{TRACE_A}", f"otel-trace-{TRACE_B}",  # oldest first
    ]
    assert adapter.parse(path) is None  # nothing duplicated or left over


def test_parse_only_returns_sessions_of_the_given_path(tmp_path: Path):
    d = tmp_path / "otel"
    first = write(d / "a.jsonl", record(chat("a1", 100, trace=TRACE_A, start=0)))
    second = write(d / "b.jsonl", record(chat("b1", 200, trace=TRACE_B, start=50)))
    adapter = OtelGenAIAdapter()
    assert sorted(adapter.discover(d)) == [first, second]

    got = adapter.parse(second)  # out of discovery order
    assert got is not None and got.session_id == f"otel-trace-{TRACE_B}"
    assert adapter.parse(second) is None
    assert adapter.parse(tmp_path / "unrelated.jsonl") is None
    got = adapter.parse(first)
    assert got is not None and got.session_id == f"otel-trace-{TRACE_A}"
