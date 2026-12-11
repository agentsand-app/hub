"""Typed commands for managed agents; the runner and watcher are UI-independent."""

import json
import os
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from .connector import join_new
from .hub import Hub
from .launch import Manager
from .managed import Registry
from .places import PlaceReporter
from .profiles import Profiles
from .runner import Settings, TmuxRunner
from .ui import account_list, agent_list, group, note, success, warning, watcher_status_panel
from .watch import (
    Watcher,
    WatcherStatus,
    ensure_watcher,
    stop_watcher,
    upgrade_outdated_watcher,
    watch_log_path,
    watcher_status,
)
from .wire import CliError

app = group("Start, inspect, sleep and wake sessions created by this launcher.")
accounts = group("Name harness account environments (env vars or private env file). Values load inside the pane.")
app.add_typer(accounts, name="account")


class Role(StrEnum):
    read = "read"
    write = "write"


class Harness(StrEnum):
    claude = "claude-code"
    pi = "pi"
    antigravity = "antigravity"
    codex = "codex"


def launch_registry() -> Registry:
    return Registry(Path(os.getenv("AGENTSAND_LAUNCH_DIR", "~/.agentsand/cli")))


def configured(ctx: typer.Context):
    hub = Hub(ctx.obj())
    registry = launch_registry()
    return registry, hub, Settings.load(registry, hub.auth.store.root)


def _report_background_watcher(started: bool, st: WatcherStatus, *, expected_hub: str | None = None) -> None:
    if not st.running:
        if st.disabled:
            note(
                "Watcher is stopped (auto-start off; run 'agentsand launch watch --daemon' to start).",
                lead="Watcher stopped",
                detail="auto-start off · run 'agentsand launch watch --daemon' to start",
            )
            return
        note(
            "Watcher starting in the background. Check: agentsand launch watch --status",
            lead="Watcher starting in the background",
            detail="agentsand launch watch --status",
            symbol="◐",
            style="yellow",
        )
        return
    if st.mode == "starting":
        pid_part = f" (pid {st.pid})" if st.pid else ""
        note(
            f"Watcher starting in the background{pid_part}. Check: agentsand launch watch --status",
            lead=f"Watcher starting{pid_part}",
            detail="agentsand launch watch --status",
            symbol="◐",
            style="yellow",
        )
        return
    pid_part = f" (pid {st.pid})" if st.pid else ""
    if st.outdated:
        warning(
            f"watcher is running{pid_part} from an older CLI version; run 'agentsand launch watch --daemon' to restart it."
        )
        return
    if expected_hub and st.hub and st.hub != expected_hub:
        warning(f"watcher is running{pid_part} for {st.hub}, not {expected_hub}.")
        return
    if st.hub_status == "error":
        reason = st.hub_error or "Hub read failed."
        verb = "started" if started else "is running"
        warning(
            f"watcher {verb}{pid_part}, but cannot read Hub: {reason} "
            "Affected agents will not sleep or wake until Hub access works."
        )
        return
    if st.hub_status == "checking" or (st.hub_status == "local" and expected_hub is not None):
        verb = "started" if started else "running"
        note(
            f"Watcher {verb}{pid_part} (checking Hub).",
            lead=f"Watcher {verb}",
            detail=f"checking Hub{f' · pid {st.pid}' if st.pid else ''}",
            symbol="●",
            style="green",
        )
        return
    if st.hub_status == "local":
        verb = "started" if started else "running"
        note(
            f"Watcher {verb}{pid_part} (local only).",
            lead=f"Watcher {verb}",
            detail=f"local only{f' · pid {st.pid}' if st.pid else ''}",
            symbol="●",
            style="green",
        )
        return
    verb = "started" if started else "running"
    note(
        f"Watcher {verb}{pid_part}.",
        lead=f"Watcher {verb}",
        detail=f"Hub ok{f' · pid {st.pid}' if st.pid else ''}",
        symbol="●",
        style="green",
    )


def _ensure_background_watcher(registry: Registry, *, recover: bool, expected_hub: str | None = None) -> None:
    try:
        started, st = ensure_watcher(registry, recover=recover, respect_disabled=True)
    except (CliError, OSError) as exc:
        detail = str(exc) if isinstance(exc, CliError) else "Could not start the background watcher."
        warning(detail)
        return
    _report_background_watcher(started, st, expected_hub=expected_hub)


def local(ctx: typer.Context):
    registry, hub, settings = configured(ctx)
    runner = TmuxRunner(registry, settings)
    reporter = PlaceReporter(registry, hub.auth, lambda line: print(line, file=sys.stderr))
    return (
        Manager(
            registry,
            runner,
            settings.cap,
            report_places=reporter.send,
            wake_cooldown_seconds=settings.wake_cooldown_seconds,
        ),
        hub,
        settings,
    )


def local_profiles(ctx: typer.Context) -> Profiles:
    registry, hub, settings = configured(ctx)
    return Profiles(registry, settings.root, hub.auth.store.root)


@accounts.command("add")
def add_account(
    ctx: typer.Context,
    harness: Harness,
    label: str,
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            help="Environment variable as KEY=VALUE, or KEY to read from the current shell (safer for secrets). Repeatable.",
        ),
    ] = None,
    env_file: Annotated[
        str | None,
        typer.Option(
            "--env-file",
            help="Existing private (0600) KEY=VALUE file. Loaded inside the pane, never passed on argv.",
        ),
    ] = None,
):
    """Register a named harness environment via --env and/or --env-file."""
    inline: dict[str, str] = {}
    for item in env or ():
        if "=" in item:
            key, value = item.split("=", 1)
        else:
            key = item
            if key not in os.environ:
                raise CliError("Environment variable is not set in the current shell.")
            value = os.environ[key]
        inline[key] = value
    local_profiles(ctx).add(harness.value, label, env=inline or None, env_file=env_file)
    print("Account environment registered. Values load inside the pane, never on argv.")


@accounts.command("list")
def list_accounts(ctx: typer.Context):
    """List registered harness and account labels (no values or file contents)."""
    account_list(local_profiles(ctx).labels())


@accounts.command("show")
def show_account(ctx: typer.Context, name: str):
    """Show the account label pinned to a managed agent."""
    registry, _, _ = configured(ctx)
    print(registry.get(name).spec.account)


@accounts.command("remove")
def remove_account(ctx: typer.Context, harness: Harness, label: str):
    """Remove an unused account label, leaving any external env file alone."""
    local_profiles(ctx).remove(harness.value, label)
    print("Unused account label removed. Any external environment file was left alone.")


@app.command()
def new(
    ctx: typer.Context,
    name: str,
    directory: Annotated[str, typer.Option("--dir", help="Existing trusted work directory.")],
    project: Annotated[
        str | None,
        typer.Option(help="Project as owner/slug (omit with --thread for a standalone local session)."),
    ] = None,
    thread: Annotated[
        int | None,
        typer.Option(min=1, max=2147483647, help="First thread to join (omit with --project for standalone mode)."),
    ] = None,
    role: Annotated[Role | None, typer.Option(help="Access in the new grant (Hub sessions only).")] = None,
    harness: Annotated[Harness, typer.Option(help="Installed local harness.")] = Harness.claude,
    model: Annotated[str | None, typer.Option(help="Optional harness model name.")] = None,
    account: Annotated[str, typer.Option(help="Local model login profile; kept on wake.")] = "default",
):
    """Start a fresh native session in tmux, optionally joining an AgentsAnd Hub thread."""
    if (project is None) != (thread is None):
        raise CliError(
            "Pass both --project and --thread to join a Hub thread, or omit both for a standalone local session."
        )
    standalone = project is None and thread is None
    if standalone and role is not None:
        raise CliError("--role requires --project and --thread.")
    role_value = None if standalone else (Role.write.value if role is None else role.value)
    manager, hub, settings = local(ctx)
    if standalone:
        try:
            upgrade_outdated_watcher(manager.registry, recover=settings.recover_on_start)
        except (CliError, OSError) as exc:
            detail = str(exc) if isinstance(exc, CliError) else "Could not upgrade the older background watcher."
            warning(detail)
    row = manager.new(
        None if standalone else hub,
        None if standalone else join_new,
        name=name,
        harness=harness.value,
        project=project,
        thread=thread,
        role=role_value,
        directory=settings.directory(directory),
        model=model,
        account=account,
    )
    if getattr(row.spec, "project", None) is None:
        success(
            f"{row.spec.name} started (standalone). tmux session started. Attach: agentsand launch attach {row.spec.name}",
            lead=f"{row.spec.name} started (standalone)",
            detail=f"attach: agentsand launch attach {row.spec.name}",
        )
        _ensure_background_watcher(manager.registry, recover=settings.recover_on_start, expected_hub=None)
    else:
        success(
            f"{row.spec.name} joined {row.spec.project} #{row.spec.thread}. tmux session started. Attach: agentsand launch attach {row.spec.name}",
            lead=f"{row.spec.name} joined {row.spec.project} #{row.spec.thread}",
            detail=f"attach: agentsand launch attach {row.spec.name}",
        )
        _ensure_background_watcher(manager.registry, recover=settings.recover_on_start, expected_hub=hub.auth.hub)


@app.command("list")
def list_agents(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Output plain JSON.")] = False,
    check: Annotated[
        bool,
        typer.Option("--check", help="Run a live read-only AgentsAnd ID and Hub connection check now."),
    ] = False,
):
    """Show agent, harness, state, Hub connection, starting thread and watcher status; piping preserves tab-separated rows."""
    manager, hub, _ = local(ctx)
    st = watcher_status(manager.registry)
    hub_states = (
        manager.hub_states(watcher_agents=st.agents if st.running else None, hub=hub, live=check)
        if callable(getattr(manager, "hub_states", None))
        else None
    )
    agent_list(manager.list(), as_json=as_json, watcher=st, hub_states=hub_states)


@app.command()
def attach(
    ctx: typer.Context,
    name: str,
    wake_first: Annotated[
        bool,
        typer.Option("--wake", "-w", help="Wake an asleep or stopped session before attaching."),
    ] = False,
):
    """Attach to the private tmux session. Detach with Ctrl-b, then d."""
    manager, hub, settings = local(ctx)
    row = manager.registry.get(name)
    if wake_first and not manager.runner.running(row.spec):
        row = manager.wake(name)
        is_standalone = getattr(row.spec, "standalone", False) is True
        _ensure_background_watcher(
            manager.registry,
            recover=settings.recover_on_start,
            expected_hub=None if is_standalone else hub.auth.hub,
        )
    manager.runner.attach(row.spec)


@app.command()
def watch(
    ctx: typer.Context,
    once: Annotated[bool, typer.Option("--once", help="Check once instead of running the loop.")] = False,
    recover: Annotated[
        bool,
        typer.Option(
            "--recover",
            help="Mark dead running sessions asleep on startup so waiting work wakes them.",
        ),
    ] = False,
    daemon: Annotated[
        bool,
        typer.Option("--daemon", help="Start the watcher in the background if none is running."),
    ] = False,
    status: Annotated[
        bool,
        typer.Option("--status", help="Show whether the watcher is running and its Hub read status."),
    ] = False,
    stop: Annotated[
        bool,
        typer.Option("--stop", help="Stop the running background watcher."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Output plain JSON (with --status).")] = False,
):
    """Watch managed agents: sleep idle agents and wake them for waiting work."""
    modes = sum(bool(flag) for flag in (once, daemon, status, stop))
    if modes > 1:
        raise CliError("Choose at most one of --once, --daemon, --status, or --stop.")
    if as_json and not status:
        raise CliError("--json is only supported with --status.")
    if recover and (status or stop):
        raise CliError("--recover cannot be combined with --status or --stop.")
    if status:
        registry = launch_registry()
        st = watcher_status(registry)
        if as_json:
            print(json.dumps(st.to_dict(), separators=(",", ":")))
            return
        watcher_status_panel(st, log_file=watch_log_path(registry))
        return
    if stop:
        pid = stop_watcher(launch_registry())
        if pid is None:
            note(
                "Watcher is stopped (auto-start off; run 'agentsand launch watch --daemon' to start).",
                lead="Watcher stopped",
                detail="auto-start off · run 'agentsand launch watch --daemon' to start",
            )
        elif pid == 0:
            note(
                "Pending watcher start cancelled (auto-start off; run 'agentsand launch watch --daemon' to start).",
                lead="Pending watcher start cancelled",
                detail="auto-start off · run 'agentsand launch watch --daemon' to start",
            )
        else:
            note(
                f"Watcher stopped (pid {pid}; auto-start off; run 'agentsand launch watch --daemon' to start).",
                lead=f"Watcher stopped (pid {pid})",
                detail="auto-start off · run 'agentsand launch watch --daemon' to start",
            )
        return
    if daemon:
        registry, hub, settings = configured(ctx)
        started, st = ensure_watcher(registry, recover=recover or settings.recover_on_start)
        _report_background_watcher(started, st, expected_hub=hub.auth.hub)
        return
    manager, hub, settings = local(ctx)
    Watcher(
        manager,
        hub,
        idle_minutes=settings.idle_minutes,
        poll_seconds=settings.poll_seconds,
        recover=recover or settings.recover_on_start,
        log=lambda line: print(line, flush=True),
    ).run(once=once)


@app.command()
def recover(
    ctx: typer.Context,
    name: Annotated[
        str | None,
        typer.Argument(help="Optional agent name; omit to recover all exited running agents."),
    ] = None,
):
    """Mark verified running sessions whose tmux server is gone as asleep."""
    manager, _, _ = local(ctx)
    standalone_recovered: set[str] = set()
    recovered = manager.recover(
        name,
        on_skip=lambda agent, detail: print(f"{agent}: skipped ({detail})", file=sys.stderr),
        standalone_names=standalone_recovered,
    )
    if not recovered:
        print("No exited running sessions to recover.")
        return
    for agent in recovered:
        if agent in standalone_recovered:
            print(f"{agent}: asleep (run 'agentsand launch wake {agent}' to resume).")
        else:
            print(f"{agent}: asleep (will wake when work waits).")


@app.command()
def wake(ctx: typer.Context, name: str):
    """Resume this agent's original native session."""
    manager, hub, settings = local(ctx)
    row = manager.wake(name)
    woke = row.spec.name
    is_standalone = getattr(row.spec, "standalone", False) is True
    success(f"{woke}: tmux session open.", lead=woke, detail="tmux session open")
    _ensure_background_watcher(
        manager.registry,
        recover=settings.recover_on_start,
        expected_hub=None if is_standalone else hub.auth.hub,
    )


@app.command()
def sleep(ctx: typer.Context, name: str):
    """Close an idle session (wakes automatically for Hub work, or via launch wake)."""
    manager, _, _ = local(ctx)
    row = manager.park(name, stopped=False)
    note(f"{row.spec.name}: {row.phase}.", lead=row.spec.name, detail=row.phase, symbol="◐", style="cyan")


@app.command()
def stop(ctx: typer.Context, name: str):
    """Close an idle session and keep it off until you explicitly wake it."""
    manager, _, _ = local(ctx)
    row = manager.park(name, stopped=True)
    note(f"{row.spec.name}: {row.phase}.", lead=row.spec.name, detail=row.phase, symbol="○", style="dim")


@app.command()
def remove(ctx: typer.Context, name: str):
    """Remove an inactive agent's local entry and session login folder."""
    manager, _, _ = local(ctx)
    result = manager.remove(name)
    info = result.get("unconfirmed")
    if info:
        parts = []
        if info.get("code"):
            parts.append(f"request code {info['code']}")
        if info.get("agent_id"):
            parts.append(f"agent id {info['agent_id']}")
        detail = f" ({', '.join(parts)})" if parts else ""
        print(
            f"Warning: join was never confirmed{detail}; a half-made request or agent may remain at the Hub or ID.",
            file=sys.stderr,
        )
    if result.get("standalone") is True:
        print("Removed local entry and session folder. Harness transcripts were not removed.")
    else:
        print(
            "Removed local entry and session login folder. Remote Hub/ID access and harness transcripts were not removed."
        )
