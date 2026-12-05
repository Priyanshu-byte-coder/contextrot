"""OpenTelemetry GenAI spans adapter.

Reads traces that an OpenTelemetry Collector wrote to a local file, and turns the
spans that follow the GenAI semantic conventions into Sessions. contextrot never
talks to a collector or a backend: the Collector's ``file`` exporter (in the core
and contrib distributions) writes the file, and this adapter only reads it. See
``docs/otel-genai.md`` and ``examples/otel/collector.yaml``.

File format. With ``format: json`` the exporter writes "newline-delimited OTLP
JSON, one line per batch": every line is one ``TracesData`` object,
``{"resourceSpans": [{"resource": ..., "scopeSpans": [{"scope": ..., "spans":
[...]}]}]}``. Following the OTLP/JSON encoding, ``traceId``/``spanId`` are hex
strings, 64-bit integers (timestamps, ``intValue``) are usually decimal strings,
and attributes are ``[{"key": ..., "value": AnyValue}]`` lists. Lines that aren't
trace data, don't parse, or were cut off mid-write are skipped. The file is
opened read-only and never modified.

Which spans become steps. A step is one model call: a span whose
``gen_ai.operation.name`` is an inference operation (``chat``,
``text_completion``, ``generate_content``, ``realtime_inference``) **and** that
carries ``gen_ai.usage.input_tokens``. Inference spans without that attribute are
counted (see ``unreadable_note``) but never turned into a step with an invented
size. ``execute_tool`` spans become ToolCalls. ``invoke_agent``, ``embeddings``,
retrieval and every other operation are orchestration or non-conversational and
are not steps. The span name is never used to classify a span.

Token accounting. The conventions define ``gen_ai.usage.input_tokens`` as
*including* cached tokens: ``gen_ai.usage.cache_read.input_tokens`` and
``gen_ai.usage.cache_write.input_tokens`` "SHOULD be included in
``gen_ai.usage.input_tokens``". So::

    cache_read  = min(cache_read, input)
    cache_write = min(cache_write, input - cache_read)
    fresh_input = input - cache_read - cache_write

and ``Step.prompt_tokens`` equals the recorded ``input_tokens`` exactly. Clamping
only matters for an inconsistent breakdown (cache figures that exceed the total);
it keeps the recorded total authoritative. ``gen_ai.usage.cache_creation.input_tokens``
is accepted as an alias for the write figure, since some instrumentations emitted
that name before ``cache_write`` was settled. A missing ``output_tokens`` reads as
0; it doesn't feed context fill.

Model. ``gen_ai.request.model``, falling back to ``gen_ai.response.model``, then
``"unknown"``.

Sessions and turns. Spans carrying ``gen_ai.conversation.id`` (on the span, or
inherited from the nearest ancestor that has one) are grouped by that id within
a ``service.name``. Spans without one are grouped per trace, under an internal
``otel-trace-<traceId>`` id. That is a grouping key, not a conversation id, and
unrelated traces are never merged. The spec has no turn attribute, so within a
session the first inference span of each trace opens a turn. ``service.name`` is
the project.

Tool calls. An ``execute_tool`` span is attached to its nearest inference-span
ancestor in the same trace. The conventions model tool spans as siblings of the
model call under an ``invoke_agent`` span, so most need the fallback: the latest
inference span in the same trace that started before the tool, preferring one
under the same parent. A tool with neither is dropped, never attached across
traces. Arguments (opt-in in the conventions) are read only to find a target
(``path``, ``command``, ...). The result (also opt-in) is reduced to its size.
Neither is kept.

Sub-agents. ``invoke_agent`` spans are orchestration and nesting alone doesn't
make a sub-agent, so ``sidechain_steps`` stays 0. A sub-agent with its own
``gen_ai.conversation.id`` already forms its own session.
"""

from __future__ import annotations

import json
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from contextrot.adapters.base import SessionAdapter
from contextrot.models import Session, Step, ToolCall

ENV_FILE = "CONTEXTROT_OTEL_FILE"
DEFAULT_FILE = "contextrot-otel-traces.jsonl"

INFERENCE_OPERATIONS = frozenset(
    {"chat", "text_completion", "generate_content", "realtime_inference"}
)
TOOL_OPERATION = "execute_tool"

_INPUT = "gen_ai.usage.input_tokens"
_OUTPUT = "gen_ai.usage.output_tokens"
_CACHE_READ = "gen_ai.usage.cache_read.input_tokens"
_CACHE_WRITE = "gen_ai.usage.cache_write.input_tokens"
_CACHE_WRITE_ALIASES = (_CACHE_WRITE, "gen_ai.usage.cache_creation.input_tokens")

# Tool argument keys used as the retry/re-read "target", in priority order.
_TARGET_KEYS = ("path", "file_path", "filePath", "command", "url", "pattern", "query")

_STATUS_ERROR = 2  # STATUS_CODE_ERROR


# ---------------------------------------------------------------------------
# Data-dir resolution
# ---------------------------------------------------------------------------
def _default_dirs() -> list[Path]:
    """Where a trace file is looked for when nothing is passed, in order."""
    out: list[Path] = []

    def add(p: Path) -> None:
        if p not in out:
            out.append(p)

    add(Path.home() / ".contextrot" / "otel")  # the documented default
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and Path(xdg).is_absolute():
        add(Path(xdg) / "contextrot" / "otel")
    add(Path.home() / ".local" / "share" / "contextrot" / "otel")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        add(Path(local_appdata) / "contextrot" / "otel")
    return out


def _files_in(directory: Path) -> list[Path]:
    """Every ``*.jsonl`` in a directory, including rotated backups.

    The exporter's rotation renames old files to ``<name>-<timestamp>.jsonl``
    beside the live one, so a plain glob picks them all up; files that turn out
    not to hold trace data are dropped after reading.
    """
    try:
        return sorted(p for p in directory.glob("*.jsonl") if p.is_file())
    except OSError:
        return []


# ---------------------------------------------------------------------------
# Parsed records
# ---------------------------------------------------------------------------
@dataclass
class _Span:
    trace_id: str
    span_id: str
    parent_id: str
    start_ns: int | None
    end_ns: int | None
    attrs: dict
    status_code: int
    status_message: str
    service: str
    file: Path

    @property
    def operation(self) -> str:
        op = self.attrs.get("gen_ai.operation.name")
        return op if isinstance(op, str) else ""


@dataclass
class _Group:
    session_id: str
    project: str
    files: set[Path] = field(default_factory=set)
    inference: list[_Span] = field(default_factory=list)
    tools: list[tuple[_Span, _Span]] = field(default_factory=list)  # (tool, model call)


class OtelGenAIAdapter(SessionAdapter):
    name = "otel-genai"

    def __init__(self) -> None:
        # discover() reads the files and builds every session up front (one file
        # holds many sessions, and one session can span rotated files). Each
        # session is queued under the one path discover() returned for it, and
        # parse(path) only hands out sessions queued for that exact path: the
        # loader skips paths by mtime before parsing, so a single shared queue
        # would hand a skipped file's session to the next path asked for.
        self._jobs: dict[Path, deque[Session]] = {}
        self._skipped_inference = 0

    # -- discovery ----------------------------------------------------------
    def _trace_files(self, data_dir: Path | None) -> list[Path]:
        if data_dir is not None:
            target = Path(data_dir)
        else:
            env = os.environ.get(ENV_FILE)
            if env:
                target = Path(env)
            else:
                for directory in _default_dirs():
                    files = _files_in(directory)
                    if files:
                        return files
                return []
        if target.is_file():
            return [target] if target.suffix == ".jsonl" else []
        if target.is_dir():
            # A --data-dir may be the export folder itself or a parent holding
            # an ``otel/`` folder, the same layout as the default location.
            files = _files_in(target)
            return files or _files_in(target / "otel")
        return []

    def discover(self, data_dir: Path | None = None) -> list[Path]:
        self._jobs.clear()
        self._skipped_inference = 0
        spans = _read_spans(self._trace_files(data_dir))
        if not spans:
            return []
        groups, skipped = _group(spans)
        self._skipped_inference = skipped
        built = [(g, _build_session(self.name, g)) for g in groups]
        ready = [(g, s) for g, s in built if s is not None]
        ready.sort(key=lambda gs: gs[1].started_at or datetime.min.replace(tzinfo=timezone.utc))
        paths: list[Path] = []
        for group, session in ready:
            # The newest file the session appears in, so the --days mtime
            # pre-filter sees real recency.
            path = max(group.files, key=_mtime)
            self._jobs.setdefault(path, deque()).append(session)
            paths.append(path)
        return paths

    def parse(self, path: Path) -> Session | None:
        # Sessions sharing a path come out oldest first, as discover() listed
        # them; live.py relies on the last one parsed being the newest.
        queue = self._jobs.get(Path(path))
        if not queue:
            return None
        return queue.popleft()

    def unreadable_note(self, data_dir: Path | None = None) -> str | None:
        self.discover(data_dir)
        self._jobs.clear()
        n = self._skipped_inference
        if not n:
            return None
        return (
            f"{n} GenAI inference span{'s' if n != 1 else ''} had no "
            "gen_ai.usage.input_tokens, so context fill can't be measured for "
            f"{'them' if n != 1 else 'it'}; enable token usage in the instrumentation."
        )


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _read_spans(files: list[Path]) -> list[_Span]:
    spans: list[_Span] = []
    seen: set[tuple[str, str]] = set()
    for path in files:
        try:
            # One read of the bytes on disk: a line still being written shows up
            # as a truncated final line and is skipped below.
            raw = path.read_bytes()
        except OSError:
            continue
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line.startswith(b"{"):
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            for span in _spans_of(record, path):
                key = (span.trace_id, span.span_id)
                if span.span_id and key in seen:
                    continue  # the same span exported twice
                seen.add(key)
                spans.append(span)
    return spans


def _spans_of(record: dict, path: Path) -> list[_Span]:
    out: list[_Span] = []
    for rs in _as_list(_get(record, "resourceSpans", "resource_spans")):
        if not isinstance(rs, dict):
            continue
        resource = _attrs(_as_dict(rs.get("resource")).get("attributes"))
        service = resource.get("service.name")
        service = service if isinstance(service, str) and service else "unknown"
        for ss in _as_list(_get(rs, "scopeSpans", "scope_spans")):
            if not isinstance(ss, dict):
                continue
            for raw in _as_list(ss.get("spans")):
                if isinstance(raw, dict):
                    out.append(_span(raw, service, path))
    return out


def _span(raw: dict, service: str, path: Path) -> _Span:
    status = _as_dict(raw.get("status"))
    code = status.get("code")
    if isinstance(code, str):
        code = _STATUS_ERROR if code.upper() in ("STATUS_CODE_ERROR", "ERROR", "2") else 0
    return _Span(
        trace_id=_str(_get(raw, "traceId", "trace_id")),
        span_id=_str(_get(raw, "spanId", "span_id")),
        parent_id=_str(_get(raw, "parentSpanId", "parent_span_id")),
        start_ns=_nanos(_get(raw, "startTimeUnixNano", "start_time_unix_nano")),
        end_ns=_nanos(_get(raw, "endTimeUnixNano", "end_time_unix_nano")),
        attrs=_attrs(raw.get("attributes")),
        status_code=code if isinstance(code, int) and not isinstance(code, bool) else 0,
        status_message=_str(status.get("message")),
        service=service,
        file=path,
    )


# ---------------------------------------------------------------------------
# Grouping into sessions
# ---------------------------------------------------------------------------
def _group(spans: list[_Span]) -> tuple[list[_Group], int]:
    by_trace: dict[str, list[_Span]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(span)

    groups: dict[tuple[str, str, str], _Group] = {}
    skipped = 0
    for trace_id, trace in by_trace.items():
        by_id = {s.span_id: s for s in trace if s.span_id}
        inference = [s for s in trace if s.operation in INFERENCE_OPERATIONS]
        measured = [s for s in inference if _has_usage(s)]
        skipped += len(inference) - len(measured)
        if not measured:
            continue
        measured.sort(key=_order)

        def group_for(span: _Span, trace_id: str = trace_id, by_id: dict = by_id) -> _Group:
            conv = _conversation_id(span, by_id)
            if conv:
                key = ("conversation", span.service, conv)
                sid = conv
            else:
                # Without a trace id there is nothing safe to group on: such a
                # span is a session of its own.
                tid = trace_id or f"span-{id(span)}"
                key = ("trace", span.service, tid)
                sid = f"otel-trace-{tid}"
            group = groups.get(key)
            if group is None:
                group = groups[key] = _Group(session_id=sid, project=span.service)
            group.files.add(span.file)
            return group

        if not trace_id:
            for span in measured:
                group_for(span).inference.append(span)
            continue

        for span in measured:
            group_for(span).inference.append(span)
        for tool in (s for s in trace if s.operation == TOOL_OPERATION):
            owner = _owner(tool, by_id, measured)
            if owner is not None:
                group_for(owner).tools.append((tool, owner))
    return list(groups.values()), skipped


def _has_usage(span: _Span) -> bool:
    """True when the span records a real, parseable input-token count."""
    value = span.attrs.get(_INPUT)
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, float):
        return value >= 0 and value.is_integer()
    if isinstance(value, str):
        return value.strip().isdigit()
    return False


def _conversation_id(span: _Span, by_id: dict[str, _Span]) -> str:
    """The span's conversation id, or the nearest ancestor's."""
    current: _Span | None = span
    hops = 0
    while current is not None and hops < 64:
        conv = current.attrs.get("gen_ai.conversation.id")
        if isinstance(conv, str) and conv:
            return conv
        current = by_id.get(current.parent_id) if current.parent_id else None
        hops += 1
    return ""


def _owner(tool: _Span, by_id: dict[str, _Span], measured: list[_Span]) -> _Span | None:
    """The model call that issued this tool call, within the same trace."""
    current = by_id.get(tool.parent_id) if tool.parent_id else None
    hops = 0
    while current is not None and hops < 64:
        if current.operation in INFERENCE_OPERATIONS:
            return current if _has_usage(current) else None
        current = by_id.get(current.parent_id) if current.parent_id else None
        hops += 1
    if tool.start_ns is None:
        return None
    before = [s for s in measured if s.start_ns is not None and s.start_ns <= tool.start_ns]
    siblings = [s for s in before if s.parent_id == tool.parent_id]
    pool = siblings or before
    return max(pool, key=_order) if pool else None


def _build_session(source: str, group: _Group) -> Session | None:
    if not group.inference:
        return None
    session = Session(session_id=group.session_id, source=source, project=group.project)
    calls: dict[int, list[ToolCall]] = {}
    for tool, owner in sorted(group.tools, key=lambda pair: _order(pair[0])):
        calls.setdefault(id(owner), []).append(_tool_call(tool))

    seen_traces: set[str] = set()
    for span in sorted(group.inference, key=_order):
        if span.trace_id not in seen_traces or not span.trace_id:
            seen_traces.add(span.trace_id)
            session.mark_turn_start()
        step = _step(span)
        step.tool_calls = calls.get(id(span), [])
        session.add_step(step)

    stamps = [s.timestamp for s in session.steps if s.timestamp is not None]
    if stamps:
        session.started_at = min(stamps)
        session.ended_at = max(stamps)
    return session


# ---------------------------------------------------------------------------
# Span -> model
# ---------------------------------------------------------------------------
def _step(span: _Span) -> Step:
    attrs = span.attrs
    total = _int(attrs.get(_INPUT))
    cache_read = min(_int(attrs.get(_CACHE_READ)), total)
    write_raw = next((attrs[k] for k in _CACHE_WRITE_ALIASES if k in attrs), None)
    cache_write = min(_int(write_raw), total - cache_read)
    model = attrs.get("gen_ai.request.model") or attrs.get("gen_ai.response.model")
    return Step(
        timestamp=_dt(span.start_ns),
        model=model if isinstance(model, str) and model else "unknown",
        input_tokens=total - cache_read - cache_write,
        cache_creation_tokens=cache_write,
        cache_read_tokens=cache_read,
        output_tokens=_int(attrs.get(_OUTPUT)),
    )


def _tool_call(span: _Span) -> ToolCall:
    attrs = span.attrs
    name = attrs.get("gen_ai.tool.name")
    call_id = attrs.get("gen_ai.tool.call.id")
    error_type = attrs.get("error.type")
    is_error = span.status_code == _STATUS_ERROR or bool(error_type)
    error_text = ""
    if is_error:
        parts = [str(error_type)] if error_type else []
        if span.status_message:
            parts.append(span.status_message)
        error_text = ": ".join(parts)[:500]
    return ToolCall(
        name=name if isinstance(name, str) and name else "unknown",
        tool_use_id=str(call_id) if call_id else f"span:{span.span_id}",
        target=_target(attrs.get("gen_ai.tool.call.arguments")),
        is_error=is_error,
        error_text=error_text,
        result_chars=_size(attrs.get("gen_ai.tool.call.result")),
    )


def _target(arguments: object) -> str | None:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    if not isinstance(arguments, dict):
        return None
    for key in _TARGET_KEYS:
        val = arguments.get(key)
        if isinstance(val, str) and val:
            # For shell commands, the first line is enough to identify a retry.
            return val.split("\n", 1)[0][:300]
    return None


def _size(result: object) -> int:
    if result is None:
        return 0
    if isinstance(result, str):
        return len(result)
    try:
        return len(json.dumps(result, ensure_ascii=False))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# OTLP/JSON helpers
# ---------------------------------------------------------------------------
def _attrs(raw: object) -> dict:
    """``[{"key": k, "value": AnyValue}]`` -> ``{k: python value}``."""
    out: dict = {}
    for kv in _as_list(raw):
        if isinstance(kv, dict) and isinstance(kv.get("key"), str):
            out[kv["key"]] = _any_value(kv.get("value"))
    return out


def _any_value(value: object, depth: int = 0) -> object:
    if not isinstance(value, dict) or depth > 16:
        return None
    if "stringValue" in value or "string_value" in value:
        return _get(value, "stringValue", "string_value")
    if "boolValue" in value or "bool_value" in value:
        return bool(_get(value, "boolValue", "bool_value"))
    if "intValue" in value or "int_value" in value:
        raw = _get(value, "intValue", "int_value")
        try:
            return int(raw) if isinstance(raw, (int, str)) and not isinstance(raw, bool) else None
        except ValueError:
            return None
    if "doubleValue" in value or "double_value" in value:
        raw = _get(value, "doubleValue", "double_value")
        try:
            return float(raw) if isinstance(raw, (int, float, str)) else None
        except ValueError:
            return None
    if "arrayValue" in value or "array_value" in value:
        arr = _as_dict(_get(value, "arrayValue", "array_value"))
        return [_any_value(v, depth + 1) for v in _as_list(arr.get("values"))]
    if "kvlistValue" in value or "kvlist_value" in value:
        kv = _as_dict(_get(value, "kvlistValue", "kvlist_value"))
        return {
            item["key"]: _any_value(item.get("value"), depth + 1)
            for item in _as_list(kv.get("values"))
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
    if "bytesValue" in value or "bytes_value" in value:
        return _get(value, "bytesValue", "bytes_value")
    return None


def _get(d: dict, *keys: str) -> object:
    """First present key: OTLP/JSON uses camelCase, but receivers accept proto names."""
    for key in keys:
        if key in d:
            return d[key]
    return None


def _nanos(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        try:
            raw = int(raw)
        except ValueError:
            return None
    if isinstance(raw, float):
        raw = int(raw)
    if not isinstance(raw, int) or raw <= 0:
        return None
    return raw


def _dt(ns: int | None) -> datetime | None:
    if ns is None:
        return None
    try:
        return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _order(span: _Span) -> tuple[int, str]:
    # Spans with no usable start time sort last rather than crashing the sort.
    return (span.start_ns if span.start_ns is not None else 2**63, span.span_id)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []
