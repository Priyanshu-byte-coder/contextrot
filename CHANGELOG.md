# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/); versioning follows
[SemVer](https://semver.org/).

## [Unreleased]

### Added

- **OpenTelemetry GenAI spans.** Agents instrumented with the OpenTelemetry GenAI
  semantic conventions can be read from a local Collector's `file` exporter (OTLP
  JSON Lines). contextrot only reads the file and never connects to a collector. Steps
  come from inference spans that record `gen_ai.usage.input_tokens`; since that figure
  already includes cache reads and writes, both are subtracted to get fresh input.
  Setup in `docs/otel-genai.md`, with a loopback-only config in `examples/otel/`.

## [2.1.0] - 2026-10-07

### Added

- **Google Antigravity, CLI and IDE.** Antigravity — which Google is moving Gemini CLI
  users onto — wasn't read at all, so a heavy Antigravity user's share showed none of it.
  It keeps each conversation as an undocumented SQLite database of protobuf blobs under
  `~/.gemini/antigravity-cli/` and `~/.gemini/antigravity-ide/`. The token usage per
  model call, the model, tool calls with their arguments, errors and command exit codes
  were decoded from real databases and checked against the plain-text transcripts
  Antigravity writes for some conversations (which carry no token counts themselves).
  Both Gemini and Claude models running inside Antigravity are recognised. Reading needs
  nothing beyond the standard library.
- **`doctor` reports data it can't read.** Older Antigravity versions saved encrypted
  `.pb` conversations; `doctor` now says how many it found rather than leaving a gap
  unexplained.

### Fixed

- `claude-opus-4-6-thinking` (Antigravity's id for Opus 4.6) grouped as plain "Opus"
  instead of "Opus 4.6".

## [2.0.0] - 2026-10-04

The question changes. contextrot used to start from the claim that agents get worse as
their context fills, and set out to prove it on your sessions. On real work that claim
often doesn't hold — and a tool that can only say "not that" leaves you with nothing. 2.0
asks the open question instead, answers the broader one, and gives you a way to add your
answer to everyone else's.

### Added

- **`contextrot factors` — what actually moves your failure rate.** The same statistics as
  the verdict, across six axes: context fill, mistakes so far, time of day, steps since you
  last spoke, model, and coding agent. Each comes back *clear* (non-overlapping confidence
  ranges and a ratio of at least 1.3), *maybe*, or *no effect*, ranked strongest first, with
  one thing to do about each clear one.

  Ordered axes compare their two **ends** rather than their best and worst group. The
  first version compared extremes, and on real data it flagged "2 earlier mistakes" against
  "1" while "5+" sat right back at baseline — noise read as a trend. Two tempting axes were
  rejected because they'd teach the wrong lesson: session length (bad sessions get
  abandoned early, so short ones look worse — the arrow points backwards) and startup
  overhead (dominated by which agent produced it). Both are written up in
  `docs/methodology.md`.

- **The short report names what *does* move your rate.** On a clean verdict, "filling the
  window isn't what's hurting you" used to be a dead end. Now the strongest other clear
  factor follows it: *"What does move it: it slips 1.7× as often at night as in the
  morning."*

- **`contextrot share` — your curve, anonymized, for a community dataset.** Prints a JSON
  block of aggregate numbers — verdict, steps and failures per fill bucket, the snowball
  table, factor comparisons, per-agent and per-model summaries — and **sends nothing**.
  `--copy` puts it on your clipboard via the OS's own tool; you read it and paste it into a
  GitHub issue yourself. No telemetry, and no data in the submit URL either.

  Never in it: project names, paths, session ids, timestamps, prompts, code, dollar
  figures, or model names from unknown vendors — a private fine-tune named after a company
  would otherwise surface under the company's name, so only public vendors appear and the
  rest pool as `other`. A test builds a corpus with a secret in its project name and paths,
  confirms the secret reached the analysis, and walks every string in the payload to prove
  it didn't leak. Counts are integers so curves can be pooled exactly. Schema in
  `docs/sharing.md`.

- **A "Share your curve" issue form** with one field: paste the block.

- **`docs/guide.md`** — every command, the status line segment by segment, troubleshooting
  and the FAQ, moved out of a README that had grown to 427 lines.

### Changed

- **Every command that parses now shows progress.** 1.9 gave the main report a progress bar
  and left `projects`, `agents`, `badge`, `waste`, `trends` and `fix` parsing the same files
  in silence.
- **One empty-state message instead of ten.** Every "no sessions" now says what was
  searched and the two fixes that work most often: `--days 0`, and `contextrot doctor`.
- **`--help` is ordered for a newcomer**, with a "Start here" line. Commands Claude Code
  runs on your behalf (`statusline`, `hook`, `mcp`) have their own panel, because nobody
  types them.
- **The short report ends with three next steps**, and the live one fits you: Claude Code
  users without the status line are pointed at it, users of other agents at `status`, and
  anyone already set up at `share`.
- `doctor` prints the version, Python and OS first — it's what the bug template asks for.
- "Knee" is gone from everything you read: the badge says `edge · from ~70% full`, and the
  prescriptions say "threshold".
- Model labels keep acronyms: `GPT 5.4`, not `Gpt 5.4`.
- README rewritten around the question rather than the assumption, at about a third of its
  length. Links are absolute, so it renders on PyPI as well as GitHub.
- The source distribution drops the showcase images and maintainer scripts:
  **7.1 MB → 228 KB**.

### Fixed

- **Showcase media could carry personal data.** Every image was a July screenshot of a UI
  that no longer exists, and the `doctor` example quoted the maintainer's real calibration.
  All twelve terminal screens are now generated from a synthetic corpus inside a sandboxed
  home directory — an early capture leaked a username and three real MCP server names
  through `fix`, which reads your home regardless of `--data-dir`. A test scans every
  committed image for home-directory paths. 3.2 MB of stale PNGs removed.
- The synthetic corpus produced 15–20% failure rates, because every read hit the same five
  files and counted as a re-read. It now runs at about 4% at a fresh context, as real work
  does.
- A wrapped prescription line in the short report fell back to the margin instead of
  staying under its title.

## [1.9.0] - 2026-10-03

Everything that draws a number now draws it arriving.

### Added

- **One animation engine, not fifteen animated renderers.** `contextrot.anim`
  gives every renderer a `Reveal`, and a `Reveal` at `t = 1.0` reproduces the
  finished frame exactly. Animating is calling the same function with `t`
  climbing from zero; disabling it is passing `STATIC`. That buys the property
  this whole release rests on: **with animation off, the output is byte-identical
  to 1.8.0, because it is literally the same code at the same value.** There is a
  test per command asserting it.

- **Progress while transcripts are parsed.** The one genuinely slow step in the
  tool — tens of thousands of steps across six adapters, about 1.6s on a real
  machine — used to be seconds of nothing. Discovery is now split out from
  parsing so the total is known before the first file is read, which is what
  makes it a bar rather than a spinner. It names the agent being read and counts
  sessions as they land, and vanishes when done.

- **Bars grow, rows arrive, curves draw.** The rot curve's buckets fill in fill
  order, so the curve builds along its own axis. The reversal table, the
  composition breakdown and the comparison tables cascade. The headline
  sparkline draws left to right. Every bar in the package now shares one
  implementation (`anim.bar`) with an eighth-block leading edge, so a 12-cell bar
  moves in 96 steps instead of 12.

- **`doctor` resolves its checks as they complete.** Unlike everything else here
  this is not an interpolation: probing six agents' data directories is six
  filesystem walks that genuinely take time, and it happened in silence before a
  finished table appeared.

- **A share bar on `waste` and `trends`.** Both commands existed to compare
  magnitudes and made you read five numbers to do it. `waste` is now ranked by
  cost with a bar; `trends` draws a bar per week, so direction is a shape rather
  than six percentages held in your head.

- **The HTML report animates properly.** Chart bars grow from their own baseline
  (horizontal bars grow sideways — a left-to-right bar that rises from the floor
  reads as the wrong quantity), cards arrive as you scroll to them, and the hero
  and tile figures count up. The count-up reads its target back out of the DOM
  rather than being passed it separately, so the animation and the report cannot
  disagree, and it leaves non-numeric verdicts ("none", "not enough data") alone.
  Still one self-contained local file with zero network calls.

- **`--animate/--no-animate`**, plus `CONTEXTROT_NO_ANIM=1`. Animation turns
  itself off with no TTY, in CI, in Jupyter, and under `--json` — anywhere the
  output is being read by a program rather than watched by a person. The HTML
  report additionally honours `prefers-reduced-motion`.

### Changed

- `waste` rows are ordered by cost rather than by signal name. The point of the
  table is which failure costs most.
- Motion in the HTML report is gated behind a class that only JavaScript adds, so
  a report opened with JavaScript off is a finished document rather than a blank
  page. There is a test that walks the stylesheet and fails if any rule hides
  content outside that gate.

### Fixed

- The animation driver slept a whole frame *after* rendering rather than the
  remainder of the frame's budget, so every animation overran its requested
  duration by the render cost — about 20% on a six-section report. A slow render
  now drops frames instead of stretching the clock.

### Notes

- **The verdict is never animated.** It prints immediately, every time. Making
  someone wait for the answer is the one thing an animation must not do.
- **Prose does not count up.** These are sentences with figures inside them, and
  a figure that changes width mid-count re-wraps the paragraph around it. Bars
  and standalone totals animate; paragraphs do not.
- **The SVG badge is deliberately not animated.** A badge is consumed as an
  `<img>` by services that may rasterise the first frame, and a badge that can
  render blank is a bad trade for a flourish. It would also be decoration rather
  than an interpolation of a value, which is the bar every effect here has to
  clear.

## [1.8.0] - 2026-10-02

### Added

- **`contextrot water` — how much water your agents drank, with an animation
  worth watching.** Inference runs in datacenters that evaporate water to stay
  cool, and the power stations feeding them consume more, so the token counts
  contextrot already parses convert into litres. The command fills a tank on
  screen while the number counts up, then shows where the water went, which
  agents and models drank it, and exactly how the figure was derived.

  The animation is not a progress bar wearing a costume. The surface is tracked
  in eighths of a row and drawn with vertical block characters, so it moves
  eight times per row instead of jumping whole cells. Its height per column is
  two sine waves at incommensurate frequencies travelling in opposite
  directions, so the crests never realign and the surface never visibly loops.
  Each landing droplet adds a decaying ripple — a travelling cosine with both a
  distance and a time envelope — which is what makes a splash read as a splash.
  Level and number share one ease-out curve, so they stay locked together and
  decelerate into the final value. The droplet rate tapers as the tank fills, so
  the scene settles rather than cutting out.

  Degrades on purpose: a terminal that cannot encode the block characters gets
  ASCII glyphs, and a pipe or a CI log gets one still frame. `--no-animate`
  skips straight to the numbers, `--seconds` sets the length, `--json` reports
  the whole breakdown including the cooling and generation halves.

- **`contextrot water --live` — the animation, actually animating.** A
  continuous droplet-and-pool view of the session you are in right now, for any
  agent, with its own clock at 20 fps. The pool fills toward the next round
  volume and splashes over it; the level eases toward real data rather than
  snapping, so a jump in the number still looks like water arriving. Ctrl-C to
  stop. Best in a split pane beside your agent.

  It exists because **a status line cannot animate.** Claude Code re-runs the
  status command when the conversation changes, not on a timer — in practice a
  couple of times a minute — so a frame-per-redraw loop takes minutes to
  complete a cycle. Smooth motion needs a process that owns its own clock. The
  command help and the README both say so rather than leaving it to be
  discovered.

- **A `water` statusline segment** — `water 681 ml ▁▂█▂▁`, this session's
  running total, with a droplet falling into a pool beside it. Eight hand-drawn
  frames (the drop descends through three heights, lands, throws a crown, and
  the ripples spread and settle) advancing one frame per redraw, driven by a
  render count rather than the clock: a wall-clock phase would jump an arbitrary
  distance between event-driven redraws and read as a flicker. Opt in with
  `--segments ctx,tokens,health,plan,water`.

  Cheap enough to run on every render: the bytes already counted are remembered
  in a cursor cache, so each render parses only the tail appended since the last
  one — about a millisecond once warm, against roughly 0.2s to count a 29 MB
  transcript from cold. The cache is keyed by a fingerprint of the energy
  constants, so changing a rate invalidates it rather than leaving totals that
  were computed half under the old constants and half under the new.

- **`contextrot install statusline --segments ...`** — which segments the
  installed line renders, without hand-editing `settings.json`. Unknown names
  are rejected here with an exit code, unlike at render time where they are
  dropped silently: a status line must never fail a session over a typo, but an
  install that quietly omits the segment you asked for is how people conclude a
  feature is broken.

- **`scripts/make_showcase_data.py` and `scripts/capture_showcase.py`** — the
  synthetic corpus SHOWCASE.md is captured from, and the capture itself. The
  showcase has always promised that every figure in it comes from synthetic data
  and that no real project name appears; until now that rested on a dataset
  nobody committed, so none of it could be reproduced or checked. Fixed seed,
  fixed timestamps, same numbers on any machine.

### Changed

- Water is the one number contextrot estimates rather than measures, and it is
  labelled that way everywhere it appears — never mixed into a report, never on
  by default in the status line, and always quoted with its derivation and an
  honest plus-or-minus-2x. The constants are documented in
  `docs/methodology.md`, including what biases the estimate **low**:
  long-context attention is not priced separately, so decode is charged at a
  context-independent rate. Correcting that needs a constant nobody publishes,
  so it is recorded as a known floor rather than guessed at.

### Fixed

- `install statusline` rebuilt the settings entry at write time instead of
  writing the one it had just previewed. The two were identical until the entry
  took arguments, at which point the preview and the file would have disagreed.

## [1.7.1] - 2026-09-11

### Fixed

- Headroom said `~1 turns left`. Now singular.
- `~1 turn left, ~0 heavy` dropped the trailing zero: next to a number that
  already means "nearly out", it added nothing. The heavy count now appears
  only when it is both smaller than the typical count and above zero.

## [1.7.0] - 2026-09-11

### Added

- **Headroom: what's left, in the unit you plan in.** The status line now says
  `~45 turns left` instead of `660k left`. Tokens remaining is precise and
  abstract; turns is the thing you actually decide with. It is measured from
  your own history — the median user turn adds a certain number of tokens, so
  what remains divides into roughly that many more turns.

  Under 12 turns it goes yellow and adds the heavy case (`~10 turns left,
  ~2 heavy`), because one wide grep or a big file read costs several times a
  typical turn and that gap is what catches people out. Under 4 it goes red,
  and at zero it says `no room for another turn` rather than `~0 turns left,
  ~0 heavy`, which said the same thing twice.

  Per-*step* growth was tried first and abandoned: the median step adds about a
  thousand tokens, mostly cache replay, so real headroom rendered as "686 steps
  left" — technically true and no help to anyone. Turn boundaries now come from
  the adapters, which already recognised user prompts.

  Falls back to `132k left` until enough turns have been measured to say
  anything honest.

- **`contextrot waste`** — the share of your token spend that produced nothing,
  broken down by what went wrong:

      3.4% of your token spend went to steps that slipped
      1,082 of 28,701 steps over the last 30 days

      What went wrong                              Steps     Cost
      Tool calls that errored                        581  $137.99
      Files re-read that were already in context     337   $71.74
      Same call repeated after an error              161   $36.04

  Usage trackers can tell you what you spent; none of them can tell you which
  part was wasted, because that needs the failure signals. One step can trip
  several signals, so the rows overlap and the output says so rather than
  apportioning a precision that isn't there. `--json` included.

### Changed

- **`--help` is grouped** into Understand / Act on it / Watch it live / Set up
  & troubleshoot, instead of one flat list of fifteen commands. **No command
  path changed** — nesting them under sub-commands would have made every
  command longer to type and required a parallel set of aliases to avoid
  breaking existing installs, for a benefit that is purely about reading
  `--help`.
- **One word for one idea.** The status line said "knee" where the report said
  "threshold" for the same thing. "Knee" is the correct term of art in curve
  analysis and opaque everywhere else, so rendered text now says `threshold
  ~70%`, `nearing threshold`, `▲ past threshold`. The identifier `knee_pct` and
  the methodology docs keep the technical term.
- Calibration schema 3: the snapshot carries the measured turn cost so a status
  bar can convert tokens into turns without re-reading transcripts. Older
  snapshots are treated as absent and rewritten by the next run, as before.

## [1.6.0] - 2026-09-11

### Changed

- **The default report is now short.** One command used to print a full
  analysis — a rot curve with confidence intervals, a snowball table, three
  comparison tables and a context breakdown — which is the right output when
  you are investigating and the wrong one when you just want to know whether
  you are fine. The answer was four panels down.

  `contextrot` now answers three questions and stops: am I degrading, what is
  it costing me, and what should I change. The editorial rule applied to every
  line is that if it would not change what you do next, it belongs in
  `--full`. Roughly 16 lines instead of 135.

  Nothing was removed: **`contextrot --full` prints exactly the previous
  report**, and `--json` is unchanged.

### Added

- **`--full`** on the default command.
- The short report quotes the share of token value spent on steps that
  slipped — retries, failed edits and re-reads that produced nothing. It is
  deliberately a percentage rather than a dollar figure: costs come from API
  list prices, so on a subscription the absolute number is "what this would
  have cost on the API" and reads as a bill you never got. The share means the
  same thing either way, and it is suppressed entirely when the verdict is
  "not enough data", because a cost share off a handful of steps is exactly
  the kind of confident noise this tool refuses elsewhere.

### Internal

- Verdict colours, icons and headline words moved to `report/_hero.py`, which
  already owned "how a verdict is presented", so the two terminal renderers
  cannot drift on what `edge` looks like.

## [1.5.0] - 2026-09-11

### Fixed

- **A degradation threshold measured on one agent was shown on another.**
  Calibration stored a single curve blended across every agent, model and
  project, and every live surface read that one number. If your OpenCode
  sessions degraded at 60% fill, Claude Code's statusline told you "knee ~60%"
  even when Claude Code's own curve had no knee at all. Model mixing was worse:
  a 200k-window model and a 1M-window model have different curves *and*
  different denominators, so averaging them described neither.

  The snapshot (schema 2) now stores a curve per agent, per model family and
  per agent+model pair alongside the global one, and the statusline, the
  warning hook and `contextrot status` each resolve the scope matching the
  session in front of them:

      agent+model  ->  model  ->  agent  ->  global

  Every rung must clear `MIN_CALIBRATED_STEPS` on its own, so a thin scope
  falls through to a broader one instead of quoting a threshold built from
  noise. A curve that blends over the other axis — one model across several
  agents, or one agent across several models — still gets quoted, but is
  labelled `(all agents)` / `(all models)` rather than passed off as yours.
  With a single-agent, single-model history nothing is labelled, because there
  the global curve simply *is* your curve.

  The old schema is treated as absent rather than upgraded; this is a cache,
  and the next `contextrot` run rewrites it.

- **Whole model families were being grouped as "unknown".** `model_family()`
  recognised only Opus, Sonnet and Haiku, so `claude-fable-5` — a first-class
  Anthropic model already priced with a 1M window in `pricing.py` — landed in
  an "unknown" bucket together with every GPT, Qwen and Nemotron step, and a
  single curve was fitted across all of them. Fable and Mythos now group as
  Anthropic families, other vendors get their own family key derived from the
  model id (`gpt-5.6-terra` and `gpt-5.6-sol` share `gpt-5.6`), and "unknown"
  is reserved for things that are genuinely not a model id, like Claude Code's
  `<synthetic>` placeholder.

### Added

- `contextrot doctor` lists every measured curve as a table — scope, steps,
  threshold, and how deep the data actually reaches — so it is visible at a
  glance which slice the statusline is quoting and which scopes blend.
- `contextrot status --format json` gained `scope`, `scope_label` and
  `scope_is_fallback`.

### Changed

- `load_calibration()` returns a `CalibrationSet`; callers pick a curve with
  `.resolve(agent=..., model=...)`. Live surfaces take a single `Calibration`,
  so they cannot render a number from the wrong scope by accident.
- `model_family()` / `model_label()` moved to a dependency-free
  `contextrot.modelkey`, still importable from `analysis.by_model`. The live
  surfaces need them on every render, and reaching them through the analysis
  package pulled in the adapters and the statistics layer — about 16 ms of
  import time on a path that runs every few seconds.

## [1.4.0] - 2026-08-17

Statusline release. The line now answers three questions it used to dodge:
how many tokens am I actually using, how much of my plan is left, and what
does "no knee" mean.

### Added

- **Absolute token accounting in the status line.** The `tokens` segment shows
  `68k/200k · 132k left` next to the percentage. Claude Code supplies these
  directly (`context_window.total_input_tokens`, `context_window_size`); for
  every other agent `contextrot status` now reads them off the transcript via
  the new `live.tail_usage()`, and `LiveSession` carries `prompt_tokens`,
  `window`, and `tokens_left`. They are also in `contextrot status --format
  json` as `prompt_tokens`, `context_window`, and `tokens_left`.
- **Subscription rate limits.** A `5h █▏░░░ 24% · wk ██░░░ 41%` pair of meters
  from Claude Code's `rate_limits`, with time-to-reset once a window passes 70%. This is
  the *real-time* quota, not an estimate. Claude Code only, Pro/Max only, and
  absent until the session's first API response — the segment disappears
  rather than guessing.
- **`--segments`** on both `statusline` and `status`: pick from `ctx`,
  `tokens`, `health`, `plan`, `cost`, or `all`. Unknown names fall back to the
  default instead of erroring, because a status bar is the wrong place to fail
  a session over a config typo. `cost` (session `$` from Claude Code) is
  opt-in.
- **`--legend`** on both commands, explaining every segment — in particular
  that `slip` is a historical base rate, not a forecast.
- `Calibration.deepest_reliable_fill()` — the top of the deepest bucket with
  enough steps to speak for itself.

### Changed

- **The line got quiet.** It was spending its widest segment restating that
  nothing was wrong. A calibrated, clean curve now renders no health text at
  all — the green bar is the message, and the slip rate no longer appears on
  its own (a base rate without a warning beside it is a number without a
  question). Words show up only when they'd change what you do: `nearing knee`,
  `▲ past knee`, `deep runs hotter`, `rot measured`, `need deeper sessions`, or
  the uncalibrated nudge. `contextrot doctor` gained the evidence that used to
  crowd the bar, including how deep the data actually reaches.
- **Bars are smooth.** Every meter fills in eighth-cells instead of whole ones,
  so a 10-cell bar has 80 steps of resolution and glides as the number climbs
  rather than sitting still for 10% and then lurching.
- **Rate limits are meters, not just numbers**: `5h █▏░░░ 24% · wk ██░░░ 41%`,
  each colored green through red, with the `plan` label dropped as redundant.
- **"no knee in your data" is gone.** It meant "measured, and no degradation
  threshold exists" — a *result*, and usually good news — but users reasonably
  took it for missing data or a broken tool. A clean curve now says nothing at
  all (see above), and `contextrot doctor` reports the full finding along with
  how deep the data actually reaches: on a 1M-token window most sessions never
  fill past 80%, so a flat curve there means "flat where you've been", not
  "flat everywhere".
- **A missing knee is no longer treated as one state.** A threshold is only
  declared when a bucket's confidence-interval floor clears the baseline, so a
  curve can be measurably worse at depth and still have no crossing point.
  Announcing that as an all-clear would have been wrong. The wording now
  follows the verdict: `clean` → silence, `edge` → "deep runs hotter",
  `rot` → "rot measured", otherwise → "need deeper sessions".
- **`fail here 4.7%` → `slip 4.7% (fresh 3.2%)`.** The old label read as a
  prediction about the next message. It is the share of past steps at this
  fill level that hit at least one failure signal, and the baseline is now
  shown beside it (or as `1.5× fresh` when the level is meaningfully worse).
- `past your knee (~70%)` → `past knee ~70%`, and a new `nearing knee ~70%`
  state for the ten points below it, which was previously only a bar color.
- A non-dict `context_window` no longer discards valid calibration: the line
  degrades to `ctx —` plus whatever else is real, instead of dropping
  everything.
- A rate-limit `resets_at` already in the past no longer renders as `<1m`. That
  timestamp is stale or bogus, and the old formatter clamped it to "under a
  minute" — inventing urgency out of bad data.

## [1.3.0] - 2026-08-14

### Fixed

- **Verdicts became permanently "insufficient" on large context windows.**
  Fixing the 1M-token window bug in 1.2.0 was correct but moved the goalposts:
  with the deep zone starting at 60% of 1M, reaching it needs 600k-token
  prompts that real sessions never produce, so both verdict zones could never
  fill at once and every report said "not enough data" — even with three
  months of history and `--days 0`. Zones are now **adaptive**: when the
  absolute 30%/60% split can't populate both sides, contextrot falls back to
  the 40th and 80th percentiles of the user's *own* fill distribution,
  provided the two zones stay at least 8 points apart and each still clears
  the minimum sample size. Reports label which mode produced the verdict, so
  an adaptive comparison is never passed off as an absolute one.
- `load_calibration()` silently returned `None` — permanently disabling the
  statusline and the warning hook — when a fill zone had no steps yet, because
  `float(None)` raised on the stored null.

## [1.2.0] - 2026-07-25

### Fixed

- **Context-fill percentages were wrong on every current frontier model.** The
  window table still assumed 200k tokens for models that now ship **1M-token
  context windows** (Claude Opus 5, Opus 4.8/4.7/4.6, Sonnet 5, Sonnet 4.6,
  Fable 5), and `claude-opus-5` matched no entry at all so it fell back to the
  200k default. Because the window is the denominator of every fill percentage,
  a 364k-token prompt was reported as "100% full" instead of ~36% — which
  inflated fill, misclassified deep-vs-fresh steps, and could invent a
  degradation threshold out of the clamping. Windows and prices are now correct
  (current Opus is $5/$25 per MTok, not $15/$75), matching is separator- and
  case-insensitive, and the per-session window considers **every** model a
  session used rather than only its first step's.
  **Your verdict may change** — the previous one was measured against a wrong
  window. If a verdict became "not enough data", `contextrot doctor` explains
  exactly what's missing.
- **Unknown models can no longer silently clamp at 100% fill.** A prompt cannot
  exceed its own context window, so an observed peak above the assumed window
  means the assumption is wrong (an agent's internal model codename, or a model
  newer than this table). contextrot now steps up to the smallest real window
  that fits the data instead of reporting everything as full.
- **A calibration with an empty zone no longer kills the live surfaces.** When a
  fill zone had no steps yet its rate is `null`, and loading that snapshot threw
  — leaving the statusline and hook permanently stuck on "run contextrot to
  calibrate".

### Added

- **`contextrot status` — live context health in any terminal, with any agent.**
  Claude Code is the only agent CLI that can *push* session data into a command,
  so contextrot now *pulls*: it finds whichever session is currently active
  across every supported agent and prints one line. `--format ansi|plain|tmux|json`
  (tmux status bars don't render ANSI, so `tmux` emits `#[fg=…]` tags; `json`
  suits Waybar/polybar), `--within` to stay silent when nothing is live, and
  `--setup tmux|starship|bash|zsh|fish` to print a copy-paste snippet (it only
  prints — it never edits your config).
- **`contextrot doctor` — why don't I have a verdict?** Lists every agent it
  looked for and the exact paths searched, how many transcripts and steps each
  contributed, how many fresh/deep steps a verdict still needs, the context
  window in use, and whether the live surfaces are installed. Paths and counts
  only — it never prints transcript contents.

## [1.1.0] - 2026-07-24

### Changed

- **The report now explains itself in plain English.** A first-time reader no
  longer needs to know what a "reversal," "fresh/deep context," or a "knee" is:
  - Every section leads with one plain sentence saying what it shows and why it
    matters, and the terminal report is broken into labelled stages with rules.
  - The opaque "Failure-signal rate by prior reversal count" table is now
    **"Do mistakes snowball?"** — it defines a reversal (the agent undoing or
    contradicting itself) and prints a data-driven takeaway ("Yes, mistakes
    snowball… a fresh session breaks the spiral" / "No snowball here").
  - The fill chart, comparison tables, and composition panel gained legends
    (green = healthy zone / red = past threshold; Fresh = near-empty, Deep =
    near-full, Ratio = Deep ÷ Fresh, Threshold = where slips climb) and friendly
    column names ("Slip rate", "steps", "give-or-take" for the 95% CI).
  - The HTML report carries the same plain-language glosses and a one-line
    glossary under the hero.
- Refreshed the showcase screenshots to the new look. No change to the analysis,
  the JSON schema, or any numbers — wording and layout only.

## [1.0.2] - 2026-07-24

### Changed

- **"Not enough data" now tells you what to do about it.** The most common
  false alarm is a short `--days` window hiding enough history for a verdict
  (e.g. a low-volume day-to-day user on the default 30-day window). When a run
  comes up short, the report now suggests widening the range
  (`contextrot --days 90`, or `--days 0` for all history) instead of only
  "keep using your agent." No behavior change to the analysis itself.

## [1.0.1] - 2026-07-24

### Fixed

- **OpenCode: daily users were being read as "not enough data."** Recent
  OpenCode versions store sessions as JSON files under
  `<data>/storage/{session,message,part,project}/…` rather than the single
  `opencode.db` the adapter expected — so an active OpenCode user's history
  was invisible and the run fell back to "insufficient." The adapter now reads
  the **file-based storage** (current) *and* keeps the **SQLite** path as a
  fallback for older installs, and probes the real per-OS data directories
  (Linux/macOS `~/.local/share/opencode`, Windows `%APPDATA%`/`%LOCALAPPDATA%`)
  plus `OPENCODE_DATA_DIR` / `XDG_DATA_HOME`, so no `--data-dir` is needed.
  Per-session `--days` filtering now works too (each session file carries its
  own mtime, where the single DB could not).

## [1.0.0] - 2026-07-12

The 1.0 milestone. Everything below is now considered stable surface:

- **Eight agents**: Claude Code, Codex CLI, Gemini CLI, Qwen Code, OpenCode,
  Cline, Roo Code, Kilo Code — one normalized analysis across all of them.
- **Four questions answered**: where do I degrade (report, curve, knee),
  what's causing it (five behavioral signals + reversal axis), what do I
  change (`fix`, prescriptions), and did it work (`trends`).
- **Three comparison axes**: by model, by project, by agent.
- **Live surfaces**: calibrated Claude Code statusline, knee-crossing warning
  hook, MCP server for any MCP-capable agent, local SVG verdict badge.
- **The contract**: zero network calls, statistics that can honestly say
  "you're fine" (Wilson CIs everywhere, thresholds only declared past
  noise), config writes that are dry-run by default, backed up, and
  reversible.

### Changed

- Development Status classifier: Beta → Production/Stable.
- CLI command surface and `--json` schema are now stable; additions stay
  additive within 1.x.

## [0.12.1] - 2026-07-12

### Fixed

- Type error in the MCP server's rate rounding (`round()` on a nullable
  rate) that failed CI's type check on all platforms. No behavior change
  for tool callers: rates were already correct when present; `null` now
  passes through explicitly when a curve half is empty.

## [0.12.0] - 2026-07-12

### Added

- **`contextrot badge`** — a shields-style SVG badge of your verdict
  (`context rot | clean ✓`, `edge · knee ~70%`, `rot ✗ 3.2×`), rendered
  entirely locally: embed your measured result in a README, blog post, or
  profile without any badge service seeing your data. Verdict colors match
  every other report surface.

### Fixed

- `contextrot trends` default window is 90 days (a 30-day trend has too few
  weeks to say anything).

## [0.11.0] - 2026-07-12

### Added

- **`contextrot trends`** — week-over-week failure rate (with Wilson CIs),
  average context fill, and session startup overhead, plus an
  improving/worsening/flat verdict that only fires when the pooled intervals
  of the earlier and later halves don't overlap. One good week proves
  nothing, and the trend says so.
- This closes the loop `contextrot fix` opened: change your setup, keep
  working, re-run `trends`, and see whether failure rate and startup
  overhead actually moved — the before/after measurement from the roadmap.
- Per-step timestamps are now threaded through signal extraction and appear
  in `--json` steps (additive `timestamp` field).

## [0.10.0] - 2026-07-12

### Added

- **MCP server** — `contextrot mcp` serves contextrot to *any* MCP-capable
  agent over stdio (`claude mcp add contextrot -- contextrot mcp`). Three
  tools: `rot_report` (verdict, knee, fresh/deep failure rates, cost of
  degraded steps, prescriptions), `agents_ranking` (which of the user's CLIs
  degrades first), and `prescriptions`. The agent itself can now ask "how
  rotted is my human's setup?" mid-session and act on the answer — compact,
  warn, or switch models.
- Zero new dependencies: the JSON-RPC 2.0 / MCP stdio transport
  (newline-delimited, spec 2025-06-18, with version negotiation, ping, and
  in-band tool errors) is implemented in the standard library. Still zero
  network calls — stdio is a pipe to the parent process, not a socket.

## [0.9.0] - 2026-07-12

### Added

- **Knee-crossing warning hook for Claude Code** — `contextrot install hook`
  registers a PostToolUse hook that watches the live session and warns **once**
  the moment context fill crosses your measured degradation threshold:
  *"contextrot: context 75% — past your measured degradation threshold (~70%).
  Your failure rate here is 2.0× fresh-context. Consider /compact or a fresh
  session."* The fill comes from a tail read of the live transcript (cheap even
  on multi-megabyte sessions); the threshold and rates come from your
  calibration cache. A marker keeps it from nagging on every tool call, and it
  re-arms after fill drops back below the knee (e.g. post-/compact).
- Honest by design: with no calibration, too little data, or no knee in your
  curve, the hook says nothing — no generic scare thresholds.
- Installer safety as always: dry-run by default, `--apply` + confirm,
  `.contextrot.bak` backup. The hook entry is appended without touching your
  existing hooks, and `contextrot uninstall hook` removes only contextrot's
  entry.

## [0.8.0] - 2026-07-12

### Added

- **Live statusline for Claude Code** — the report's knowledge, in the session
  where it matters. `contextrot statusline` renders a context-health segment
  from the JSON Claude Code pipes to statusline commands: current fill with a
  bar, colored against **your measured degradation curve** (green below your
  knee, yellow approaching it, red past it) instead of a generic hardcoded
  threshold, plus your historical failure rate at the current fill
  ("fail here 4.8% (1.5× fresh)"). Uncalibrated setups fall back to generic
  70/90 thresholds and say so.
- `contextrot install statusline` / `contextrot uninstall statusline` — wires
  the statusline into `~/.claude/settings.json` with the same safety contract
  as `contextrot fix`: **dry-run by default**, `--apply` + confirmation to
  write, a `.contextrot.bak` backup beside the file, and an existing
  non-contextrot statusLine is never replaced without `--force`.
- **Calibration cache** (`~/.contextrot/calibration.json`) — every full report
  run over your real data dirs snapshots your curve (knee, verdict, per-bucket
  rates) so live surfaces can compare in milliseconds. It's a cache, not
  state: delete it freely, the next report rewrites it. Runs with `--data-dir`
  never write it, so fixtures can't poison your calibration.

## [0.7.0] - 2026-07-10

### Added

- **Per-agent comparison** — the capstone of the 0.6.x adapter wave. With
  eight agents supported (Claude Code, Codex CLI, Gemini CLI, Qwen Code,
  OpenCode, Cline, Roo Code, Kilo Code), contextrot now builds an independent
  rot curve + verdict *per coding agent* on a shared scale: which CLI
  degrades first, measured on your workload rather than a benchmark's. New
  `contextrot agents` subcommand prints the ranked breakdown; the same table
  and small-multiple charts appear in the default terminal report and the
  HTML report when at least two agents clear the 150-step floor (smaller
  agents fold into "Other").
- Additive `agents` key in `--json` (mirrors `models`/`projects`) and a
  per-step `source` field.
- `contextrot sessions` shows an Agent column when sessions span more than
  one agent.

### Changed

- The no-sessions message and `--data-dir` help now describe the full set of
  supported agents instead of Claude Code only.

## [0.6.3] - 2026-07-10

### Added

- **Cline, Roo Code, and Kilo Code adapter** — one adapter for the Cline
  family of VS Code extensions. Task directories are discovered in the
  global storage of every common host editor (VS Code, VS Code Insiders,
  VSCodium, Cursor, Windsurf); sessions are labeled `cline`, `roo-code`, or
  `kilo-code` by publisher. Token accounting comes from each task's
  `api_req_started` UI entries (Anthropic-style `tokensIn`/`tokensOut`/
  `cacheWrites`/`cacheReads`, mapped straight through); tool calls are
  parsed from the XML-style tags these extensions embed in assistant text,
  with outcomes judged from the `[tool ...] Result:` blocks in the following
  user message (documented as heuristic — the format records no status
  flag). Project identity comes from the announced workspace directory,
  falling back to Roo's `history_item.json`.

### Changed

- Edit/read tool-name coverage in signal extraction now includes every
  supported agent's native names (`replace`, `write_file`, `write_to_file`,
  `replace_in_file`, `apply_diff`, `insert_content`, `search_and_replace`,
  `edit_file`, `read_file`, `read_many_files`) — Gemini CLI and Cline-family
  edit failures now register as edit failures, not just generic tool errors.

## [0.6.2] - 2026-07-10

### Added

- **Gemini CLI adapter** (closes
  [#4](https://github.com/Priyanshu-byte-coder/contextrot/issues/4)) — reads
  session recordings under `~/.gemini/tmp/<project-hash>/chats/`, supporting
  both the current JSONL stream (including `$set` metadata patches and
  `$rewindTo` rollbacks) and the legacy single-JSON `ConversationRecord`.
  Per-call token accounting comes from each gemini message's `tokens` summary
  (cached prefix split out of `input` so context fill is never double
  counted; `thoughts` tokens counted as output), tool calls from `toolCalls`
  records with `status: "error"` detection, and the project from the
  session's recorded `directories`. Sub-agent recordings (`kind: "subagent"`)
  are excluded, mirroring sidechain handling elsewhere.
- **Qwen Code support** — Qwen Code is a Gemini CLI fork with the same
  recording format; `~/.qwen/tmp/` is scanned automatically and its sessions
  are labeled `qwen-code` so the two CLIs stay distinguishable.

## [0.6.1] - 2026-07-10

### Added

- **Codex CLI adapter** (closes
  [#3](https://github.com/Priyanshu-byte-coder/contextrot/issues/3)) — reads
  Codex's per-session rollout files
  (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`) with real per-call token
  accounting from `token_count` events, `function_call`/`custom_tool_call`
  tool calls (including `apply_patch`, whose first touched file becomes the
  retry/re-read target), and error detection from `Exit code:` prefixes and
  embedded `metadata.exit_code`. Cached input tokens are split out so context
  fill is never double counted.
- Transcripts that state their own context window (Codex's
  `model_context_window`) now feed it to the analysis as a per-session hint —
  more accurate fill % than the model-name lookup, still overridable with
  `--window`.
- Context-window and list-price entries for GPT-5/GPT-4, Gemini, and Qwen
  model families (flagged as estimated), so mixed-agent reports price and
  bucket sensibly.

## [0.6.0] - 2026-07-09

### Added

- **`contextrot fix`** — turns the report's prescriptions into concrete,
  checkable actions. **Dry run by default**: it lists your prescriptions, the
  size of the global CLAUDE.md loaded before your first word, and any MCP
  servers configured but never actually called in the analyzed window (their
  tool schemas sit in every session's startup overhead for nothing) — and
  writes nothing.
- **`contextrot fix --apply`** disables *unused global* MCP servers, with a
  y/N prompt per server. It writes a full `.contextrot.bak` backup first, then
  moves each server from `mcpServers` into a reversible
  `contextrotDisabledMcpServers` stash — nothing is deleted and the rest of the
  config (per-project tree, all other keys) is left byte-untouched. Undo by
  restoring the backup or moving the entries back.
- Unused **project-scoped** MCP servers and CLAUDE.md are **reported only**,
  never auto-edited — the former with the exact `claude mcp remove` command to
  run yourself, the latter because contextrot never rewrites your prose.
- Detection is derived entirely from local data: used servers come from
  `mcp__<server>__` tool-call prefixes in your transcripts, configured servers
  from `~/.claude.json`. A server is judged unused only if *no* analyzed session
  used it, so a server you rely on anywhere is never flagged.

## [0.5.0] - 2026-07-09

### Added

- **Per-project comparison** — a new grouping axis alongside the per-model one.
  contextrot now builds an independent rot curve + verdict for each project
  (working directory) it finds, so you can see *which repo degrades first*
  instead of only an all-projects average. New `contextrot projects` subcommand
  prints the ranked breakdown (Project · Steps · Fresh · Deep · Ratio ·
  Threshold · Verdict); the same table and small-multiple charts appear in the
  default terminal report and the HTML report when at least two projects clear
  the 150-step floor. Projects under that floor fold into a single "Other" row.
- Additive `projects` key in `--json` (mirrors `models`) and a per-step
  `project` field. Projects are grouped by full working-directory path, so two
  different directories that share a leaf name stay separate; the display label
  is the basename.

## [0.4.0] - 2026-07-07

### Added

- **Reversal-count axis** — community contribution by
  [@Muhtasim-Munif-Fahim](https://github.com/Muhtasim-Munif-Fahim)
  ([#7](https://github.com/Priyanshu-byte-coder/contextrot/pull/7), closes
  [#5](https://github.com/Priyanshu-byte-coder/contextrot/issues/5)).
  Failure rate is now also correlated against how many session-local
  reversals (self-corrections, retries, repeated edit failures on an
  already-edited file) happened *before* each step — the "rot is what's in
  the context, not how full it is" hypothesis, measurable on your own data.
  New table in terminal and HTML reports, additive `reversal_curve` key in
  `--json`, and per-step `reversals_so_far`/`reversal` fields. Buckets use
  prior-step counts only, so a failure never explains itself.
- Methodology notes for the reversal axis, including its confounders
  (reversal bursts autocorrelate; the 5+ bucket skews toward long sessions)

## [0.3.0] - 2026-07-06

### Added

- **OpenCode adapter** — the first community-contributed adapter, by
  [@BYK](https://github.com/BYK) ([#2](https://github.com/Priyanshu-byte-coder/contextrot/pull/2)).
  Reads OpenCode's single SQLite database (`opencode.db`) with real per-step
  token accounting, embedded tool outcomes, and sub-agent sessions surfaced as
  sidechain steps. `contextrot` now analyzes Claude Code and OpenCode sessions
  side by side.

### Fixed

- Tool-name matching in signal extraction is now case-insensitive — OpenCode's
  lowercase tool names (`edit`, `read`) previously never registered as edit
  failures or re-reads (part of #2)
- `--days` now also filters by the parsed session's own timestamps, not just
  file mtime — with single-database adapters the file is always fresh, so old
  sessions were never excluded
  ([#6](https://github.com/Priyanshu-byte-coder/contextrot/issues/6))

## [0.2.0] - 2026-07-04

### Added

- Hero verdict banner leading both reports: verdict word + one big memorable
  number (ratio / threshold / steps), color-blocked in HTML, color-boxed with a
  unicode sparkline of the rot curve in the terminal
- **Share card**: 1200×630 social-ready card in the HTML report with
  Save-as-PNG and Download-SVG buttons — pure inline SVG, still zero network
- **Per-model comparison**: independent rot curve + verdict per model family
  (Opus vs Sonnet vs …), comparison table in both reports, small-multiple
  charts on a shared scale in HTML, additive `models` key in `--json`;
  models under 150 steps fold into "Other"

### Fixed

- HTML chart y-axis was squashed when a tiny bucket's wide confidence interval
  set the scale (seen in real user reports) — low-confidence buckets no longer
  drive the axis, in HTML or terminal
- "CIs overlap" jargon in the HTML tile now reads "within statistical noise",
  matching the terminal

## [0.1.7] - 2026-07-04

### Added

- `python -m contextrot` entry point — runs the tool without needing the pip
  scripts directory on `PATH` (common friction with the stock macOS `python3`
  and `pip install --user`). README documents it as the fallback.

## [0.1.6] - 2026-07-03

### Fixed

- `--html <directory>` crashed with `PermissionError`/`IsADirectoryError` on
  Windows/POSIX because it tried to open the directory itself as a file.
  Now writes `contextrot-report.html` inside the given directory.
- HTML-write failures now print a plain error and exit(1) instead of a raw
  traceback.

## [0.1.5] - 2026-07-03

### Fixed

- `--version` reported a stale hardcoded number; `__version__` now reads the
  installed package metadata (single source of truth: pyproject.toml)

## [0.1.4] - 2026-07-03

### Fixed

- Python 3.9 and 3.10 compatibility: `pip3 install contextrot` now works on the
  stock macOS python3 (3.9.6) — runtime pipe-unions in the CLI replaced with
  `Optional[...]`, `datetime.UTC` replaced with `timezone.utc`
- CI now tests 3.9–3.13 across Linux/macOS/Windows

### Changed

- Downloads badge switched to pepy.tech total-downloads badge
- README: pip install path documented alongside `uvx`

## [0.1.3] - 2026-07-03

### Changed

- Downloads badge in README (stats providers now index the package)
- Republished so PyPI renders the rebuilt README from 0.1.2

## [0.1.2] - 2026-07-03

### Changed

- Cost figures relabeled as "token value at API list rates" with an inline explainer — an efficiency yardstick, not a bill (clears up confusion for subscription users); `--json` now carries `pricing_basis`
- README rebuilt: logo, verdict table, signal table, comparison table, FAQ (including the subscription-cost question)

### Added

- Project logo (light/dark variants)

## [0.1.1] - 2026-07-03

### Added

- Plain-language verdict line ("rot detected" / "no measurable rot" / "not enough data") leading every report — terminal, HTML, and JSON
- Explicit "degradation threshold: none found" reporting for flat curves

### Fixed

- `sessions` table now shows the project basename on Linux/macOS for transcripts recorded on Windows
- Statistical wording made readable ("within statistical noise" instead of "CIs overlap")

## [0.1.0] - 2026-07-02

### Added

- Claude Code transcript adapter (`~/.claude/projects/**/*.jsonl`), tolerant parsing, sidechain exclusion
- Outcome-signal extraction: tool errors, edit failures, retry loops, file re-reads, self-corrections
- Rot curve: failure-signal rate by context-fill bucket with Wilson 95% confidence intervals
- Degradation threshold (knee) detection and fresh-vs-deep context ratio with significance check
- Context composition estimate (startup overhead, tool outputs, conversation)
- Cost accounting per step with per-model pricing; cost-of-degraded-steps estimate
- Quantified prescriptions engine
- Terminal report (Rich), self-contained HTML report (inline SVG, dark mode, tooltips, data table), `--json` output
- `contextrot sessions` listing command
