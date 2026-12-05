# Reading OpenTelemetry GenAI spans

contextrot can analyse any agent whose instrumentation emits spans that follow the
[OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-spans.md)
and record token usage. It does **not** work with every agent automatically: the agent
(or a library it uses) has to produce these spans.

contextrot never talks to a collector or a telemetry backend. A Collector running on your
machine receives the spans and writes them to a local file, and contextrot only reads that
file.

## Why a local Collector file export

OTel spans normally travel over the network, which contextrot's local-only rule forbids.
The OTLP [file exporter specification](https://opentelemetry.io/docs/specs/otel/protocol/file-exporter/)
for language SDKs is still marked *Development*, and not every SDK implements it.

The supported route is the Collector's
[`file` exporter](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/exporter/fileexporter/README.md):

- It ships in the core (`otelcol`) and contrib (`otelcol-contrib`) distributions.
- It writes "newline-delimited OTLP JSON, one line per batch". Each line is one OTLP
  `TracesData` object (`{"resourceSpans": [...]}`).
- Its trace support is **alpha**, so its behaviour may change between Collector releases.

## 1. Run a loopback-only Collector

Use [`examples/otel/collector.yaml`](../examples/otel/collector.yaml):

```sh
mkdir -p ~/.contextrot/otel && cd ~/.contextrot/otel
otelcol-contrib --config /path/to/contextrot/examples/otel/collector.yaml
```

- **Loopback only.** The [OTLP receiver](https://github.com/open-telemetry/opentelemetry-collector/blob/main/receiver/otlpreceiver/README.md)
  listens on `127.0.0.1:4317` (gRPC) and `127.0.0.1:4318` (HTTP, path `/v1/traces`).
  Keep both endpoints on `127.0.0.1`. A `0.0.0.0` endpoint would accept spans from your
  whole network.
- **History is kept.** The exporter appends to `./contextrot-otel-traces.jsonl` (`append: true`), so
  restarting the Collector keeps existing history.
- **No rotation.** The exporter does not allow `append` together with `rotation`, so the
  example doesn't rotate. If you configure rotation instead, the rotated files
  (`<name>-<timestamp>.jsonl` beside the live one) are read too.

## 2. Point the instrumented agent at it

For instrumentation that honours the standard OpenTelemetry environment variables:

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_TRACES_EXPORTER=otlp
```

These variables only say *where* spans go. They do not instrument anything: the agent or
an instrumentation library must actually emit GenAI spans with token usage.

## 3. Run contextrot

contextrot looks for `*.jsonl` trace files in the first of these folders that has any:

1. `~/.contextrot/otel/` (the default)
2. `$XDG_DATA_HOME/contextrot/otel/`
3. `~/.local/share/contextrot/otel/`
4. `%LOCALAPPDATA%\contextrot\otel\` on Windows

There are two ways to point it somewhere else:

- Set `CONTEXTROT_OTEL_FILE` to the file or its folder.
- Pass `--data-dir` with the file, or with a folder of `.jsonl` files.

contextrot ignores `.jsonl` files that don't contain trace data.

## What has to be on the spans

| Attribute | Used for | Required |
|---|---|---|
| `gen_ai.operation.name` | Identifying the span type: `chat`, `text_completion`, `generate_content` and `realtime_inference` are model calls; `execute_tool` is a tool call | yes |
| `gen_ai.usage.input_tokens` | Context size | yes, on model calls |
| `gen_ai.usage.cache_read.input_tokens` | Cache reads | if the provider reports them |
| `gen_ai.usage.cache_write.input_tokens` | Cache writes | if the provider reports them |
| `gen_ai.usage.output_tokens` | Output tokens | recommended |
| `gen_ai.request.model`, then `gen_ai.response.model` | Model and context window | recommended |
| `gen_ai.conversation.id` | Grouping spans into sessions | recommended |
| `gen_ai.tool.name`, `gen_ai.tool.call.id` | Tool calls | on `execute_tool` |
| `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result` | Tool target (retry and re-read detection), result size | optional (opt-in) |
| `service.name` (resource) | Project | recommended |

Spans that are never counted as steps:

- **Model calls without `gen_ai.usage.input_tokens`.** contextrot never invents a size;
  `contextrot doctor` reports how many were skipped.
- **Orchestration and non-conversational spans:** `embeddings`, `invoke_agent`,
  `retrieval` and every other operation.

Spans are classified by `gen_ai.operation.name`, never by their display name.
`gen_ai.usage.cache_creation.input_tokens` is accepted as an older name for the cache-write
figure.

## Token accounting

The conventions define `gen_ai.usage.input_tokens` as **including** cache reads and cache
writes. contextrot therefore stores:

- fresh input = `input_tokens − cache_read − cache_write`
- cache creation = `cache_write`
- cache reads = `cache_read`

The step's context size equals the recorded `input_tokens` exactly. If a span reports cache
figures larger than its total, the figures are clamped so the total stays authoritative.
A missing `output_tokens` reads as 0. It doesn't affect context fill.

## Sessions, turns and tools

- **Sessions.** Spans with a `gen_ai.conversation.id` (their own, or inherited from a parent
  span) are grouped by that id within a `service.name`. Spans without one are grouped per
  trace under an internal `otel-trace-<traceId>` id. That id is a grouping key, not a
  conversation id. Separate traces are never merged without a conversation id.
- **Turns.** The conventions have no turn attribute, so the first model call of each trace
  opens a turn. If your instrumentation starts one trace per user prompt, turns are exact.
  If it starts one trace per process, the whole run is one turn.
- **Tool calls.** A tool span is attached to the model call above it in the trace. The
  conventions usually make tool spans *siblings* of the model call under `invoke_agent`.
  In that case the tool goes to the latest model call in the same trace that started
  before it, preferring one with the same parent. A tool with no such model call is
  dropped. It is never attached across traces.
- **Sub-agents.** `invoke_agent` spans aren't model calls. A nested agent with its own
  conversation id becomes its own session. One without is analysed as part of its trace,
  because nesting alone doesn't reliably mark a sub-agent.

## Sensitive data and file growth

- **Sensitive content.** Depending on the instrumentation's content-capture settings, spans
  can contain prompts, completions, tool arguments and tool results. These are
  marked *Opt-In* in the conventions. Leave content capture off unless you need it, and
  treat the trace file as private. contextrot reads tool arguments only to find a
  target, and reduces tool results to their size.
- **File growth.** With `append: true` the file grows without limit. Delete or archive it
  manually. contextrot reads the whole file on every run.
