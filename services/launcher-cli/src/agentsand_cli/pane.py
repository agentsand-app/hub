"""Entry point inside one private tmux pane. No shell or stored operator keys.

Runs under `python -I -S` (stdlib only). Account environment values are loaded
from private 0600 files here rather than passed through tmux/env argv.
"""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
ACCOUNT_LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
RESERVED_ENV_EXACT = frozenset(
    {
        "HOME",
        "PATH",
        "TERM",
        "LANG",
        "LC_ALL",
        "USER",
        "LOGNAME",
        "SHELL",
        "SSH_AUTH_SOCK",
        "HUB_API_KEY",
        "TMUX",
        "TMUX_PANE",
        "TMUX_TMPDIR",
    }
)
RESERVED_ENV_PREFIXES = ("AGENT_HUB_", "AGENTSAND_", "TMUX_", "LD_", "DYLD_", "PYTHON")
MAX_ENV_VARS = 128
MAX_ENV_VALUE_BYTES = 16_384


def is_reserved_env(name: str) -> bool:
    return name in RESERVED_ENV_EXACT or name.startswith(RESERVED_ENV_PREFIXES)


def read_private_file(path: Path, limit: int = 65_536) -> bytes:
    if not path.is_absolute():
        raise ValueError("path must be absolute")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise ValueError("unsafe private file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("private file too large")
    return data


def validate_env_map(mapping: object) -> dict[str, str]:
    if not isinstance(mapping, dict) or len(mapping) > MAX_ENV_VARS:
        raise ValueError("invalid environment map")
    out: dict[str, str] = {}
    for key, val in mapping.items():
        if not isinstance(key, str) or not ENV_NAME.fullmatch(key):
            raise ValueError("invalid environment variable name")
        if is_reserved_env(key):
            raise ValueError(f"reserved environment variable: {key}")
        if not isinstance(val, str) or "\x00" in val or len(val.encode("utf-8")) > MAX_ENV_VALUE_BYTES:
            raise ValueError("invalid environment variable value")
        out[key] = val
    return out


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == "'":
            return inner
        escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner) and inner[i + 1] in escapes:
                out.append(escapes[inner[i + 1]])
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    return value


def parse_env_file(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8")
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and len(line) > 6 and line[6] in (" ", "\t"):
            line = line[6:].lstrip(" \t")
        if "=" not in line:
            raise ValueError("invalid env file line")
        key, val = line.split("=", 1)
        key = key.strip()
        if not ENV_NAME.fullmatch(key):
            raise ValueError("invalid environment variable name")
        if is_reserved_env(key):
            raise ValueError(f"reserved environment variable: {key}")
        parsed[key] = _unquote(val.strip())
    return validate_env_map(parsed)


def load_account_env(account_file: str, expected_id: str, expected_harness: str) -> dict[str, str]:
    if not ACCOUNT_ID.fullmatch(expected_id):
        raise ValueError("invalid account id")
    record = json.loads(read_private_file(Path(account_file)))
    if (
        not isinstance(record, dict)
        or not set(record) <= {"v", "id", "harness", "label", "env", "env_file"}
        or record.get("v") != 2
        or record.get("id") != expected_id
        or record.get("harness") != expected_harness
        or not isinstance(record.get("label"), str)
        or record["label"] == "default"
        or not ACCOUNT_LABEL.fullmatch(record["label"])
    ):
        raise ValueError("invalid account record")
    env_file = record.get("env_file")
    env_inline = record.get("env")
    if env_file is None and not env_inline:
        raise ValueError("account defines no environment")
    resolved: dict[str, str] = {}
    if env_file is not None:
        if not isinstance(env_file, str) or not env_file.isprintable():
            raise ValueError("invalid env_file")
        resolved.update(parse_env_file(read_private_file(Path(env_file))))
    if env_inline is not None:
        resolved.update(validate_env_map(env_inline))
    return validate_env_map(resolved)


def missing_conversation(tmux, native):
    """One narrow exception to --resume: Claude itself refused this exact id.

    A missing file, an exit status alone, a hook error, and session age are not
    proof. Read only this process's one private pane. Don't print or save it.
    """

    def query(*args):
        return subprocess.run(
            [tmux, "-L", "as-" + native, "-f", "/dev/null", *args],
            env={"TMUX_TMPDIR": "/tmp", "LC_ALL": "C"},
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2,
            check=True,
        ).stdout

    try:
        pane, pid = query("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").decode("ascii").strip().split(" ")
        if pid != str(os.getpid()) or not re.fullmatch(r"%\d+", pane):
            return False
        # Include recent scrollback: an error mentioned in ordinary conversation
        # or printed alongside another diagnostic is not a startup refusal.
        output = query("capture-pane", "-p", "-J", "-S", "-50", "-t", pane)
        return output.strip() == f"No conversation found with session ID: {native}".encode("ascii")
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return False


def run(root, directory, tmux, mode, account_file, account_id, harness, command):
    os.umask(0o077)
    os.chdir(directory)
    if not Path.cwd().is_relative_to(root):
        raise ValueError
    if account_file != "-":
        os.environ.update(load_account_env(account_file, account_id, harness))
    elif account_id != "-":
        raise ValueError
    if mode == "claude-resume" and command[1] == "--resume":
        # Inherit the TTY for the actual harness, not pipes. Forward SIGTERM/SIGHUP
        # to the child harness and wait for it to exit cleanly instead of orphaning it.
        signal.signal(signal.SIGINT, lambda *_: None)
        started = time.monotonic()
        proc: subprocess.Popen | None = None
        received_signal: int | None = None

        def _forward(signum, _frame):
            nonlocal received_signal
            received_signal = signum
            if proc is not None:
                try:
                    proc.send_signal(signum)
                except ProcessLookupError:
                    pass

        prev_term = signal.signal(signal.SIGTERM, _forward)
        prev_hup = signal.signal(signal.SIGHUP, _forward)
        try:
            if received_signal is not None:
                return 128 + received_signal
            proc = subprocess.Popen(command)
            if received_signal is not None:
                try:
                    proc.send_signal(received_signal)
                except ProcessLookupError:
                    pass
            status = proc.wait()
        finally:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGHUP, prev_hup)
        if (
            received_signal is not None
            or status != 1
            or time.monotonic() - started > 15
            or not missing_conversation(tmux, command[2])
        ):
            return status if status >= 0 else 128 - status
        command[1] = "--session-id"  # exactly once, same id, cwd, profile, permissions and saved login
    os.execv(command[0], command)


if __name__ == "__main__":
    try:
        sys.exit(run(*sys.argv[1:8], sys.argv[8:]))
    except (IndexError, OSError, ValueError, KeyError, TypeError, RecursionError):
        sys.exit("Managed harness could not start in its trusted directory.")
