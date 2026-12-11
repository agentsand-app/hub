"""Terminal presentation only. Pipes, JSON and credential-bearing prompts stay plain."""

import json
import sys
from collections import Counter

import typer
from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.style import Style
from rich.table import Table
from rich.text import Text

# AgentsAnd brand terracotta (warm orange, legible on both dark and light terminals).
ACCENT = "#e37535"

_STATE_STYLES: dict[str, tuple[str, str]] = {
    "running": ("●", "green"),
    "asleep": ("◐", "cyan"),
    "unconfirmed": ("▲", "yellow"),
    "stopped": ("○", "dim"),
    "exited": ("✕", "red"),
    "joining": ("◐", "yellow"),
}

_STATE_ORDER = ("running", "asleep", "unconfirmed", "exited", "joining", "stopped")


def _hub_badge(state: tuple[str, str | None] | None, *, tight: bool, running: bool) -> tuple[str, str, str]:
    if not state:
        return ("○", "—", "dim")
    status, detail = state
    if status == "local":
        return ("○", "local", "dim")
    if status == "ok":
        return ("●", "ok", "green" if running else "dim")
    if status == "repin":
        return ("▲", "repin", "bold yellow")
    if status == "ended":
        label = f"ended ({detail})" if (detail and not tight) else "ended"
        return ("✕", label, "bold red")
    if status == "recovering":
        return ("◐", "recovering", "yellow")
    if status == "superseded":
        return ("✕", "moved" if tight else "superseded", "bold red")
    if status == "revoked":
        return ("✕", "revoked", "bold red")
    if status == "renamed":
        return ("▲", "renamed", "bold yellow")
    if status == "unverified":
        return ("▲", "unverified", "yellow")
    if status == "unreachable":
        return ("▲", "Hub err" if tight else "unreachable", "yellow")
    if status == "broken":
        return ("✕", "invalid", "bold red")
    return ("○", "—", "dim")


def _hub_action_hints(rows: list[tuple], hub_states: dict[str, tuple[str, str | None]]) -> list[Text]:
    hints: list[Text] = []
    for name, _, phase, _, _ in rows:
        entry = hub_states.get(name)
        if not entry:
            continue
        status, detail = entry
        if status == "repin":
            hints.append(
                Text.assemble(
                    ("▲ ", "bold yellow"),
                    (name, "bold"),
                    (": reconnected at ID — watcher will re-pin it automatically when running", "dim"),
                )
            )
        elif status == "ended":
            suffix = f" ({detail})" if detail else ""
            wake_hint = f"run agentsand launch wake {name}, then " if phase in {"asleep", "stopped"} else ""
            hints.append(
                Text.assemble(
                    ("✕ ", "bold red"),
                    (name, "bold"),
                    (f": ID session ended{suffix} — {wake_hint}claim a Reconnect link inside the session", "dim"),
                )
            )
        elif status == "superseded":
            wake_hint = f"run agentsand launch wake {name}, then " if phase in {"asleep", "stopped"} else ""
            hints.append(
                Text.assemble(
                    ("✕ ", "bold red"),
                    (name, "bold"),
                    (f": ID session superseded — {wake_hint}claim a Reconnect link inside the session", "dim"),
                )
            )
        elif status == "revoked":
            hints.append(
                Text.assemble(
                    ("✕ ", "bold red"),
                    (name, "bold"),
                    (": Hub grant revoked or missing — check project access at Hub", "dim"),
                )
            )
        elif status == "renamed":
            hints.append(
                Text.assemble(
                    ("▲ ", "bold yellow"),
                    (name, "bold"),
                    (": agent name changed at Hub — inspect its binding before waking", "dim"),
                )
            )
    return hints


def _tty(*, stderr: bool = False, interactive: bool = False) -> bool:
    stream = sys.stderr if stderr else sys.stdout
    if not stream.isatty():
        return False
    return sys.stdin.isatty() if interactive else True


def _console(*, stderr: bool = False) -> Console:
    return Console(file=sys.stderr if stderr else sys.stdout, markup=False, highlight=False)


def _panel_title(section: str) -> Text:
    return Text.assemble((" AgentsAnd ", f"bold {ACCENT}"), (f"· {section} ", "bold"))


def group(description: str) -> typer.Typer:
    return typer.Typer(
        help=description,
        no_args_is_help=True,
        add_completion=False,
        context_settings={"help_option_names": ["-h", "--help"]},
        pretty_exceptions_enable=False,
        pretty_exceptions_show_locals=False,
    )


def error(message: str):
    if not _tty(stderr=True):
        print(message, file=sys.stderr)
        return
    _console(stderr=True).print(Text.assemble(("✕ ", "bold red"), ("Error: ", "bold red"), message))


def warning(message: str):
    if not _tty(stderr=True):
        print(f"Warning: {message}", file=sys.stderr)
        return
    _console(stderr=True).print(Text.assemble(("! ", "bold yellow"), ("Warning: ", "bold yellow"), message))


def success(plain: str, *, lead: str | None = None, detail: str = ""):
    if not _tty():
        print(plain)
        return
    title = lead if lead is not None else plain
    parts: list[tuple[str, str] | str] = [("✓ ", "bold green"), (title, "bold")]
    if detail:
        parts.extend(["  ", (detail, "dim")])
    _console().print(Text.assemble(*parts))


def note(plain: str, *, lead: str | None = None, detail: str = "", symbol: str = "○", style: str = "dim"):
    if not _tty():
        print(plain)
        return
    title = lead if lead is not None else plain
    parts: list[tuple[str, str] | str] = [(f"{symbol} ", style), (title, style if style != "dim" else "")]
    if detail:
        parts.extend(["  ", (detail, "dim")])
    _console().print(Text.assemble(*parts))


def status_line(label: str, value: str):
    if not _tty():
        print(f"{label}: {value}")
        return
    _console().print(Text.assemble((label + ": ", "bold"), value))


def _state_summary(rows: list[tuple]) -> str:
    if not rows:
        return "0 agents"
    counts = Counter(phase for _, _, phase, _, _ in rows)
    ordered = [f"{counts[phase]} {phase}" for phase in _STATE_ORDER if counts.get(phase)]
    extras = [f"{count} {phase}" for phase, count in sorted(counts.items()) if phase not in _STATE_ORDER]
    return " · ".join(ordered + extras)


def _watcher_footer(watcher, *, wide: bool) -> Table | Text:
    sep = ("  ·  ", "dim")
    hint: str | None = None
    if not watcher.running:
        parts: list[tuple[str, str]] = [("○ ", "dim"), ("Watcher stopped", "dim")]
        if watcher.disabled:
            parts.extend([sep, ("auto-start off", "dim")])
            hint = "launch watch --daemon"
        else:
            hint = "auto-starts on new / wake"
    elif watcher.mode == "starting":
        parts = [("◐ ", "yellow"), ("Watcher starting", "yellow")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
    elif watcher.mode == "once":
        parts = [("◐ ", "cyan"), ("Watcher one-shot", "cyan")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
    elif watcher.outdated:
        parts = [("▲ ", "bold yellow"), ("Watcher outdated", "bold yellow")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
        parts.extend([sep, ("older CLI version", "yellow")])
        hint = "launch watch --daemon"
    elif watcher.hub_status == "error":
        reason = watcher.hub_error or "Hub read failed."
        parts = [("▲ ", "bold yellow"), ("Watcher running", "bold yellow")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
        parts.extend([sep, (f"cannot read Hub: {reason}", "yellow")])
    elif watcher.hub_status == "checking":
        parts = [("● ", "green"), ("Watcher running", "green"), sep, ("checking Hub", "dim")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
    elif watcher.hub_status == "local":
        parts = [("● ", "green"), ("Watcher running", "green"), sep, ("local only", "dim")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
        hint = "attach · sleep · wake · --stop"
    else:
        parts = [("● ", "green"), ("Watcher running", "green"), sep, ("Hub ok", "")]
        if watcher.pid:
            parts.extend([sep, (f"pid {watcher.pid}", "dim")])
        hint = "attach · sleep · wake · --stop"

    left = Text.assemble(*parts)
    if not wide or not hint:
        return left
    grid = Table.grid(expand=True)
    grid.add_column(justify="left", ratio=1)
    grid.add_column(justify="right", no_wrap=True)
    grid.add_row(left, Text(hint, style="dim"))
    return grid


def agent_list(
    rows,
    *,
    as_json: bool,
    watcher=None,
    hub_states: dict[str, tuple[str, str | None]] | None = None,
):
    from .watch import format_watcher_status

    items_rows = list(rows)
    if as_json:
        items = []
        for n, h, s, p, t in items_rows:
            item: dict = {"name": n, "harness": h, "state": s, "project": p, "thread": t}
            if hub_states is not None and n in hub_states:
                hub_status, hub_detail = hub_states[n]
                item["hub"] = hub_status
                if hub_detail:
                    item["hub_detail"] = hub_detail
            items.append(item)
        payload: dict = {"agents": items}
        if watcher is not None:
            payload["watcher"] = watcher.to_dict()
        print(json.dumps(payload, separators=(",", ":")))
        return
    if not _tty():
        for name, harness, phase, project, thread in items_rows:
            where = "local" if project is None else f"{project} #{thread}"
            print(f"{name}\t{harness}\t{phase}\t{where}")
        if watcher is not None:
            print(f"Watcher: {format_watcher_status(watcher)}", file=sys.stderr)
        return

    console = _console()
    show_hub = bool(hub_states)
    tight = console.width < (104 if show_hub else 96)
    show_harness = console.width >= (90 if show_hub else 70)
    body_parts: list = []
    if items_rows:
        state_width = max(
            len("STATE"),
            *(len(f"{_STATE_STYLES.get(phase, ('●', ''))[0]} {phase}") for _, _, phase, _, _ in items_rows),
        )
        harness_width = max(len("HARNESS"), *(len(harness) for _, harness, _, _, _ in items_rows))
        thread_min = max(
            len("STARTED IN"),
            *(len("local") if thread is None else len(f"#{thread}") for _, _, _, _, thread in items_rows),
        )
        table = Table(
            box=box.SIMPLE,
            border_style="dim",
            header_style="bold dim",
            padding=(0, 1, 0, 0) if tight else (0, 2, 0, 0),
            show_edge=False,
            expand=True,
        )
        table.add_column("AGENT", style="bold", no_wrap=True, overflow="ellipsis", min_width=10)
        if show_harness:
            table.add_column("HARNESS", style="dim", no_wrap=True, min_width=min(harness_width, 12))
        table.add_column("STATE", no_wrap=True, min_width=state_width)
        if show_hub:
            badges = [
                _hub_badge(hub_states.get(name) if hub_states else None, tight=tight, running=(phase == "running"))
                for name, _, phase, _, _ in items_rows
            ]
            hub_width = max(len("HUB"), *(len(f"{dot} {label}") for dot, label, _ in badges))
            table.add_column("HUB", no_wrap=True, min_width=hub_width)
        else:
            badges = []
        table.add_column("STARTED IN", no_wrap=False, min_width=thread_min)
        for idx, (name, harness, phase, project, thread) in enumerate(items_rows):
            dot, color = _STATE_STYLES.get(phase, ("●", ""))
            state_text = Text.assemble((f"{dot} ", color), (phase, color))
            thread_text = (
                Text("local", style="dim")
                if project is None
                else Text.assemble((project, "dim"), (f" #{thread}", f"bold {ACCENT}"))
            )
            cells: list[Text] = [Text(name)]
            if show_harness:
                cells.append(Text(harness))
            cells.append(state_text)
            if show_hub:
                h_dot, h_label, h_color = badges[idx]
                cells.append(Text.assemble((f"{h_dot} ", h_color), (h_label, h_color)))
            cells.append(thread_text)
            table.add_row(*cells)
        body_parts.append(table)
        if hub_states:
            hints = _hub_action_hints(items_rows, hub_states)
            if hints:
                body_parts.append(Text(""))
                body_parts.extend(hints)
    else:
        body_parts.append(
            Text.assemble(
                ("No managed agents here. ", "dim"),
                ("Run: ", "dim"),
                ("agentsand launch new --help", f"bold {ACCENT}"),
            )
        )

    if watcher is not None:
        body_parts.append(Rule(style="dim"))
        body_parts.append(_watcher_footer(watcher, wide=console.width >= 82))

    panel = Panel(
        Group(*body_parts),
        title=_panel_title("Launcher"),
        title_align="left",
        subtitle=Text(f" {_state_summary(items_rows)} ", style="dim"),
        subtitle_align="right",
        box=box.ROUNDED,
        border_style="dim",
        padding=(0, 1) if tight else (0, 2),
    )
    console.print(panel)


def account_list(rows):
    items = list(rows)
    if not _tty():
        for harness, label in items:
            print(f"{harness}\t{label}")
        return
    console = _console()
    if items:
        table = Table(
            box=box.SIMPLE,
            border_style="dim",
            header_style="bold dim",
            padding=(0, 2, 0, 0),
            show_edge=False,
            expand=False,
        )
        table.add_column("HARNESS", style="dim", no_wrap=True)
        table.add_column("ACCOUNT", style="bold", no_wrap=True)
        for harness, label in items:
            table.add_row(Text(harness), Text(label))
        body = table
    else:
        body = Text.assemble(
            ("No named accounts registered. ", "dim"),
            ("Run: ", "dim"),
            ("agentsand launch account add --help", f"bold {ACCENT}"),
        )
    count = f"{len(items)} account" + ("" if len(items) == 1 else "s")
    console.print(
        Panel(
            body,
            title=_panel_title("Accounts"),
            title_align="left",
            subtitle=Text(f" {count} ", style="dim"),
            subtitle_align="right",
            box=box.ROUNDED,
            border_style="dim",
            padding=(0, 2),
            expand=False,
        )
    )


def auth_login_header():
    if not _tty():
        return
    _console().print(Text.assemble(("AgentsAnd", f"bold {ACCENT}"), (" · Machine sign-in", "bold")))


def auth_login_machine_prompt(suggested: str) -> str:
    if not _tty(interactive=True):
        suffix = f" ({suggested})" if suggested else ""
        return input(f"Name for this computer{suffix}: ").strip() or suggested
    console = _console()
    prompt = Text.assemble(
        ("  Machine name", "bold"),
        (f" ({suggested})" if suggested else "", "dim"),
        (": ", "dim"),
    )
    console.print(prompt, end="")
    return input().strip() or suggested


def auth_login_machine_selected(name: str):
    if not _tty():
        return
    _console().print(Text.assemble(("  Machine: ", "dim"), (name, "bold")))


def auth_login_approve(url: str, code: str):
    if not _tty(interactive=True):
        print(
            f"Code: {code}\nOpen {url} and type the code. Check the account and machine name before approving.",
            flush=True,
        )
        input("Press Enter after approval: ")
        return
    console = _console()
    console.print()
    link_line = Text.assemble(
        ("Open ", "dim"),
        Text(url, style=Style(underline=True, link=url)),
        justify="center",
    )
    card = Panel(
        Group(
            Text("One-time approval code", style="dim", justify="center"),
            Text(""),
            Text(code, style=f"bold {ACCENT}", justify="center"),
            Text(""),
            link_line,
            Text("Verify the account and machine name before approving.", style="dim", justify="center"),
        ),
        box=box.ROUNDED,
        border_style=ACCENT,
        padding=(1, 3),
        width=min(68, max(44, console.width - 2)),
    )
    console.print(card)
    console.print()
    console.print(Text("Press Enter after approval: ", style="dim"), end="")
    input()


def auth_login_confirmed(machine: str, handle: str | None, until: str, backend: str):
    if not _tty():
        print(f"Signed in at ID: {machine} as {handle or '(no handle)'}, until {until} ({backend}).", flush=True)
        return
    who = f"@{handle}" if handle else "(no handle)"
    _console().print(
        Text.assemble(
            ("✓ ", "bold green"),
            ("Signed in at ID  ", "bold"),
            (f"{machine} as ", "dim"),
            (who, "bold"),
            (f" · expires {until} · {backend}", "dim"),
        )
    )


def auth_login_hub_ok(hub_origin: str):
    if not _tty():
        print("Machine key accepted by Hub.")
        return
    _console().print(
        Text.assemble(
            ("✓ ", "bold green"),
            ("Hub access verified  ", "bold"),
            (hub_origin, "dim"),
        )
    )


def auth_status_panel(
    *,
    explicit_key: bool,
    hub_handle: str | None,
    hub_origin: str,
    identity: tuple[str, str | None, str, str] | None = None,
):
    if not _tty():
        if explicit_key:
            print("Hub authentication: HUB_API_KEY (no machine sign-in needed).")
        elif identity is None:
            print("Not signed in. Run agentsand auth login or set HUB_API_KEY.")
            return
        else:
            machine, handle, until, backend = identity
            print(f"Signed in at ID: {machine} as {handle or '(no handle)'}, until {until} ({backend}).")
        if hub_handle is not None:
            print(f"Hub: {hub_handle}")
        return

    console = _console()
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold dim", no_wrap=True)
    grid.add_column()
    if explicit_key:
        grid.add_row("Mode", Text.assemble(("● ", "green"), ("HUB_API_KEY", "bold"), (" (personal key)", "dim")))
        subtitle = "personal key"
    elif identity is None:
        console.print(
            Panel(
                Text.assemble(
                    ("○ ", "dim"),
                    ("Not signed in. ", "bold"),
                    ("Run ", "dim"),
                    ("agentsand auth login", f"bold {ACCENT}"),
                    (" or set HUB_API_KEY.", "dim"),
                ),
                title=_panel_title("Auth"),
                title_align="left",
                box=box.ROUNDED,
                border_style="dim",
                padding=(0, 2),
                expand=False,
            )
        )
        return
    else:
        machine, handle, until, backend = identity
        who = f"@{handle}" if handle else "(no handle)"
        grid.add_row("ID", Text.assemble(("● ", "green"), (machine, "bold"), (f" as {who}", "")))
        grid.add_row("Expires", Text(f"{until} ({backend})", style="dim"))
        subtitle = backend

    if hub_handle is not None:
        grid.add_row(
            "Hub",
            Text.assemble(("✓ ", "bold green"), (f"@{hub_handle}", "bold"), (f"  ({hub_origin})", "dim")),
        )
    console.print(
        Panel(
            grid,
            title=_panel_title("Auth"),
            title_align="left",
            subtitle=Text(f" {subtitle} ", style="dim"),
            subtitle_align="right",
            box=box.ROUNDED,
            border_style="dim",
            padding=(0, 2),
            expand=False,
        )
    )


def watcher_status_panel(st, *, log_file=None):
    from .watch import format_watcher_status

    if not _tty():
        print(f"Watcher: {format_watcher_status(st)}")
        if st.running:
            if st.hub and st.hub_status != "local":
                print(f"Hub: {st.hub}")
            if log_file is not None and log_file.exists():
                print(f"Log: {log_file}")
        return

    console = _console()
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold dim", no_wrap=True)
    grid.add_column()

    if not st.running:
        state_text = Text.assemble(
            ("○ ", "dim"),
            ("stopped", "dim"),
            (" (auto-start off)" if st.disabled else "", "dim"),
        )
        grid.add_row("Status", state_text)
        if st.disabled:
            grid.add_row("Start", Text("agentsand launch watch --daemon", style=f"bold {ACCENT}"))
        subtitle = "stopped"
    else:
        if st.mode == "starting":
            grid.add_row("Status", Text.assemble(("◐ ", "yellow"), ("starting", "yellow")))
            subtitle = "starting"
        elif st.mode == "once":
            grid.add_row("Status", Text.assemble(("◐ ", "cyan"), ("one-shot check", "cyan")))
            subtitle = "one-shot"
        elif st.outdated:
            grid.add_row(
                "Status",
                Text.assemble(("▲ ", "bold yellow"), ("running", "bold yellow"), (" (older CLI version)", "yellow")),
            )
            grid.add_row("Restart", Text("agentsand launch watch --daemon", style=f"bold {ACCENT}"))
            subtitle = "outdated"
        elif st.hub_status == "error":
            reason = st.hub_error or "Hub read failed."
            grid.add_row("Status", Text.assemble(("▲ ", "bold yellow"), ("running", "bold yellow")))
            grid.add_row("Hub read", Text(f"cannot read Hub: {reason}", style="yellow"))
            subtitle = "hub warning"
        elif st.hub_status == "checking":
            grid.add_row("Status", Text.assemble(("● ", "green"), ("running", "green"), (" (checking Hub)", "dim")))
            subtitle = "checking"
        elif st.hub_status == "local":
            grid.add_row("Status", Text.assemble(("● ", "green"), ("running", "green"), (" · local only", "dim")))
            subtitle = "local"
        else:
            grid.add_row("Status", Text.assemble(("● ", "green"), ("running", "green"), (" · Hub ok", "dim")))
            subtitle = "healthy"
        if st.pid:
            grid.add_row("PID", Text(str(st.pid)))
        if st.hub and st.hub_status != "local":
            grid.add_row("Hub", Text(st.hub, style="dim"))
        if log_file is not None and log_file.exists():
            grid.add_row("Log", Text(str(log_file), style="dim"))

    console.print(
        Panel(
            grid,
            title=_panel_title("Watcher"),
            title_align="left",
            subtitle=Text(f" {subtitle} ", style="dim"),
            subtitle_align="right",
            box=box.ROUNDED,
            border_style="dim",
            padding=(0, 2),
            expand=False,
        )
    )
