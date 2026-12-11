"""Local runner boundary. A managed native session is not an arbitrary tmux target."""

import json
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from .managed import CODEX_EFFORT, CODEX_ROLLOUT, INSTANCE, NATIVE, Registry, Spec, private_dir
from .native_state import BindingCheck, NativeState
from .profiles import Profiles
from .transcript import codex_needs_initial_effort, find_transcript, transcript_missing_cleanly, transcript_stamp
from .wire import CliError, Http

INSTANCE_FORMAT = "#{pid}:#{session_created}:#{pane_id}:#{pane_pid}"
LATCH = (
    INSTANCE_FORMAT
    + "|#{session_name}|#{session_windows}:#{window_panes}:#{session_attached}:#{pane_in_mode}:#{pane_dead}:#{pane_input_off}"
)
MANUAL_QUIET_SECONDS = 60.0
MANUAL_UNFINISHED_QUIET_SECONDS = 300.0
ACP_TIMEOUT_SECONDS = 15.0
ACP_MAX_LINE_BYTES = 65_536
ACP_MAX_LINES = 64
CODEX_ALLOC_TIMEOUT_SECONDS = 15.0
CODEX_ALLOC_MAX_LINE_BYTES = 65_536
CODEX_ALLOC_MAX_LINES = 64
HARNESS_BINARIES = {"claude-code": "claude", "pi": "pi", "antigravity": "agy", "codex": "codex"}
ANTIGRAVITY_START_PROMPT = (
    "Session started by the AgentsAnd launcher. Check Agent Hub status, "
    "ensure the Hub listener is running, and handle any waiting Hub messages."
)
ANTIGRAVITY_WAKE_PROMPT = (
    "Session woken by the AgentsAnd launcher. Check Agent Hub status, "
    "ensure the Hub listener is running, and handle any waiting Hub messages."
)
CODEX_START_PROMPT = (
    "Session started by the AgentsAnd launcher. Use the $agent-hub skill to check Hub status, "
    "start the Hub watcher in the background if it is not running, and handle any waiting Hub messages."
)
CODEX_WAKE_PROMPT = (
    "Session woken by the AgentsAnd launcher. Use the $agent-hub skill to check Hub status, "
    "start the Hub watcher in the background if it is not running, and handle any waiting Hub messages."
)


def _acp_create_conversation(
    binary: Path,
    cwd: str,
    env: dict[str, str],
    *,
    timeout: float = ACP_TIMEOUT_SECONDS,
) -> str:
    """Create an empty Antigravity conversation via `agy acp` and return its UUID."""
    error_msg = (
        "Antigravity did not create a new conversation (agy acp failed or changed). Nothing was reserved or joined."
    )
    try:
        proc = subprocess.Popen(
            [str(binary), "acp"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise CliError(error_msg) from None
    deadline = time.monotonic() + timeout
    buf = bytearray()
    lines_read = 0

    def read_reply(req_id: int) -> dict:
        nonlocal lines_read
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            while b"\n" in buf:
                nl = buf.index(b"\n")
                raw = bytes(buf[:nl])
                del buf[: nl + 1]
                lines_read += 1
                if lines_read > ACP_MAX_LINES:
                    raise CliError(error_msg)
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    raise CliError(error_msg) from None
                if isinstance(obj, dict) and obj.get("id") == req_id:
                    return obj
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CliError(error_msg)
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise CliError(error_msg)
            chunk = os.read(fd, 4096)
            if not chunk:
                raise CliError(error_msg)
            buf.extend(chunk)
            if len(buf) > ACP_MAX_LINE_BYTES:
                raise CliError(error_msg)

    def send(msg: dict) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError:
            raise CliError(error_msg) from None

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            }
        )
        init = read_reply(1)
        if "error" in init or not isinstance(init.get("result"), dict):
            raise CliError(error_msg)
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": cwd, "mcpServers": []},
            }
        )
        created = read_reply(2)
        result = created.get("result")
        sid = result.get("sessionId") if isinstance(result, dict) else None
        if "error" in created or not isinstance(sid, str):
            raise CliError(error_msg)
        sid_lower = sid.lower()
        if not NATIVE.fullmatch(sid_lower):
            raise CliError(error_msg)
        return sid_lower
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass


def _codex_create_session(
    binary: Path,
    cwd: str,
    env: dict[str, str],
    *,
    home: str,
    name: str,
    model: str | None = None,
    timeout: float = CODEX_ALLOC_TIMEOUT_SECONDS,
) -> tuple[str, str | None, str | None]:
    """Create a fresh empty Codex session via `codex app-server` and return (uuid, rollout_rel, effort).

    Codex does not materialize a resumable rollout on `thread/start` alone, but
    naming the thread with `thread/name/set` persists a `session_meta`-only rollout
    with zero model calls and lets `codex resume --no-daemon --yolo` open it by ID.
    """
    error_msg = (
        "Codex did not create a new session (codex app-server failed or changed). Nothing was reserved or joined."
    )
    try:
        proc = subprocess.Popen(
            [str(binary), "-c", "check_for_update_on_startup=false", "app-server"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise CliError(error_msg) from None
    deadline = time.monotonic() + timeout
    buf = bytearray()
    lines_read = 0

    def next_message() -> dict:
        nonlocal lines_read
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            while b"\n" in buf:
                nl = buf.index(b"\n")
                raw = bytes(buf[:nl])
                del buf[: nl + 1]
                lines_read += 1
                if lines_read > CODEX_ALLOC_MAX_LINES:
                    raise CliError(error_msg)
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    raise CliError(error_msg) from None
                if isinstance(obj, dict):
                    return obj
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CliError(error_msg)
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise CliError(error_msg)
            chunk = os.read(fd, 4096)
            if not chunk:
                raise CliError(error_msg)
            buf.extend(chunk)
            if len(buf) > CODEX_ALLOC_MAX_LINE_BYTES:
                raise CliError(error_msg)

    def read_reply(req_id: int) -> dict:
        while True:
            obj = next_message()
            if "method" in obj and "id" in obj:
                # Never answer a server-initiated approval or user-input request.
                raise CliError(error_msg)
            if obj.get("id") == req_id:
                return obj

    def send(msg: dict) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError:
            raise CliError(error_msg) from None

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "agentsand-cli", "version": "0.1"}},
            }
        )
        init = read_reply(1)
        if "error" in init or not isinstance(init.get("result"), dict):
            raise CliError(error_msg)
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        start_params: dict[str, object] = {"cwd": cwd, "ephemeral": False}
        if model:
            start_params["model"] = model
        send({"jsonrpc": "2.0", "id": 2, "method": "thread/start", "params": start_params})
        created = read_reply(2)
        result = created.get("result")
        thread = result.get("thread") if isinstance(result, dict) else None
        tid = thread.get("id") if isinstance(thread, dict) else None
        if "error" in created or not isinstance(tid, str):
            raise CliError(error_msg)
        tid_lower = tid.lower()
        if not NATIVE.fullmatch(tid_lower):
            raise CliError(error_msg)

        sandbox = result.get("sandbox") if isinstance(result, dict) else None
        sandbox_type = sandbox.get("type") if isinstance(sandbox, dict) else sandbox
        if isinstance(sandbox_type, str) and sandbox_type.lower() in {"readonly", "read-only"}:
            raise CliError(
                "Codex opened this folder read-only. Trust the folder in Codex (or check sandbox_mode), then run launch new again."
            )

        rollout_rel: str | None = None
        raw_path = thread.get("path") if isinstance(thread, dict) else None
        if isinstance(raw_path, str) and raw_path:
            codex_home = Path(env["CODEX_HOME"]).expanduser() if env.get("CODEX_HOME") else Path(home) / ".codex"
            try:
                rel = Path(raw_path).resolve().relative_to(codex_home.resolve()).as_posix()
            except (OSError, ValueError):
                rel = None
            if rel and CODEX_ROLLOUT.fullmatch(rel) and rel.endswith(f"-{tid_lower}.jsonl"):
                rollout_rel = rel

        effort: str | None = None
        raw_effort = result.get("reasoningEffort") if isinstance(result, dict) else None
        if isinstance(raw_effort, str):
            candidate = raw_effort.lower()
            if CODEX_EFFORT.fullmatch(candidate):
                effort = candidate

        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "thread/name/set",
                "params": {"threadId": tid_lower, "name": name},
            }
        )
        named = read_reply(3)
        if "error" in named or not isinstance(named.get("result"), dict):
            raise CliError(error_msg)
        return tid_lower, rollout_rel, effort
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass


def existing(value, *, directory=False) -> Path:
    if not isinstance(value, str) or not value.isprintable():
        raise CliError("Expected an absolute installed path or a trusted directory.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise CliError("Use absolute paths in launcher settings.")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise CliError("A configured directory or installed program is missing.") from None
    if not (path.is_dir() if directory else path.is_file()):
        raise CliError("Configured path has the wrong type.")
    return path


@dataclass(frozen=True)
class Settings:
    root: Path
    cap: int
    path: str
    idle_minutes: int = 30
    poll_seconds: int = 15
    keys: Path | None = None
    wake_cooldown_seconds: int = 120
    recover_on_start: bool = False

    @classmethod
    def load(cls, registry: Registry, keys: Path):
        data = registry.config()
        if "claude-code" in data or "pi" in data:
            raise CliError(
                "Remove the old [claude-code]/[pi] adapter paths from runner.toml. The launcher no longer loads plugins."
            )
        if set(data) - {
            "root",
            "max_running",
            "idle_minutes",
            "poll_seconds",
            "tell_places",
            "wake_cooldown_seconds",
            "recover_on_start",
        }:
            raise CliError("Unknown runner.toml setting.")
        root = existing(data.get("root"), directory=True)
        keys = keys.expanduser().resolve()
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in (registry.root, keys)):
            raise CliError("Use disjoint agent work, launcher state and credential directories.")
        cap = data.get("max_running", 5)
        if type(cap) is not int or not 1 <= cap <= 100:
            raise CliError("max_running must be between 1 and 100.")
        # Never search a project, current directory, or a relative path for a program.
        bins = [Path(p).resolve() for p in os.get_exec_path() if p.startswith("/")]
        bins = [str(p) for p in bins if not any(p.is_relative_to(d) for d in (root, registry.root, keys))]
        idle, poll = data.get("idle_minutes", 30), data.get("poll_seconds", 15)
        if type(idle) is not int or not 1 <= idle <= 1440 or type(poll) is not int or not 5 <= poll <= 60:
            raise CliError("idle_minutes must be 1–1440 and poll_seconds 5–60.")
        cooldown = data.get("wake_cooldown_seconds", 120)
        if type(cooldown) is not int or not 0 <= cooldown <= 3600:
            raise CliError("wake_cooldown_seconds must be between 0 and 3600.")
        recover_on_start = data.get("recover_on_start", False)
        if type(recover_on_start) is not bool:
            raise CliError("recover_on_start must be true or false.")
        return cls(root, cap, os.pathsep.join(dict.fromkeys(bins)), idle, poll, keys, cooldown, recover_on_start)

    def directory(self, value: str) -> str:
        path = existing(value, directory=True)
        if not path.is_relative_to(self.root):
            raise CliError("The resolved working directory is outside the trusted root.")
        return str(path)

    def binary(self, name: str) -> Path:
        resolved = shutil.which(name, path=self.path)
        if not resolved:
            raise CliError(f"Install {name} outside the trusted work root before launching.")
        path = existing(resolved)
        if path.is_relative_to(self.root):
            raise CliError("Refusing an executable inside the managed work root.")
        return path


class Runner(Protocol):
    def profile_id(self, harness: str, label: str) -> str: ...
    def preflight(self, spec: Spec) -> None: ...
    def running(self, spec: Spec) -> bool: ...
    def confirm_binding(self, spec: Spec, agent_id: str) -> frozenset[str]: ...
    def start(self, spec: Spec, *, resume: bool) -> str: ...
    def idle(self, spec: Spec, instance: str | None) -> bytes | None: ...
    def close_idle(self, spec: Spec, instance: str | None, stamp: bytes | None = None) -> None:
        """Send graceful SIGTERM to the verified pane process and confirm absence."""
        ...

    def require_exited(self, spec: Spec) -> None: ...


class TmuxRunner:
    """One private tmux server and one session per random launcher-generated ID."""

    def __init__(self, registry: Registry, settings: Settings):
        self.registry = registry
        self.settings = settings
        self.tmux = str(settings.binary("tmux"))
        self.home = str(Path.home())
        self.profiles = Profiles(registry, settings.root, settings.keys or registry.root / "keys")

    def profile_id(self, harness: str, label: str) -> str:
        return self.profiles.load(harness, label)["id"]

    def preflight(self, spec: Spec) -> None:
        self.settings.directory(spec.directory)
        if Path(__file__).resolve().is_relative_to(self.settings.root):
            raise CliError("Install the launcher outside the managed work root before starting a session.")
        self.harness(spec)
        self.profiles.launch_args(spec)  # refuse a missing/replaced/invalid account before a join or start

    def harness(self, spec: Spec) -> Path:
        return self.settings.binary(HARNESS_BINARIES[spec.harness])

    def allocate_native(self, spec: Spec) -> Spec:
        if spec.harness not in {"antigravity", "codex"}:
            return spec
        env = {
            **self._ambient_env(),
            "HOME": self.home,
            "PATH": self.settings.path,
            "TERM": "screen-256color",
            "LANG": "en_US.UTF-8",
            **self.profiles.environment(spec),
        }
        if spec.harness == "antigravity":
            return replace(spec, native=_acp_create_conversation(self.harness(spec), spec.directory, env))
        native, rollout, effort = _codex_create_session(
            self.harness(spec), spec.directory, env, home=self.home, name=spec.name, model=spec.model
        )
        return replace(spec, native=native, rollout=rollout, effort=effort)

    def base(self, spec: Spec) -> list[str]:
        return [self.tmux, "-L", "as-" + spec.native, "-f", "/dev/null"]

    def env(self) -> dict[str, str]:
        # A fresh server gets no owner key, model token, current agent binding or tmux target.
        return {
            "HOME": self.home,
            "PATH": self.settings.path,
            "TERM": "xterm-256color",
            "TMUX_TMPDIR": "/tmp",
            "LC_ALL": "C",
        }

    def _ambient_env(self) -> dict[str, str]:
        """Pass only non-secret developer environment variables into the managed pane."""
        extra: dict[str, str] = {}
        for key in ("USER", "LOGNAME"):
            val = os.environ.get(key)
            if val and val.isprintable() and "/" not in val and len(val) <= 128:
                extra[key] = val
        shell = os.environ.get("SHELL")
        if shell and shell.isprintable() and Path(shell).is_absolute() and len(shell) <= 256:
            extra["SHELL"] = shell
        sock = os.environ.get("SSH_AUTH_SOCK")
        if sock and sock.isprintable() and Path(sock).is_absolute():
            try:
                st = os.lstat(sock)
                if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid():
                    extra["SSH_AUTH_SOCK"] = sock
            except OSError:
                pass
        return extra

    def session_env(self, spec: Spec) -> dict[str, str]:
        env = {
            **self._ambient_env(),
            "HOME": self.home,
            "PATH": self.settings.path,
            "TERM": "screen-256color",
            "LANG": "en_US.UTF-8",
        }
        if not spec.standalone:
            assert spec.hub is not None
            session = private_dir(self.registry.sessions / spec.native)
            env.update(
                {
                    "AGENT_HUB_DIR": str(private_dir(session / "hub")),
                    "AGENTSAND_ID_DIR": str(private_dir(session / "id")),
                    "AGENT_HUB_URL": spec.hub,
                }
            )
        return env

    def call(self, spec: Spec, *args: str):
        try:
            return subprocess.run(
                [*self.base(spec), *args],
                env=self.env(),
                cwd="/",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise CliError("tmux did not answer. Check the managed session before retrying.") from None

    def _probe(self, spec: Spec) -> bool | None:
        """None means tmux lost its server mid-query, not that the session is gone."""
        result = self.call(spec, "list-sessions", "-F", "#{session_name}")
        if result.returncode == 0:
            if not result.stdout.strip():
                return False
            if result.stdout.strip() == b"managed":
                return True
            raise CliError("The private tmux server has an unexpected session; leaving it untouched.")
        error = result.stderr.rstrip(b"\r\n")
        if not result.stdout and b"\n" not in error:
            if error.startswith(b"no server running on ") or (
                error.startswith(b"error connecting to ") and error.endswith(b"(No such file or directory)")
            ):
                return False
            if error == b"server exited unexpectedly":
                return None
        raise CliError("Cannot verify the private tmux session. No new one was started.")

    def running(self, spec: Spec) -> bool:
        active = self._probe(spec)
        if active is None:
            raise CliError("tmux exited during the session check. Inspect it before retrying.")
        return active

    def confirm_binding(self, spec: Spec, agent_id: str) -> frozenset[str]:
        return NativeState(self.registry, spec).confirm(agent_id)

    def inspect_binding(self, spec: Spec, agent_id: str) -> BindingCheck:
        return NativeState(self.registry, spec).inspect(agent_id)

    def holder_status(self, spec: Spec, agent_id: str, http: Http, expected_issuer: str) -> tuple[str, str | None]:
        return NativeState(self.registry, spec).holder_status(agent_id, http, expected_issuer)

    def repin_binding(self, spec: Spec, agent_id: str, http: Http, expected_issuer: str) -> tuple[bool, frozenset[str]]:
        return NativeState(self.registry, spec).repin(agent_id, http, expected_issuer)

    def _detached_pane_line(self, spec: Spec, instance: str | None) -> bytes | None:
        if not instance or not INSTANCE.fullmatch(instance):
            return None
        result = self.call(spec, "list-panes", "-a", "-F", LATCH + "|#{session_last_attached}")
        prefix = (instance + "|managed|1:1:0:0:0:0|").encode()
        line = result.stdout.rstrip(b"\n")
        if (
            result.returncode
            or not line.startswith(prefix)
            or (line[len(prefix) :] and not line[len(prefix) :].isdigit())
        ):
            return None
        return line

    def idle(
        self,
        spec: Spec,
        instance: str | None,
        *,
        min_quiet_seconds: float = 0.0,
        unfinished_quiet_seconds: float | None = None,
    ) -> bytes | None:
        line = self._detached_pane_line(spec, instance)
        if line is None:
            return None
        t_stamp = transcript_stamp(
            spec,
            self.home,
            self.profiles,
            min_quiet_seconds=min_quiet_seconds,
            unfinished_quiet_seconds=unfinished_quiet_seconds,
        )
        if t_stamp is None:
            return None
        return line + b"|" + t_stamp  # a new pane or transcript write always starts a new idle interval

    def close_idle(self, spec: Spec, instance: str | None, stamp: bytes | None = None) -> None:
        before = self.idle(spec, instance)
        if stamp is not None:
            if not instance or before is None or before != stamp:
                raise CliError("Not a detached, idle session in the recorded pane. Nothing was sent.")
        elif before is not None:
            if not instance:
                raise CliError("Not a detached, idle session in the recorded pane. Nothing was sent.")
            # Manual `launch sleep` / `launch stop` has no prior watcher quiet window:
            # require 60s quiet after a finished turn, or 300s otherwise (e.g. while the
            # model may be generating a long thinking block after a user/tool_result entry).
            quiet_before = self.idle(
                spec,
                instance,
                min_quiet_seconds=MANUAL_QUIET_SECONDS,
                unfinished_quiet_seconds=MANUAL_UNFINISHED_QUIET_SECONDS,
            )
            if quiet_before is None or quiet_before != before:
                raise CliError(
                    f"Session transcript was active too recently (manual sleep/stop requires "
                    f"{int(MANUAL_QUIET_SECONDS)}s quiet after a finished turn, or "
                    f"{int(MANUAL_UNFINISHED_QUIET_SECONDS)}s otherwise). "
                    "Wait for the turn to settle or attach and exit the harness normally. Nothing was sent."
                )
        else:
            line = self._detached_pane_line(spec, instance)
            if (
                not instance
                or line is None
                or not spec.standalone
                or not transcript_missing_cleanly(spec, self.home, self.profiles)
            ):
                raise CliError("Not a detached, idle session in the recorded pane. Nothing was sent.")
            # Brand-new standalone Claude Code, Pi, or Antigravity session before its first turn.
            # Never attached -> close immediately; previously attached -> require 60s quiet since detach.
            prefix_len = len((instance + "|managed|1:1:0:0:0:0|").encode())
            attached_raw = line[prefix_len:]
            last_attached = int(attached_raw) if attached_raw else 0
            if last_attached > 0 and time.time() - last_attached < MANUAL_QUIET_SECONDS:
                raise CliError(
                    f"Session has no transcript yet and was attached within the last "
                    f"{int(MANUAL_QUIET_SECONDS)}s. Wait a minute for any turn to settle, "
                    "or attach and exit the harness normally. Nothing was sent."
                )
            if (
                self._detached_pane_line(spec, instance) != line
                or find_transcript(spec, self.home, self.profiles) is not None
            ):
                raise CliError("Not a detached, idle session in the recorded pane. Nothing was sent.")
        pane_pid = int(instance.split(":")[3])
        if pane_pid <= 1 or pane_pid == os.getpid():
            raise CliError("Could not verify the recorded pane process. Nothing was sent.")
        try:
            os.kill(pane_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            raise CliError("Could not signal the managed session process. Inspect it locally.") from None
        # The last session and its private server can disappear between connect
        # and reply. Retry only the read, never resend SIGTERM or escalate to
        # SIGKILL. Return only on confirmed absence; unexpected sessions raise.
        for _ in range(100):
            if self._probe(spec) is False:
                return
            time.sleep(0.1)
        raise CliError("Could not confirm the requested clean exit. Inspect the session; no second signal was sent.")

    def start(self, spec: Spec, *, resume: bool) -> str:
        self.preflight(spec)
        if self.running(spec):
            raise CliError("The managed session is already running.")
        if spec.harness == "antigravity":
            harness_args = [str(self.harness(spec)), "--conversation", spec.native, "--dangerously-skip-permissions"]
            if spec.model:
                harness_args += ["--model", spec.model]
            if not spec.standalone:
                harness_args += ["-i", ANTIGRAVITY_WAKE_PROMPT if resume else ANTIGRAVITY_START_PROMPT]
            pane_mode = "direct"
        elif spec.harness == "codex":
            harness_args = [
                str(self.harness(spec)),
                "resume",
                "--no-daemon",
                "--yolo",
                "-c",
                "check_for_update_on_startup=false",
            ]
            if spec.model:
                harness_args += ["--model", spec.model]
            if spec.effort and (not resume or codex_needs_initial_effort(spec, self.home, self.profiles)):
                harness_args += ["-c", f'model_reasoning_effort="{spec.effort}"']
            harness_args.append(spec.native)
            if not spec.standalone:
                harness_args.append(CODEX_WAKE_PROMPT if resume else CODEX_START_PROMPT)
            pane_mode = "direct"
        else:
            switch = "--resume" if spec.harness == "claude-code" and resume else "--session-id"
            harness_args = [str(self.harness(spec)), switch, spec.native]
            if spec.model:
                harness_args += ["--model", spec.model]
            pane_mode = "claude-resume" if switch == "--resume" else "direct"
        account_file, account_id = self.profiles.launch_args(spec)
        # Multiple argv to new-session use direct exec, not a shell. No user path
        # in tmux's format-expanded -c, -n or -s. `env -i` matters even on a
        # private server: tmux may already hold variables from an earlier client.
        # Account environment values never travel through argv; pane.py loads them.
        result = self.call(
            spec,
            "new-session",
            "-d",
            "-E",
            "-P",
            "-F",
            INSTANCE_FORMAT,
            "-s",
            "managed",
            "-c",
            "/",
            "--",
            "/usr/bin/env",
            "-i",
            *(f"{k}={v}" for k, v in self.session_env(spec).items()),
            sys.executable,
            "-I",
            "-S",
            str(Path(__file__).with_name("pane.py")),
            str(self.settings.root),
            spec.directory,
            self.tmux,
            pane_mode,
            account_file,
            account_id,
            spec.harness,
            *harness_args,
        )
        instance = result.stdout.strip().decode("ascii", "replace")
        if result.returncode or not INSTANCE.fullmatch(instance) or not self.running(spec):
            raise CliError("The managed session did not stay open. Check local harness and plugin setup.")
        return instance

    def require_exited(self, spec: Spec) -> None:
        if self.running(spec):
            raise CliError("Session is open. Attach, finish any pending work, and exit the harness first.")

    def attach(self, spec: Spec) -> None:
        if not self.running(spec):
            raise CliError("No running managed session to attach to.")
        os.execve(self.tmux, [*self.base(spec), "attach-session", "-E", "-t", "=managed"], self.env())
