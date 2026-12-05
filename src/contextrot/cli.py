"""contextrot command-line interface.

No `from __future__ import annotations` here: on Python 3.9 typer cannot
evaluate string annotations, which silently strips every typer.Option's
metadata. All annotations in this module must be valid at runtime.
"""

import contextlib
import json
import sys
from pathlib import Path
from typing import Annotated, NoReturn, Optional

import typer
from rich.console import Console, Group
from rich.table import Table
from rich.text import Text

from contextrot import __version__, anim
from contextrot.analysis import analyze, load_sessions
from contextrot.analysis.by_project import build_project_comparison, project_label
from contextrot.analysis.by_source import build_agent_comparison
from contextrot.analysis.factors import factor_dict
from contextrot.analysis.fixes import (
    claude_md_report,
    disable_global_servers,
    unused_mcp_servers,
)

# Windows consoles often default to a legacy codepage that can't encode the
# box-drawing characters Rich uses; force UTF-8 where the stream supports it.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        with contextlib.suppress(ValueError, OSError):
            _stream.reconfigure(encoding="utf-8", errors="replace")

# The order commands appear in --help, which also decides the order of the
# panels (each panel appears where its first command does). Registration order
# is file order, which is an accident of history; this is the order a newcomer
# should meet them in. Commands Claude Code invokes on your behalf come last,
# in their own panel, because nobody types them.
_HELP_ORDER = (
    # Understand
    "factors", "waste", "agents", "projects", "trends", "sessions", "water",
    # Watch it live
    "status",
    # Share
    "share", "badge",
    # Act on it
    "fix",
    # Set up & troubleshoot
    "install", "uninstall", "doctor",
    # Run by your agent, not by you
    "statusline", "hook", "mcp",
)


class _OrderedGroup(typer.core.TyperGroup):
    def list_commands(self, ctx):  # type: ignore[no-untyped-def]
        rank = {name: i for i, name in enumerate(_HELP_ORDER)}
        return sorted(super().list_commands(ctx), key=lambda n: rank.get(n, len(rank)))


app = typer.Typer(
    name="contextrot",
    cls=_OrderedGroup,
    help=(
        "Does your coding agent get worse as its context fills? Find out on the "
        "sessions already on your disk — and what actually moves its failure rate. "
        "Nothing is uploaded."
    ),
    epilog=(
        "Start here:  [cyan]contextrot[/cyan]  →  [cyan]contextrot factors[/cyan]  →  "
        "[cyan]contextrot install statusline --apply[/cyan]"
    ),
    rich_markup_mode="rich",
    no_args_is_help=False,
    add_completion=False,
)
console = Console()

# Set once by the top-level callback, read by every command. A module global
# rather than a parameter on fifteen commands: typer runs the callback before any
# subcommand, so this is the one place the choice can be made once. Animation is
# cosmetic, so nothing in the package may behave differently because of it — see
# contextrot.anim, where a disabled animation is literally the same render call.
_ANIMATE = True


def _animate() -> bool:
    return _ANIMATE


_AGENTS_READ = (
    "Claude Code, Codex CLI, Gemini CLI, Qwen Code, OpenCode, Goose and Cline/Roo/Kilo Code"
)


def _no_sessions(days: Optional[int] = None) -> NoReturn:
    """The one empty-state message, so every command fails the same helpful way.

    There used to be ten variants of "No sessions found." with different hints or
    none. The useful version says what was searched, and the two things that fix it
    most often: a wider --days window, and `doctor` to see where it looked.
    """
    from rich.padding import Padding

    window = f" in the last {days} days" if days else ""
    console.print(f"[yellow]No sessions found{window}.[/yellow]")
    tips = []
    if days:
        tips.append("[cyan]--days 0[/cyan] to include all history")
    tips.append("[cyan]contextrot doctor[/cyan] to see where it looked")
    # Padding rather than leading spaces, so the lines indent when they wrap too.
    console.print(
        Padding(
            Text.from_markup(
                f"[dim]contextrot reads {_AGENTS_READ} transcripts.[/dim]\n"
                "Try " + ", or ".join(tips) + "."
            ),
            (0, 0, 0, 2),
        )
    )
    raise typer.Exit(code=1)


def _analyze(
    data_dir: Optional[Path],
    project: Optional[str],
    days: Optional[int],
    window: Optional[int] = None,
    *,
    quiet: bool = False,
):
    """``analyze`` with a progress bar, for every command that parses transcripts.

    Parsing is the one slow step in the tool. 1.9 gave the main report a progress
    bar and left six other commands parsing the same files in silence; this is
    the one place it happens now. ``quiet`` is for --json, whose output is for a
    program and must stay clean.
    """
    from contextrot.anim import Parsing

    with Parsing(console, animate=_animate() and not quiet) as progress:
        return analyze(
            data_dir=data_dir,
            project_filter=project,
            days=days,
            window_override=window,
            progress=progress,
        )


def _load(
    data_dir: Optional[Path],
    project: Optional[str],
    days: Optional[int],
    *,
    quiet: bool = False,
):
    """``load_sessions`` with the same progress bar, for commands that skip analysis."""
    from contextrot.anim import Parsing

    with Parsing(console, animate=_animate() and not quiet) as progress:
        return load_sessions(data_dir, project, days, progress=progress)

# Optional[...] rather than `X | None`: these are evaluated at runtime (module
# level and again by typer's introspection), and pipe unions need Python 3.10.
DataDir = Annotated[
    Optional[Path],
    typer.Option(
        "--data-dir",
        help="Transcript directory override (default: every supported agent's own data dir).",
    ),
]
ProjectF = Annotated[
    Optional[str], typer.Option("--project", "-p", help="Only sessions whose project matches.")
]
Days = Annotated[int, typer.Option("--days", "-d", help="Only sessions from the last N days.")]
Window = Annotated[
    Optional[int], typer.Option("--window", help="Override the context-window size in tokens.")
]


def _project_basename(project: str) -> str:
    """Last path component of a project working directory.

    Single implementation lives in ``analysis.by_project.project_label`` so the
    ``sessions`` table and the per-project comparison agree on labels.
    """
    return project_label(project)


def _finite_or_none(value: Optional[float]) -> Optional[float]:
    if value is None or value == float("inf"):
        return None
    return round(value, 3)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"contextrot {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
    window: Window = None,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help="The complete analysis: rot curve, snowball table, comparisons, "
            "context composition. Default is a short summary.",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
    html: Annotated[
        Optional[Path], typer.Option("--html", help="Also write a shareable HTML report.")
    ] = None,
    animate: Annotated[
        bool,
        typer.Option(
            "--animate/--no-animate",
            help="Grow bars and reveal rows as they are drawn. On in a terminal, "
            "off when piped. Also respects CONTEXTROT_NO_ANIM and CI.",
        ),
    ] = True,
    version: Annotated[
        Optional[bool],
        typer.Option("--version", callback=_version_callback, is_eager=True),
    ] = None,
) -> None:
    """Analyze your sessions and print the rot report."""
    global _ANIMATE
    _ANIMATE = animate
    if ctx.invoked_subcommand is not None:
        return

    # Parsing is the only slow step in the tool — tens of thousands of steps across
    # six adapters — and it used to be seconds of nothing. --json stays silent: its
    # output is for a program, and a progress bar on stderr-less stdout is noise.
    result = _analyze(data_dir, project, days, window, quiet=as_json)

    if not result.sessions:
        _no_sessions(days)

    # Refresh the calibration cache for live surfaces (statusline, hooks) —
    # only from a real run over the default data dirs, so pointing --data-dir
    # at a fixture or another machine's export can't poison your calibration.
    if data_dir is None:
        from contextrot.calibration import save_calibration

        save_calibration(result)

    if as_json:
        payload = {
            "version": __version__,
            "verdict": {"kind": result.verdict_kind, "text": result.verdict_text},
            "sessions": len(result.sessions),
            "steps": [s.as_dict() for s in result.steps],
            "curve": {
                "buckets": [
                    {
                        "range": [b.lo, b.hi],
                        "n": b.n,
                        "degraded": b.degraded,
                        "rate": round(b.rate, 4),
                        "ci": [round(x, 4) for x in b.ci],
                        "by_signal": b.by_signal,
                    }
                    for b in result.curve.buckets
                    if b.n
                ],
                "low_fill_rate": result.curve.low_fill_rate,
                "high_fill_rate": result.curve.high_fill_rate,
                "degradation_ratio": _finite_or_none(result.curve.degradation_ratio),
                "ratio_significant": result.curve.ratio_significant,
                "knee_pct": result.curve.knee_pct,
            },
            "reversal_curve": {
                "buckets": [
                    {
                        "range": [b.lo, b.hi],
                        "label": b.label,
                        "n": b.n,
                        "degraded": b.degraded,
                        "rate": round(b.rate, 4),
                        "ci": [round(x, 4) for x in b.ci],
                    }
                    for b in result.reversal_curve.buckets
                    if b.n
                ],
                "total_reversal_events": result.reversal_curve.total_reversal_events,
            },
            "models": [
                {
                    "family": m.family,
                    "label": m.label,
                    "steps": m.steps,
                    "fresh_rate": m.curve.low_fill_rate,
                    "deep_rate": m.curve.high_fill_rate,
                    "ratio": _finite_or_none(m.curve.degradation_ratio),
                    "ratio_significant": m.curve.ratio_significant,
                    "knee_pct": m.curve.knee_pct,
                    "verdict": m.verdict_kind,
                    "other": m.is_other,
                }
                for m in result.models
            ],
            "projects": [
                {
                    "key": p.key,
                    "label": p.label,
                    "steps": p.steps,
                    "fresh_rate": p.curve.low_fill_rate,
                    "deep_rate": p.curve.high_fill_rate,
                    "ratio": _finite_or_none(p.curve.degradation_ratio),
                    "ratio_significant": p.curve.ratio_significant,
                    "knee_pct": p.curve.knee_pct,
                    "verdict": p.verdict_kind,
                    "other": p.is_other,
                }
                for p in result.projects
            ],
            "agents": [
                {
                    "key": a.key,
                    "label": a.label,
                    "steps": a.steps,
                    "fresh_rate": a.curve.low_fill_rate,
                    "deep_rate": a.curve.high_fill_rate,
                    "ratio": _finite_or_none(a.curve.degradation_ratio),
                    "ratio_significant": a.curve.ratio_significant,
                    "knee_pct": a.curve.knee_pct,
                    "verdict": a.verdict_kind,
                    "other": a.is_other,
                }
                for a in result.agents
            ],
            "composition": vars(result.composition),
            "cost": {
                "total_usd": round(result.total_cost_usd, 2),
                "rework_usd": round(result.rework_cost_usd, 2),
                "pricing_basis": "api_list_prices",
            },
            "prescriptions": [vars(p) for p in result.prescriptions],
            "factors": [factor_dict(f) for f in result.factors],
        }
        print(json.dumps(payload, indent=2))
    else:
        from contextrot.report import render, render_brief

        # Short by default. The full analysis is the right output when you are
        # investigating, and the wrong one when you just want to know whether
        # you're fine — the answer used to be four panels down.
        (render if full else render_brief)(result, console, animate=animate)

        # The most common false alarm: a short --days window hides enough
        # history for a verdict. If we came up short but there's likely more
        # on disk, point the way instead of just saying "keep using your agent".
        if result.verdict_kind == "insufficient" and days != 0:
            wider = "--days 90" if days < 90 else "--days 0"
            console.print(
                f"[dim]Tip: only the last {days} days were analyzed. "
                f"Try [/dim][cyan]contextrot {wider}[/cyan][dim] "
                "(0 = all history) to include more sessions.[/dim]"
            )

    if html is not None:
        from contextrot.report import render_html

        try:
            out = render_html(result, html)
        except OSError as e:
            console.print(f"[red]Couldn't write HTML report to {html}:[/red] {e}")
            raise typer.Exit(code=1) from e
        console.print(f"[green]HTML report written:[/green] {out}")


@app.command(rich_help_panel="Understand")
def sessions(
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
) -> None:
    """List parsed sessions with their peak context fill."""
    found, skipped = _load(data_dir, project, days)
    if not found:
        _no_sessions(days)

    # Only spend a column on the agent when sessions actually span several.
    multi_agent = len({s.source for s in found}) > 1

    def _table(visible):
        table = Table(title=f"{len(found)} sessions ({skipped} skipped)")
        table.add_column("Started", style="dim")
        table.add_column("Project")
        if multi_agent:
            table.add_column("Agent", style="dim")
        table.add_column("Steps", justify="right")
        table.add_column("Peak prompt", justify="right")
        table.add_column("Model", style="dim")

        for s in visible:
            started = s.started_at.strftime("%Y-%m-%d %H:%M") if s.started_at else "?"
            model = s.steps[0].model if s.steps else "?"
            project_name = _project_basename(s.project) if s.project else "?"
            cells = [started, project_name]
            if multi_agent:
                cells.append(s.source)
            cells += [str(len(s.steps)), f"{s.peak_prompt_tokens:,}", model]
            table.add_row(*cells)
        return table

    anim.rows(console, _table, found, animate=_animate())


@app.command(rich_help_panel="Understand")
def projects(
    data_dir: DataDir = None,
    days: Days = 30,
    window: Window = None,
) -> None:
    """Compare context rot across your projects — which repo degrades first."""
    result = _analyze(data_dir, None, days, window)
    if not result.sessions:
        _no_sessions(days)

    # require_two=False so a single-project user still sees that project's curve.
    stats = build_project_comparison(result.steps, require_two=False)
    if not stats:
        console.print(
            "[yellow]Not enough steps in any project yet[/yellow] "
            "(need ~150 steps per project). Keep using your agent and re-run."
        )
        raise typer.Exit(code=1)

    _icon = {"rot": "✗", "edge": "!", "clean": "✓", "insufficient": "?"}
    _style = {"rot": "red", "edge": "yellow", "clean": "green", "insufficient": "yellow"}

    def _table(visible):
        table = Table(title="Context rot by project")
        table.add_column("Project", style="cyan")
        table.add_column("Steps", justify="right", style="dim")
        table.add_column("Fresh", justify="right")
        table.add_column("Deep", justify="right")
        table.add_column("Ratio", justify="right")
        table.add_column("Threshold", justify="right")
        table.add_column("Verdict")

        for p in visible:
            c = p.curve
            fresh = f"{c.low_fill_rate:.1%}" if c.low_fill_rate is not None else "n/a"
            deep = f"{c.high_fill_rate:.1%}" if c.high_fill_rate is not None else "n/a"
            ratio = c.degradation_ratio
            if ratio is None:
                ratio_s = "n/a"
            elif ratio == float("inf"):
                ratio_s = "∞"
            else:
                ratio_s = f"{ratio:.1f}×"
            knee_s = f"~{c.knee_pct}%" if c.knee_pct is not None else "none"
            if p.is_other:
                verdict_cell = "[dim]—[/dim]"
            else:
                verdict_cell = (
                    f"[{_style[p.verdict_kind]}]{_icon[p.verdict_kind]} {p.verdict_kind}[/]"
                )
            table.add_row(p.label, str(p.steps), fresh, deep, ratio_s, knee_s, verdict_cell)
        return table

    anim.rows(console, _table, stats, animate=_animate())


@app.command(rich_help_panel="Understand")
def agents(
    data_dir: DataDir = None,
    days: Days = 30,
    window: Window = None,
) -> None:
    """Compare context rot across your coding agents — which CLI degrades first."""
    result = _analyze(data_dir, None, days, window)
    if not result.sessions:
        _no_sessions(days)

    # require_two=False so a single-agent user still sees that agent's curve.
    stats = build_agent_comparison(result.steps, require_two=False)
    if not stats:
        console.print(
            "[yellow]Not enough steps from any agent yet[/yellow] "
            "(need ~150 steps per agent). Keep using your agent and re-run."
        )
        raise typer.Exit(code=1)

    _icon = {"rot": "✗", "edge": "!", "clean": "✓", "insufficient": "?"}
    _style = {"rot": "red", "edge": "yellow", "clean": "green", "insufficient": "yellow"}

    def _table(visible):
        table = Table(title="Context rot by agent")
        table.add_column("Agent", style="cyan")
        table.add_column("Steps", justify="right", style="dim")
        table.add_column("Fresh", justify="right")
        table.add_column("Deep", justify="right")
        table.add_column("Ratio", justify="right")
        table.add_column("Threshold", justify="right")
        table.add_column("Verdict")

        for a in visible:
            c = a.curve
            fresh = f"{c.low_fill_rate:.1%}" if c.low_fill_rate is not None else "n/a"
            deep = f"{c.high_fill_rate:.1%}" if c.high_fill_rate is not None else "n/a"
            ratio = c.degradation_ratio
            if ratio is None:
                ratio_s = "n/a"
            elif ratio == float("inf"):
                ratio_s = "∞"
            else:
                ratio_s = f"{ratio:.1f}×"
            knee_s = f"~{c.knee_pct}%" if c.knee_pct is not None else "none"
            if a.is_other:
                verdict_cell = "[dim]—[/dim]"
            else:
                verdict_cell = (
                    f"[{_style[a.verdict_kind]}]{_icon[a.verdict_kind]} {a.verdict_kind}[/]"
                )
            table.add_row(a.label, str(a.steps), fresh, deep, ratio_s, knee_s, verdict_cell)
        return table

    anim.rows(console, _table, stats, animate=_animate())


@app.command(rich_help_panel="Share")
def share(
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
    window: Window = None,
    copy: Annotated[
        bool, typer.Option("--copy", help="Also copy the block to your clipboard.")
    ] = False,
) -> None:
    """Your curve, anonymized, to add to the community dataset. Sends nothing.

    Every claim about context rot today comes from lab benchmarks. Nobody knows
    what it looks like on real coding work across many people — this is how we
    find out. It prints a JSON block of aggregate numbers (verdict, rates and
    step counts per fill bucket, factor comparisons, per-agent and per-model
    summaries) and stops. No project names, paths, prompts, code, timestamps or
    dollar figures. You read it, then paste it into a GitHub issue yourself.

    The JSON goes to stdout and the instructions to stderr, so
    `contextrot share > my-curve.json` saves just the data.
    """
    from contextrot.share import SUBMIT_URL, build_share, copy_to_clipboard, to_json

    result = _analyze(data_dir, project, days, window)
    if not result.steps:
        _no_sessions(days)

    block = to_json(build_share(result, version=__version__))
    print(block)

    # Guidance on stderr: it's for the person, and must not end up in a file
    # someone redirected the curve into.
    err = Console(stderr=True)
    err.print()
    err.print(
        "[dim]That's everything in it — aggregate rates and counts only. No project "
        "names, paths, prompts, code, timestamps or costs.[/dim]"
    )
    if result.verdict_kind == "insufficient":
        err.print(
            "[dim]Your verdict is 'not enough data' yet. That still helps; a curve "
            "from more sessions helps more ([cyan]--days 0[/cyan] for all history).[/dim]"
        )
    if copy:
        if copy_to_clipboard(block):
            err.print("[green]Copied to your clipboard.[/green]")
        else:
            err.print("[yellow]Couldn't reach a clipboard tool[/yellow] — copy the block above.")
    err.print("Paste it here:")
    # soft_wrap so the URL is never broken across lines — a wrapped URL pastes
    # as two broken halves.
    err.print(f"  [cyan]{SUBMIT_URL}[/cyan]", soft_wrap=True)
    err.print("[dim]Nothing has been sent anywhere.[/dim]")


@app.command(rich_help_panel="Share")
def badge(
    output: Annotated[
        Optional[Path],
        typer.Argument(help="Where to write the SVG (default: ./contextrot-badge.svg)."),
    ] = None,
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
    window: Window = None,
) -> None:
    """Write a shields-style SVG badge of your verdict — rendered locally.

    Embed your measured verdict ("context rot | clean ✓") in a README or
    blog post without any badge service seeing your data.
    """
    result = _analyze(data_dir, project, days, window)
    if not result.sessions:
        _no_sessions(days)

    from contextrot.report.badge import render_badge

    out = output or Path("contextrot-badge.svg")
    if out.is_dir():
        out = out / "contextrot-badge.svg"
    try:
        out.write_text(render_badge(result), encoding="utf-8")
    except OSError as e:
        console.print(f"[red]Couldn't write badge to {out}:[/red] {e}")
        raise typer.Exit(code=1) from e
    console.print(f"[green]Badge written:[/green] {out}")
    console.print(f"  Embed: ![context rot]({out.name})", markup=False)


@app.command(rich_help_panel="Understand")
def factors(
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
    window: Window = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """What actually moves your failure rate — beyond context fill.

    The main report asks one question: does a fuller context make your agent
    worse? Often the honest answer is no. This asks the broader one with the same
    statistics — across time of day, how long the agent runs without you, how
    many mistakes a session has already made, which model and which agent — what
    separates your good steps from your bad ones?

    Ranked strongest first. "Clear" means the two groups' confidence ranges don't
    overlap; "maybe" means they do. It's association, not causation.
    """
    from contextrot.report.factors import render as render_factors

    result = _analyze(data_dir, project, days, window, quiet=as_json)
    if not result.steps:
        _no_sessions(days)

    if as_json:
        print(json.dumps({"factors": [factor_dict(f) for f in result.factors]}, indent=2))
        return
    render_factors(result, console, animate=_animate())


@app.command(rich_help_panel="Understand")
def waste(
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Days = 30,
    window: Window = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """How much of your token spend produced nothing.

    Usage trackers can tell you what you spent. None of them can tell you
    which part of it was wasted, because that needs the failure signals: a
    retry of a call that already errored, an edit that missed, a re-read of a
    file still sitting in context. Those tokens were paid for and bought
    nothing.

    Costs come from API list prices, so on a subscription the dollar figures
    are "what this would have cost on the API" rather than a bill you received.
    The shares mean the same thing either way.
    """
    from contextrot.signals import SIGNAL_NAMES

    result = _analyze(data_dir, project, days, window, quiet=as_json)
    if not result.steps:
        _no_sessions(days)

    total = result.total_cost_usd
    rework = result.rework_cost_usd
    share = (rework / total) if total > 0 else 0.0
    slipped = [st for st in result.steps if st.degraded]

    # Per-signal cost. A step can fire several signals, so these overlap and
    # deliberately do not sum to the total — labelled as such rather than
    # silently apportioned, which would invent a precision that isn't there.
    by_signal = {
        name: sum(st.cost_usd for st in result.steps if getattr(st, name, False))
        for name in SIGNAL_NAMES
    }

    if as_json:
        print(
            json.dumps(
                {
                    "version": __version__,
                    "days": result.days,
                    "steps": len(result.steps),
                    "slipped_steps": len(slipped),
                    "total_usd": round(total, 2),
                    "wasted_usd": round(rework, 2),
                    "wasted_share": round(share, 4),
                    "by_signal_usd": {k: round(v, 2) for k, v in by_signal.items()},
                    "pricing_basis": "api_list_prices",
                    "note": "Signals overlap; by_signal does not sum to wasted_usd.",
                },
                indent=2,
            )
        )
        return

    console.print()
    head = Text()
    head.append(f"  {share:.1%}", style="bold red" if share >= 0.05 else "bold yellow")
    head.append(" of your token spend went to steps that slipped", style="bold")
    console.print(head)
    console.print(
        f"  [dim]{len(slipped):,} of {len(result.steps):,} steps"
        + (f" over the last {result.days} days" if result.days else "")
        + f" · ${rework:,.2f} of ${total:,.2f} at API list prices[/dim]"
    )
    console.print()

    # Ranked by cost, with a bar: the point of this table is which failure costs
    # most, and comparing five dollar figures by eye is work the bar can do.
    signal_rows = sorted(
        (
            (name, sum(1 for st in result.steps if getattr(st, name, False)), by_signal[name])
            for name in SIGNAL_NAMES
        ),
        key=lambda r: r[2],
        reverse=True,
    )
    signal_rows = [r for r in signal_rows if r[1]]
    worst = max((cost for _, _, cost in signal_rows), default=0.0)

    def _table(rv):
        table = Table(box=None, pad_edge=False, padding=(0, 2, 0, 0))
        table.add_column("  What went wrong", style="cyan", no_wrap=True)
        table.add_column("Steps", justify="right")
        table.add_column("Cost", justify="right")
        table.add_column("", min_width=14, max_width=14)
        for i, (name, n, cost) in enumerate(signal_rows):
            # Every row is present from the first frame and the bars cascade.
            # Revealing whole rows instead would make the costliest failure the
            # last thing to arrive, which is backwards.
            table.add_row(
                f"  {_SIGNAL_BLURB[name]}",
                f"{n:,}",
                f"${cost:,.2f}",
                Text(anim.bar(cost, worst, 14, rv.stagger(i, len(signal_rows))), style="yellow"),
            )
        return table

    anim.play(console, _table, animate=_animate())
    console.print(
        "  [dim]One step can trip several of these, so the rows overlap and "
        "don't sum to the total.[/dim]"
    )
    console.print()


_SIGNAL_BLURB = {
    "tool_error": "Tool calls that errored",
    "edit_failure": "Edits that missed their target",
    "retry": "Same call repeated after an error",
    "reread": "Files re-read that were already in context",
    "self_correction": "“actually, let me fix that”",
}


@app.command(rich_help_panel="Understand")
def water(
    data_dir: DataDir = None,
    project: ProjectF = None,
    days: Annotated[
        int,
        typer.Option("--days", "-d", help="Only the last N days (0 = every session on disk)."),
    ] = 0,
    seconds: Annotated[
        float,
        typer.Option("--seconds", help="How long the animation runs."),
    ] = 5.0,
    animate: Annotated[
        bool,
        typer.Option("--animate/--no-animate", help="Fill the tank, or print one still frame."),
    ] = True,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Keep animating the session you're in right now. Ctrl-C to stop. "
            "Best in a split pane beside your agent.",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """How much water your coding agents have evaporated. Watch it fill up.

    Inference runs in datacenters that evaporate water to stay cool, so your
    token counts convert into litres. This is the one number contextrot
    estimates rather than measures — the token counts are real, everything
    after them comes from published per-prompt figures — so it is quoted with
    its derivation and an honest plus-or-minus-2x, and it is never mixed in
    with the measured parts of a report.

    Covers every agent whose transcripts are still on your disk.

    `--live` keeps animating the session you are in right now, for any agent —
    put it in a split pane. A status line cannot do this: Claude Code re-runs the
    status command when the conversation changes rather than on a timer, so the
    `water` segment there shows a running total and advances its droplet a frame
    at a time rather than animating.
    """
    from contextrot import water as wtr

    if live:
        _watch_water(data_dir)
        return

    sessions, _skipped = _load(data_dir, project, days or None, quiet=as_json)
    if not sessions:
        _no_sessions(days or None)

    totals = wtr.totals_for_sessions(sessions)

    if as_json:
        print(
            json.dumps(
                {
                    "water_ml": round(totals.ml, 2),
                    "water_cooling_ml": round(totals.cooling_ml, 2),
                    "water_generation_ml": round(totals.generation_ml, 2),
                    "energy_wh": round(totals.wh, 4),
                    "sessions": totals.sessions,
                    "steps": totals.steps,
                    "tokens": {
                        "input": totals.input_tokens,
                        "cache_creation": totals.cache_creation_tokens,
                        "cache_read": totals.cache_read_tokens,
                        "output": totals.output_tokens,
                    },
                    "by_bucket_ml": {k: round(v, 2) for k, v in totals.by_bucket.items()},
                    "by_agent_ml": {k: round(v, 2) for k, v in totals.by_agent.items()},
                    "by_model_ml": {k: round(v, 2) for k, v in totals.by_model.items()},
                    "days": days or None,
                    "estimated": True,
                    "uncertainty_factor": wtr.UNCERTAINTY_FACTOR,
                }
            )
        )
        return

    _render_water(totals, seconds=seconds, animate=animate)


def _watch_water(data_dir: Optional[Path]) -> None:
    """Animate the live session's water until Ctrl-C.

    Separate from the status line rather than an improvement to it: Claude Code
    re-runs a status command on conversation events, not on a timer, so nothing
    rendered there can animate at a watchable rate. This owns its own clock.
    """
    from contextrot.live import detect_live_session
    from contextrot.report import droplets
    from contextrot.water import comparison, session_water

    if not droplets.can_animate(console):
        console.print(
            "[yellow]--live needs a terminal.[/yellow] "
            "Run [cyan]contextrot water[/cyan] for a one-off report instead."
        )
        raise typer.Exit(code=1)

    def read():
        session = detect_live_session(data_dir=data_dir, within_minutes=60)
        if session is None:
            return None
        reading = session_water(session.path)
        if reading is None:
            return None
        where = comparison(reading.ml) or "barely a drop yet"
        return reading.ml, f"{session.source} · {where}"

    droplets.watch(console, read)


def _render_water(totals, *, seconds: float, animate: bool) -> None:
    """The animation, then the breakdown behind it."""
    from rich.padding import Padding

    from contextrot import water as wtr
    from contextrot.modelkey import model_label
    from contextrot.report import droplets

    # Short on purpose: the caption sits inside the animated frame and must not
    # wrap (see droplets.frame), so the counts go in the breakdown below.
    scope = wtr.comparison(totals.ml) or "barely a drop yet"
    droplets.play(
        console,
        totals.ml,
        f"of water · {scope}",
        seconds=seconds,
        animate=animate,
    )

    def body(renderable) -> None:
        console.print(Padding(renderable, (0, 0, 0, 2)))

    rows = totals.bucket_rows()
    if rows:
        console.print()
        console.print(Text("  Where it went", style="bold"))
        table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0))
        table.add_column(style="dim")
        table.add_column(justify="right")
        table.add_column(justify="right", style="dim")
        for label, ml, share in rows:
            table.add_row(label, wtr.fmt_volume(ml), f"{share * 100:.0f}%")
        body(table)

    console.print()
    for label, ranked, pretty in (
        ("By agent", totals.ranked(totals.by_agent, limit=3), str),
        ("By model", totals.ranked(totals.by_model, limit=3), model_label),
    ):
        # One line each, not a table: with two or three entries a table is more
        # chrome than content, and this is the supporting detail, not the point.
        if len(ranked) < 2:
            continue
        line = Text(f"{label:<10}", style="dim")
        line.append(" · ".join(f"{pretty(name)} {wtr.fmt_volume(ml)}" for name, ml, _ in ranked))
        body(line)

    console.print()
    # The two halves of the figure, because people reasonably assume "water" means
    # the cooling towers, and the power station's share is the larger of the two.
    split = Text(style="dim")
    split.append(wtr.fmt_volume(totals.cooling_ml), style="cyan")
    split.append(" cooling the datacenter, ")
    split.append(wtr.fmt_volume(totals.generation_ml), style="cyan")
    split.append(" generating the electricity")
    body(split)

    scale = Text(style="dim")
    scale.append(wtr.fmt_energy(totals.wh), style="cyan")
    scale.append(
        f" of energy · {wtr.fmt_tokens(totals.total_tokens)} tokens · "
        f"{totals.sessions:,} sessions · {totals.steps:,} steps"
    )
    body(scale)

    band = Text(style="dim")
    band.append("Somewhere between ")
    band.append(wtr.fmt_volume(totals.ml / wtr.UNCERTAINTY_FACTOR), style="cyan")
    band.append(" and ")
    band.append(wtr.fmt_volume(totals.ml * wtr.UNCERTAINTY_FACTOR), style="cyan")
    band.append(", on the honest error bar below.")
    body(band)

    console.print()
    body(Text(wtr.provenance(), style="dim"))
    console.print()


@app.command(rich_help_panel="Understand")
def trends(
    data_dir: DataDir = None,
    days: Days = 90,
    window: Window = None,
    weeks: Annotated[
        int, typer.Option("--weeks", "-w", help="How many recent weeks to show.")
    ] = 8,
) -> None:
    """Week-over-week trend — is your context hygiene improving?

    This is also the before/after check for `contextrot fix`: change your
    setup, keep working, re-run trends and watch whether failure rate and
    startup overhead actually moved.
    """
    from contextrot.analysis.trends import build_trend, trend_verdict

    result = _analyze(data_dir, None, days, window)
    if not result.sessions:
        _no_sessions(days)

    trend = build_trend(result.steps, weeks=weeks)
    if not trend:
        console.print(
            "[yellow]No timestamped steps found[/yellow] — trends need transcripts "
            "that record per-step timestamps."
        )
        raise typer.Exit(code=1)

    kind, text = trend_verdict(trend)
    style = {"improving": "green", "worsening": "red", "flat": "cyan", "insufficient": "yellow"}[
        kind
    ]
    console.print(f"[{style} bold]{text}[/]")
    console.print()

    # A bar per week: this command exists to show direction, and direction is a
    # shape, not six percentages you have to hold in your head.
    peak = max((w.rate for w in trend), default=0.0)

    def _table(rv):
        table = Table(title=f"Last {len(trend)} weeks")
        table.add_column("Week of", style="cyan")
        table.add_column("Steps", justify="right", style="dim")
        table.add_column("Failure", justify="right")
        table.add_column("", min_width=12, max_width=12)
        table.add_column("95% CI", justify="right", style="dim")
        table.add_column("Avg fill", justify="right")
        table.add_column("Startup tokens", justify="right")

        # Weeks are in time order, so the bars draw left-to-right through history
        # and the trend's direction appears as it is drawn.
        for i, w in enumerate(trend):
            ci = f"{w.ci[0]:.0%}–{w.ci[1]:.0%}"
            startup = f"{w.startup_tokens:,}" if w.startup_tokens is not None else "n/a"
            thin = " [dim]*[/dim]" if w.steps < 30 else ""
            table.add_row(
                w.label,
                f"{w.steps}{thin}",
                f"{w.rate:.1%}",
                Text(anim.bar(w.rate, peak, 12, rv.stagger(i, len(trend))), style="magenta"),
                ci,
                f"{w.avg_fill:.0f}%",
                startup,
            )
        return table

    anim.play(console, _table, animate=_animate())
    console.print("[dim]* fewer than 30 steps — too thin to weigh in the trend.[/dim]")


@app.command(rich_help_panel="Act on it")
def fix(
    data_dir: DataDir = None,
    days: Days = 30,
    window: Window = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Actually disable unused global MCP servers (backs up the config first). "
            "Without this, fix is a dry run and writes nothing.",
        ),
    ] = False,
    config: Annotated[
        Optional[Path],
        typer.Option("--config", help="Path to Claude Code config (default: ~/.claude.json)."),
    ] = None,
) -> None:
    """Turn the report's prescriptions into concrete, checkable actions.

    Dry-run by default: it inspects your config and prints what it would change,
    writing nothing. Pass --apply to disable unused *global* MCP servers (moved
    to a reversible stash after a full backup, with a y/N prompt per server).
    Per-project servers and CLAUDE.md are reported only, never auto-edited.
    """
    claude_json = config or (Path.home() / ".claude.json")
    claude_md = Path.home() / ".claude" / "CLAUDE.md"

    result = _analyze(data_dir, None, days, window)
    if not result.sessions:
        _no_sessions(days)

    # 1. The existing prescriptions, as-is.
    if result.prescriptions:
        console.print("[bold]Prescriptions from your data[/bold]")

        def _advice(visible):
            # Already ranked by impact, so the first one to arrive is the one
            # worth doing first — arrival order is the ranking.
            lines: list = []
            for i, pres in enumerate(visible, 1):
                head = Text(f"  {i}. {pres.title}", style="yellow")
                lines.append(head)
                lines.append(Text(f"     {pres.detail}"))
            return Group(*lines)

        anim.rows(
            console,
            _advice,
            sorted(result.prescriptions, key=lambda x: x.priority),
            animate=_animate(),
        )
        console.print()

    # 2. CLAUDE.md size (report only — never auto-edited).
    md = claude_md_report(claude_md)
    if md is not None:
        console.print(
            f"[bold]Global CLAUDE.md[/bold]: ~{md.token_estimate:,} tokens "
            f"({md.chars:,} chars) loaded before your first word, every session — "
            f"{md.path}"
        )
        console.print("  Trim stale sections by hand; contextrot never rewrites your prose.")
        console.print()

    # 3. Unused MCP servers.
    unused = unused_mcp_servers(result.sessions, claude_json)
    if not unused.any:
        console.print(
            "[green]No unused MCP servers found[/green] "
            "(every configured server had at least one tool call in this window)."
        )
        raise typer.Exit(code=0)

    if unused.project_unused:
        console.print(
            "[bold]Project-scoped MCP servers unused this window[/bold] "
            "(reported only — remove with the Claude CLI if you agree):"
        )
        for srv in unused.project_unused:
            console.print(
                f"  [cyan]{srv.name}[/cyan]  in {project_label(srv.source)}  →  "
                f"[dim]claude mcp remove {srv.name}[/dim]"
            )
        console.print()

    if not unused.global_unused:
        raise typer.Exit(code=0)

    names = [s.name for s in unused.global_unused]
    console.print(
        f"[bold]Global MCP servers unused this window[/bold]: {', '.join(names)}"
    )
    if not apply:
        console.print(
            "  [dim]Dry run.[/dim] Re-run with [bold]--apply[/bold] to disable these "
            "(moved to a reversible stash after a full backup). Nothing was written."
        )
        raise typer.Exit(code=0)

    to_disable = []
    for name in names:
        if typer.confirm(f"Disable global MCP server '{name}'?", default=False):
            to_disable.append(name)
    if not to_disable:
        console.print("Nothing disabled.")
        raise typer.Exit(code=0)

    backup, moved = disable_global_servers(claude_json, to_disable)
    console.print(f"[green]Disabled:[/green] {', '.join(moved)}")
    console.print(f"  Backup written: {backup}")
    console.print(
        "  Undo: restore the backup, or move the entries back from "
        "'contextrotDisabledMcpServers' to 'mcpServers'."
    )


_SETUP_SNIPPETS = {
    "tmux": """# contextrot in your tmux status bar (~/.tmux.conf)
# Works with ANY coding agent — it reads whichever session is live.
set -g status-interval 5
set -ag status-right ' #(contextrot status --format tmux) '
# reload with:  tmux source-file ~/.tmux.conf""",
    "starship": """# contextrot as a Starship module (~/.config/starship.toml)
[custom.contextrot]
command = 'contextrot status --format plain'
when = 'contextrot status --format plain'
shell = ['sh', '-c']
format = '[$output]($style) '
style = 'bold yellow'""",
    "bash": """# contextrot in your bash prompt (~/.bashrc)
__contextrot_ps1() { contextrot status --format ansi 2>/dev/null; }
PS1='$(__contextrot_ps1)\\n'"$PS1\"""",
    "zsh": """# contextrot in your zsh prompt (~/.zshrc)
__contextrot_ps1() { contextrot status --format ansi 2>/dev/null }
setopt PROMPT_SUBST
RPROMPT='$(__contextrot_ps1)'""",
    "fish": """# contextrot in your fish prompt (~/.config/fish/functions/fish_right_prompt.fish)
function fish_right_prompt
    contextrot status --format plain 2>/dev/null
end""",
}


@app.command(rich_help_panel="Set up & troubleshoot")
def doctor(
    data_dir: DataDir = None,
    days: Days = 30,
) -> None:
    """Explain what contextrot can and can't see — and why you have no verdict yet.

    Run this when a report says "not enough data" or an agent you use is
    missing: it shows which agents were found, where it looked, how many steps
    each contributed, whether you have enough fresh/deep steps for a verdict,
    and whether the live surfaces are installed. Paths and counts only — it
    never prints your transcripts.
    """
    import platform

    from contextrot.adapters import ADAPTERS
    from contextrot.analysis import analyze, load_sessions
    from contextrot.analysis.rot import VERDICT_MIN_N
    from contextrot.calibration import calibration_path, load_calibration

    console.print()
    console.rule("[bold]What contextrot can see[/bold]")
    # Version and platform first: this output is what the bug template asks for,
    # and "which version, on what" is the first question on every report.
    console.print(
        f"[dim]contextrot {__version__} · Python {platform.python_version()} · "
        f"{platform.system()} {platform.release()}[/dim]"
    )
    console.print()

    found_any = False
    probed: list[tuple[str, str, str]] = []

    # Each probe is a filesystem walk, so this genuinely takes time. Showing which
    # agent is being looked for as it is looked for is the honest version of what
    # used to happen in silence before a finished table appeared.
    with anim.Checklist(console, animate=_animate()) as checks:
        for name, adapter in ADAPTERS.items():
            checks.checking(f"looking for {name}")
            try:
                paths = adapter.discover(data_dir)
            except Exception as e:  # noqa: BLE001 — doctor must never crash
                probed.append((name, "[red]error[/red]", f"{type(e).__name__}: {e}"))
                checks.resolved(Text(f"  ✗ {name}", style="red"))
                continue
            count = len({str(p) for p in paths})
            where = str(paths[0].parent) if paths else _search_hint(name, data_dir)
            if count:
                found_any = True
                probed.append((name, f"[green]{count}[/green]", where))
                checks.resolved(Text(f"  ✓ {name} — {count} transcripts", style="green"))
            else:
                probed.append((name, "[dim]none[/dim]", where))
                checks.resolved(Text(f"  · {name} — none", style="dim"))

    def _table(visible):
        table = Table(show_edge=False, pad_edge=False)
        table.add_column("Agent", style="cyan")
        table.add_column("Transcripts", justify="right")
        table.add_column("Where it looked", style="dim", overflow="fold")
        for name, count_cell, where in visible:
            table.add_row(name, count_cell, where)
        return table

    anim.rows(console, _table, probed, animate=_animate())
    for adapter in ADAPTERS.values():
        try:
            note = adapter.unreadable_note(data_dir)
        except Exception:  # noqa: BLE001 — doctor must never crash
            note = None
        if note:
            console.print(f"[dim]  note: {note}[/dim]")
    console.print()

    if not found_any:
        console.print(
            "[yellow]No transcripts found for any supported agent.[/yellow] "
            "If you do use one of these, point contextrot at its data folder with "
            "--data-dir, and please open an issue with the path — that's usually a "
            "storage-location change we should support."
        )
        return

    sessions, skipped = load_sessions(data_dir, None, days)
    result = analyze(data_dir=data_dir, project_filter=None, days=days)
    steps = result.steps

    console.rule("[bold]Do you have enough for a verdict?[/bold]")
    console.print()
    curve = result.curve
    low_max, high_min = curve.low_zone_max, curve.high_zone_min
    fresh, deep = curve.low_fill_n, curve.high_fill_n
    window = result.composition.context_window

    def _need(label: str, have: int) -> Text:
        t = Text()
        t.append(f"  {label}: ", style="bold")
        ok = have >= VERDICT_MIN_N
        t.append(f"{have}", style="green" if ok else "yellow")
        t.append(f" of ~{VERDICT_MIN_N} needed", style="dim")
        t.append("  ✓" if ok else "  (keep going)", style="green" if ok else "dim")
        return t

    console.print(f"  Analyzed: [bold]{len(sessions)}[/bold] sessions, "
                  f"[bold]{len(steps)}[/bold] steps"
                  + (f", last {days} days" if days else ", all history")
                  + f" ({skipped} sessions too short to read)")
    console.print(f"  Context window in use: [bold]{window:,}[/bold] tokens")
    console.print(
        f"  Compared: fresh = under [bold]{low_max:.0f}%[/bold] full "
        f"(~{int(low_max / 100 * window):,} tokens) vs "
        f"deep = over [bold]{high_min:.0f}%[/bold] (~{int(high_min / 100 * window):,})"
        + ("  [dim](your own range — you never reach the usual 60%)[/dim]"
           if curve.zone_mode == "adaptive" else "")
    )
    console.print(_need("Fresh-context steps", fresh))
    console.print(_need("Deep-context steps", deep))
    console.print()
    console.print(f"  Verdict now: [bold]{result.verdict_kind}[/bold] — {result.verdict_text}")

    if result.verdict_kind == "insufficient":
        console.print()
        if days:
            console.print(
                "  [yellow]Most likely fix:[/yellow] widen the window — "
                "[cyan]contextrot --days 90[/cyan] (or [cyan]--days 0[/cyan] for all history)."
            )
        if deep < VERDICT_MIN_N and fresh >= VERDICT_MIN_N:
            console.print(
                f"  Your sessions rarely get full (deep starts at "
                f"{int(high_min / 100 * window):,} tokens), and your fill barely "
                "varies — so there's no fuller-vs-emptier contrast to measure yet."
            )

    console.print()
    console.rule("[bold]Live surfaces[/bold]")
    console.print()
    cal_set = load_calibration()
    if cal_set is None:
        console.print("  Calibration: [yellow]none yet[/yellow] — run a plain "
                      "[cyan]contextrot[/cyan] to create it.")
    else:
        console.print(f"  Calibration: [green]present[/green] "
                      f"[dim]{calibration_path()}[/dim]")
        _report_scopes(cal_set)
    _report_installed_surfaces()
    console.print()


def _search_hint(agent: str, data_dir: Optional[Path]) -> str:
    """Where an adapter would have looked when it found nothing."""
    if data_dir is not None:
        return f"{data_dir} (from --data-dir)"
    hints = {
        "claude-code": "~/.claude/projects",
        "opencode": "~/.local/share/opencode (or OPENCODE_DATA_DIR)",
        "codex": "~/.codex/sessions",
        "gemini-cli": "~/.gemini/tmp, ~/.qwen/tmp",
        "cline": "VS Code globalStorage (Cline/Roo/Kilo)",
        "antigravity": "~/.gemini/antigravity-cli, ~/.gemini/antigravity-ide",
        "goose": "~/.local/share/goose/sessions (or GOOSE_PATH_ROOT)",
    }
    return hints.get(agent, "default location")


def _threshold_cell(cal) -> str:
    """The threshold, in as few characters as carry the meaning.

    "none" and "unclear" are different answers: the first means the curve was
    measured and stays flat, the second that something is off but no single
    crossing point cleared the confidence floor.
    """
    if cal.knee_pct is not None:
        return f"~{cal.knee_pct:.0f}%"
    return "none" if cal.verdict_kind == "clean" else "unclear"


def _report_scopes(cal_set) -> None:
    """Every curve the live surfaces can resolve to, narrowest first.

    A table rather than a sentence per row: thresholds are measured per agent
    and per model because they genuinely differ, and seeing them side by side
    is the point — it is what makes it obvious the statusline is not quoting
    somebody else's number at you.
    """
    from contextrot.calibration import MIN_CALIBRATED_STEPS

    rows = sorted(
        cal_set.scopes.values(),
        key=lambda c: (c.scope_kind != "agent+model", c.scope_kind != "model", -c.steps),
    )
    rows.append(cal_set.global_curve)

    table = Table(box=None, pad_edge=False, padding=(0, 2, 0, 0))
    table.add_column("  Measured curve", style="cyan", no_wrap=True)
    table.add_column("Steps", justify="right")
    table.add_column("Threshold")
    table.add_column("Measured to", justify="right")
    table.add_column("")

    for curve in rows:
        thin = curve.steps < MIN_CALIBRATED_STEPS
        deepest = curve.deepest_reliable_fill()
        depth = f"{deepest:.0f}% full" if deepest is not None and deepest < 100 else "—"
        if thin:
            note = "too few steps to quote"
        elif curve.blended_axis:
            note = f"blends {curve.blend_note}"
        else:
            note = ""
        style = "dim" if thin else ""
        table.add_row(
            f"  {curve.scope_label}",
            f"{curve.steps:,}",
            _threshold_cell(curve),
            depth,
            f"[dim]{note}[/dim]" if note else "",
            style=style,
        )
    console.print(table)
    if cal_set.scopes:
        console.print(
            "  [dim]Live surfaces use the narrowest of these that fits your "
            "current session.[/dim]"
        )


def _report_installed_surfaces() -> None:
    """Whether the Claude Code statusline / hook entries are installed."""
    from contextrot.install import (
        claude_settings_path,
        has_hook,
        is_contextrot_entry,
        read_settings,
    )

    path = claude_settings_path()
    try:
        settings = read_settings(path)
    except (OSError, ValueError) as e:
        console.print(f"  Claude Code settings: [yellow]unreadable[/yellow] ({e})")
        return
    if not settings:
        console.print(f"  Claude Code settings: [dim]none at {path}[/dim]")
        return
    statusline = is_contextrot_entry(settings.get("statusLine"))
    console.print(
        "  Statusline: "
        + ("[green]installed[/green]" if statusline else "[dim]not installed[/dim]")
        + ("" if statusline else " — [cyan]contextrot install statusline --apply[/cyan]")
    )
    hooked = has_hook(settings)
    console.print(
        "  Warning hook: "
        + ("[green]installed[/green]" if hooked else "[dim]not installed[/dim]")
        + ("" if hooked else " — [cyan]contextrot install hook --apply[/cyan]")
    )
    console.print(
        "  [dim]Any terminal / any agent: [/dim][cyan]contextrot status --setup tmux[/cyan]"
    )


@app.command(rich_help_panel="Watch it live")
def status(
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            "-f",
            help="Output style: ansi (default), plain, tmux, or json.",
        ),
    ] = "ansi",
    within: Annotated[
        float,
        typer.Option(
            "--within",
            help="Only report a session touched in the last N minutes (0 = any age).",
        ),
    ] = 30.0,
    setup: Annotated[
        Optional[str],
        typer.Option(
            "--setup",
            help="Print a copy-paste snippet for tmux, starship, bash, zsh, or fish "
            "(prints only — writes nothing).",
        ),
    ] = None,
    segments: Annotated[
        Optional[str],
        typer.Option(
            "--segments",
            help="Which segments to show, comma-separated: ctx, tokens, health, "
            "plan, water, cost (or 'all'). Default: ctx,tokens,health,plan.",
        ),
    ] = None,
    legend: Annotated[
        bool,
        typer.Option("--legend", help="Explain what every segment of the line means."),
    ] = False,
    data_dir: DataDir = None,
) -> None:
    """Live context health for whatever agent you're using right now.

    Unlike `statusline` (which Claude Code pushes data into), this *pulls*: it
    finds the most recently active session across every supported agent and
    prints one line. That makes it work anywhere a status bar can run a command
    — tmux, Starship, a shell prompt, Waybar — with Codex, Gemini CLI, OpenCode,
    Cline, or Claude Code alike.

    Run `contextrot status --setup tmux` for a ready-made snippet, or
    `contextrot status --legend` to decode every segment of the line.
    """
    if legend:
        from contextrot.statusline import LEGEND

        console.print(LEGEND, markup=False, highlight=False, soft_wrap=True)
        return

    if setup:
        key = setup.strip().lower()
        snippet = _SETUP_SNIPPETS.get(key)
        if snippet is None:
            console.print(
                f"[yellow]Unknown target '{setup}'.[/yellow] Choose one of: "
                + ", ".join(sorted(_SETUP_SNIPPETS))
            )
            raise typer.Exit(code=1)
        console.print(snippet, markup=False, highlight=False)
        return

    if fmt not in ("ansi", "plain", "tmux", "json"):
        console.print(
            f"[yellow]Unknown format '{fmt}'.[/yellow] Choose one of: ansi, plain, tmux, json"
        )
        raise typer.Exit(code=1)

    from contextrot.calibration import load_calibration
    from contextrot.statusline import PALETTES, parse_segments, render_fill

    picked = parse_segments(segments)

    from contextrot.live import detect_live_session

    session = detect_live_session(
        data_dir=data_dir, within_minutes=within if within > 0 else None
    )
    if session is None:
        # Print nothing: a status bar should stay empty rather than show noise.
        if fmt == "json":
            print(json.dumps({"live": False}))
        return

    # Resolve the curve for THIS agent and model, not the blended one: a knee
    # measured on another agent's sessions describes another agent.
    cal_set = load_calibration()
    cal = (
        cal_set.resolve(agent=session.source, model=session.model)
        if cal_set is not None
        else None
    )
    # JSON reports water unconditionally — a machine-readable payload has no
    # line width to protect — but the rendered line only pays for it when asked.
    live_water = None
    if fmt == "json" or "water" in picked:
        from contextrot.water import session_water

        live_water = session_water(session.path)

    if fmt == "json":
        knee = cal.knee_pct if cal is not None and cal.calibrated else None
        rate = cal.rate_at_fill(session.fill_pct) if cal is not None else None
        print(
            json.dumps(
                {
                    "live": True,
                    "agent": session.source,
                    "fill_pct": round(session.fill_pct, 1),
                    "model": session.model,
                    "prompt_tokens": session.prompt_tokens or None,
                    "context_window": session.window or None,
                    "tokens_left": session.tokens_left if session.window else None,
                    "knee_pct": knee,
                    "past_knee": knee is not None and session.fill_pct >= knee,
                    "failure_rate_here": round(rate, 4) if rate is not None else None,
                    "turns_left": (
                        cal_set.turn_cost.turns_left(session.tokens_left)
                        if cal_set is not None and session.window
                        else None
                    ),
                    "heavy_turns_left": (
                        cal_set.turn_cost.heavy_turns_left(session.tokens_left)
                        if cal_set is not None and session.window
                        else None
                    ),
                    "median_turn_tokens": (
                        cal_set.turn_cost.median or None if cal_set is not None else None
                    ),
                    "scope": cal.scope_kind if cal is not None else None,
                    "scope_label": cal.scope_label if cal is not None else None,
                    "scope_is_fallback": cal.is_fallback if cal is not None else None,
                    "water_ml": (
                        round(live_water.ml, 2) if live_water is not None else None
                    ),
                    "age_seconds": round(session.age_seconds),
                }
            )
        )
        return

    # Plain print: status bars display raw bytes, and rich would mangle markup.
    print(
        render_fill(
            session.fill_pct,
            cal,
            PALETTES[fmt],
            tokens=session.prompt_tokens or None,
            window=session.window or None,
            segments=picked,
            turn_cost=cal_set.turn_cost if cal_set is not None else None,
            water=live_water,
        )
    )


@app.command(rich_help_panel="Run by your agent, not by you")
def statusline(
    segments: Annotated[
        Optional[str],
        typer.Option(
            "--segments",
            help="Which segments to show, comma-separated: ctx, tokens, health, "
            "plan, water, cost (or 'all'). Default: ctx,tokens,health,plan.",
        ),
    ] = None,
    legend: Annotated[
        bool,
        typer.Option("--legend", help="Explain what every segment of the line means."),
    ] = False,
) -> None:
    """The Claude Code status line (Claude Code pipes session JSON to it).

    Wire it up with `contextrot install statusline` — Claude Code pipes live
    session JSON to this command and displays what it prints: current context
    fill and absolute token counts, colored against YOUR measured degradation
    curve rather than a generic threshold, plus your subscription rate limits
    when Claude Code reports them.

    Run `contextrot statusline --legend` to decode the line, and a plain
    `contextrot` report now and then to recalibrate.
    """
    from contextrot.calibration import load_calibration
    from contextrot.statusline import LEGEND, parse_segments, render_statusline

    if legend:
        console.print(LEGEND, markup=False, highlight=False, soft_wrap=True)
        return

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # Plain print, not rich: Claude Code displays the raw bytes, and rich
    # soft-wrapping or highlighting would mangle the ANSI segment.
    # The statusline only ever runs inside Claude Code, and the payload names
    # the live model — enough to resolve this session's own curve.
    cal_set = load_calibration()
    model = payload.get("model")
    model_id = model.get("id", "") if isinstance(model, dict) else ""
    cal = (
        cal_set.resolve(agent="claude-code", model=str(model_id))
        if cal_set is not None
        else None
    )
    print(
        render_statusline(
            payload,
            cal,
            segments=parse_segments(segments),
            turn_cost=cal_set.turn_cost if cal_set is not None else None,
        )
    )


@app.command(rich_help_panel="Run by your agent, not by you")
def hook() -> None:
    """Warn once, inside Claude Code, when a session crosses your threshold.

    Wire it up with `contextrot install hook`. Reads hook JSON from stdin,
    checks the live transcript's context fill against your measured
    degradation threshold, and emits a systemMessage the first time a
    session crosses it. Silent when uncalibrated or your curve has no knee.
    """
    from contextrot.calibration import load_calibration
    from contextrot.hook import evaluate

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        msg = evaluate(payload, load_calibration())
    except Exception:  # noqa: BLE001 — a crashing hook disrupts the session
        msg = None
    if msg:
        print(json.dumps({"systemMessage": msg}))


@app.command(rich_help_panel="Run by your agent, not by you")
def mcp() -> None:
    """Let an MCP-capable agent query your report mid-session (stdio server).

    Tools: rot_report, agents_ranking, prescriptions. Register with e.g.
    `claude mcp add contextrot -- contextrot mcp`. Local files only —
    stdio is a pipe to the parent process, and contextrot makes zero
    network calls.
    """
    from contextrot.mcp import serve

    serve()


InstallSettings = Annotated[
    Optional[Path],
    typer.Option(
        "--settings",
        help="Path to Claude Code settings.json (default: ~/.claude/settings.json).",
    ),
]


def _checked_segments(spec: Optional[str]) -> str:
    """Normalize a --segments spec, or exit on a name that doesn't exist.

    The statusline itself drops unknown names silently — it runs on every render
    and must never fail a session over a typo. Install is the opposite: it is a
    one-off, deliberate act, and silently writing a config that quietly omits
    the segment you asked for is how people conclude the feature is broken.
    """
    from contextrot.statusline import SEGMENT_NAMES, parse_segments

    if not spec:
        return ""
    wanted = [w.strip().lower() for w in spec.split(",") if w.strip()]
    unknown = [w for w in wanted if w not in SEGMENT_NAMES and w != "all"]
    if unknown:
        console.print(
            f"[red]Unknown segment(s):[/red] {', '.join(unknown)}\n"
            f"Choose from: {', '.join(SEGMENT_NAMES)} (or 'all')."
        )
        raise typer.Exit(code=2)
    return ",".join(parse_segments(spec))


@app.command(rich_help_panel="Set up & troubleshoot")
def install(
    target: Annotated[
        str, typer.Argument(help="What to install: 'statusline'.")
    ],
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Actually write settings.json (backs it up first). "
            "Without this, install is a dry run and writes nothing.",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Replace an existing non-contextrot statusLine (still backed up).",
        ),
    ] = False,
    segments: Annotated[
        Optional[str],
        typer.Option(
            "--segments",
            help="For 'statusline': which segments the installed line renders "
            "(ctx, tokens, health, plan, water, cost, or 'all'). "
            "Default: ctx,tokens,health,plan.",
        ),
    ] = None,
    settings: InstallSettings = None,
) -> None:
    """Install a contextrot live surface into Claude Code. Dry-run by default."""
    from contextrot.install import (
        add_hook,
        claude_settings_path,
        has_hook,
        hook_entry,
        is_contextrot_entry,
        read_settings,
        statusline_entry,
        write_settings_with_backup,
    )

    if target not in ("statusline", "hook"):
        console.print(
            f"[red]Unknown install target:[/red] {target} (expected 'statusline' or 'hook')"
        )
        raise typer.Exit(code=2)

    path = settings or claude_settings_path()
    try:
        current = read_settings(path)
    except (ValueError, OSError) as e:
        console.print(f"[red]Couldn't read {path}:[/red] {e}")
        raise typer.Exit(code=1) from e

    if target == "statusline":
        entry = statusline_entry(_checked_segments(segments))
        existing = current.get("statusLine")
        if existing == entry:
            console.print(f"[green]Already installed[/green] in {path} — nothing to do.")
            raise typer.Exit(code=0)
        if existing is not None and not is_contextrot_entry(existing) and not force:
            console.print(
                f"[yellow]A statusLine is already configured[/yellow] in {path}:\n"
                f"  {json.dumps(existing)}\n"
                "It isn't contextrot's, so it won't be replaced without [bold]--force[/bold] "
                "(the previous file is backed up either way)."
            )
            raise typer.Exit(code=1)
        preview = {"statusLine": entry}
    else:
        if has_hook(current):
            console.print(f"[green]Already installed[/green] in {path} — nothing to do.")
            raise typer.Exit(code=0)
        preview = {"hooks": {"PostToolUse": ["…existing entries…", hook_entry()]}}

    console.print(f"[bold]Would set in {path}:[/bold]")
    console.print(json.dumps(preview, indent=2))
    if not apply:
        console.print(
            "  [dim]Dry run.[/dim] Re-run with [bold]--apply[/bold] to write "
            "(the previous settings.json is backed up first). Nothing was written."
        )
        raise typer.Exit(code=0)

    if not typer.confirm(f"Write {target} config to {path}?", default=False):
        console.print("Nothing written.")
        raise typer.Exit(code=0)

    if target == "statusline":
        # The entry previewed above, not a fresh one: re-deriving it was harmless
        # while it took no arguments, and silently drops --segments now that it does.
        current["statusLine"] = entry
        done = "[green]Statusline installed.[/green] It appears on your next interaction."
    else:
        add_hook(current)
        done = (
            "[green]Hook installed.[/green] You'll get a one-time warning whenever a "
            "session crosses your measured degradation threshold."
        )
    backup = write_settings_with_backup(path, current)
    console.print(done)
    if backup is not None:
        console.print(f"  Backup written: {backup}")
    console.print(f"  Undo: `contextrot uninstall {target} --apply`, or restore the backup.")


@app.command(rich_help_panel="Set up & troubleshoot")
def uninstall(
    target: Annotated[
        str, typer.Argument(help="What to uninstall: 'statusline'.")
    ],
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Actually write settings.json (backs it up first). "
            "Without this, uninstall is a dry run and writes nothing.",
        ),
    ] = False,
    settings: InstallSettings = None,
) -> None:
    """Remove a contextrot live surface from Claude Code. Dry-run by default."""
    from contextrot.install import (
        claude_settings_path,
        has_hook,
        is_contextrot_entry,
        read_settings,
        remove_hook,
        write_settings_with_backup,
    )

    if target not in ("statusline", "hook"):
        console.print(
            f"[red]Unknown uninstall target:[/red] {target} (expected 'statusline' or 'hook')"
        )
        raise typer.Exit(code=2)

    path = settings or claude_settings_path()
    try:
        current = read_settings(path)
    except (ValueError, OSError) as e:
        console.print(f"[red]Couldn't read {path}:[/red] {e}")
        raise typer.Exit(code=1) from e

    if target == "statusline":
        existing = current.get("statusLine")
        if existing is None:
            console.print("[green]No statusLine configured[/green] — nothing to remove.")
            raise typer.Exit(code=0)
        if not is_contextrot_entry(existing):
            console.print(
                "[yellow]The configured statusLine isn't contextrot's[/yellow] — "
                "not touching it:\n"
                f"  {json.dumps(existing)}"
            )
            raise typer.Exit(code=1)
        what = "'statusLine'"
    else:
        if not has_hook(current):
            console.print("[green]No contextrot hook configured[/green] — nothing to remove.")
            raise typer.Exit(code=0)
        what = "the contextrot PostToolUse hook"

    console.print(f"[bold]Would remove {what} from {path}.[/bold]")
    if not apply:
        console.print(
            "  [dim]Dry run.[/dim] Re-run with [bold]--apply[/bold] to write. "
            "Nothing was written."
        )
        raise typer.Exit(code=0)

    if not typer.confirm(f"Remove {what} from {path}?", default=False):
        console.print("Nothing written.")
        raise typer.Exit(code=0)

    if target == "statusline":
        del current["statusLine"]
        done = "[green]Statusline removed.[/green]"
    else:
        remove_hook(current)
        done = "[green]Hook removed.[/green]"
    backup = write_settings_with_backup(path, current)
    console.print(done)
    if backup is not None:
        console.print(f"  Backup written: {backup}")


if __name__ == "__main__":
    app()
