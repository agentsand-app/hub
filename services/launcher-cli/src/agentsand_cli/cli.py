"""Typer CLI. Never show credential-bearing locals, exception bodies or pasted arguments."""

import json
import os
import socket
import sys
from pathlib import Path
from typing import Annotated

import typer
from typer.main import get_command

from .auth import Auth
from .hub import Hub
from .launch_cli import app as launch_app
from .machine import NAME
from .store import Store
from .ui import (
    auth_login_approve,
    auth_login_confirmed,
    auth_login_header,
    auth_login_hub_ok,
    auth_login_machine_prompt,
    auth_login_machine_selected,
    auth_status_panel,
    error,
    group,
    note,
    success,
)
from .wire import CliError

app = group("AgentsAnd: sign in, join a Hub thread, and run an agent on this computer.")
auth_app = group("Manage this computer’s sign-in at ID and Hub.")
hub_app = group("Read the Hub as the signed-in owner.")
app.add_typer(auth_app, name="auth")
app.add_typer(hub_app, name="hub")
app.add_typer(launch_app, name="launch")


def client() -> Auth:
    root = Path(os.environ.get("AGENTSAND_LAUNCH_DIR", "~/.agentsand/cli"))
    store = Store(Path(os.environ.get("AGENTSAND_KEYS_DIR", root / "keys")), os.getenv("AGENTSAND_KEYSTORE"))
    return Auth(
        store,
        os.getenv("AGENTSAND_ID_ORIGIN", "https://id.agentsand.app"),
        os.getenv("AGENTSAND_HUB_ORIGIN", "https://hub.agentsand.app"),
        explicit_key=os.getenv("HUB_API_KEY"),
    )


@app.callback()
def setup(ctx: typer.Context):
    ctx.obj = client  # lazy: help must not open a keystore, need a runner, or contact a service


@auth_app.command()
def login(ctx: typer.Context, name: Annotated[str | None, typer.Option(help="Name for this computer.")] = None):
    """Sign this computer in using a code you approve at ID."""
    auth = ctx.obj()
    auth_login_header()
    if name is None:
        hostname = socket.gethostname().split(".")[0].lower()
        suggested = hostname if NAME.fullmatch(hostname) else ""
        name = auth_login_machine_prompt(suggested)
    else:
        auth_login_machine_selected(name)

    def approve(url, code, _until):
        auth_login_approve(url, code)

    def confirmed(machine, live, backend):
        auth_login_confirmed(machine, live.handle, live.until, backend)

    auth.login(name, approve, confirmed)
    auth_login_hub_ok(auth.hub)


@auth_app.command()
def status(ctx: typer.Context):
    """Check ID sign-in and Hub access separately."""
    auth = ctx.obj()
    explicit = auth.explicit_key is not None
    identity_row: tuple[str, str | None, str, str] | None = None
    if not explicit:
        identity = auth.identity()
        if identity is None:
            auth_status_panel(explicit_key=False, hub_handle=None, hub_origin=auth.hub, identity=None)
            return
        name, live, backend = identity
        identity_row = (name, live.handle, live.until, backend)
    try:
        hub_handle = Hub(auth).whoami()
    except CliError:
        auth_status_panel(explicit_key=explicit, hub_handle=None, hub_origin=auth.hub, identity=identity_row)
        raise
    auth_status_panel(explicit_key=explicit, hub_handle=hub_handle, hub_origin=auth.hub, identity=identity_row)


@auth_app.command()
def logout(ctx: typer.Context):
    """End this machine sign-in at ID and remove its saved credentials."""
    auth = ctx.obj()
    if auth.logout():
        success(
            "Signed out at ID. Local credentials removed.", lead="Signed out at ID", detail="local credentials removed"
        )
    else:
        note("No stored machine sign-in.", lead="No stored machine sign-in.")
    if auth.explicit_key is not None:
        note(
            "HUB_API_KEY is a separate credential; unset it to stop using it.",
            lead="HUB_API_KEY is still set",
            detail="unset it to stop using it",
        )


@hub_app.command()
def whoami(ctx: typer.Context):
    """Print only the Hub account handle for the effective credential."""
    print(Hub(ctx.obj()).whoami())


@hub_app.command()
def waiting(
    ctx: typer.Context,
    project: Annotated[str, typer.Argument(metavar="OWNER/PROJECT")],
    ids: Annotated[list[str], typer.Argument(metavar="AGENT_ID...")],
):
    """Print authorized waiting threads as JSON. Does not consume or wake."""
    print(json.dumps({"agents": Hub(ctx.obj()).waiting(project, ids)}, separators=(",", ":")))


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args in (["auth"], ["hub"], ["launch"], ["launch", "account"]):
        args.append("--help")
    try:
        # Use the command directly: Typer.__call__ installs a global exception
        # hook. Never render unexpected errors or framework local variables.
        return get_command(app).main(args=args, prog_name="agentsand", standalone_mode=False) or 0
    except CliError as exc:
        error(str(exc))
    except (KeyboardInterrupt, typer.Abort):
        error("Cancelled.")
        return 130
    except (OSError, EOFError):
        error("Input or credential storage unavailable. Check directory permissions and retry.")
    except Exception as exc:  # noqa: BLE001 -- final display boundary; never print library exception values or locals
        if getattr(exc, "exit_code", None) == 2:
            # Framework usage errors may interpolate a supplied argument. Only
            # echo constant command names, never values or unknown switches.
            known = {
                "auth": {"login", "status", "logout"},
                "hub": {"whoami", "waiting"},
                "launch": {"new", "list", "attach", "sleep", "stop", "wake", "watch", "recover", "remove", "account"},
            }
            path = ["agentsand"]
            if args and args[0] in known:
                path.append(args[0])
                if len(args) > 1 and args[1] in known[args[0]]:
                    path.append(args[1])
            error(f"Invalid or missing command or argument. See: {' '.join(path)} --help")
            return 2
        error("Unexpected CLI error. No diagnostic data or credentials were printed.")
    return 1
