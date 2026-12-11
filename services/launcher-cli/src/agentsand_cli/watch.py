"""One watcher per private launcher directory. Hub decides what waits.

Never consume an inbox, impersonate an agent or derive access from a screen.
An affirmative read wakes only an already-bound asleep session. Auto-sleep
requires consecutive idle observations and successful reads of all its projects.
"""

import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .hub import Hub
from .launch import Manager
from .managed import PROFILE_ID, Entry, Registry, read_private
from .native_state import REASON, classify_hub_status
from .store import check_file
from .wake_room import WakeRoom
from .wire import CliError, Refusal

COALESCE_SECONDS = 10.0
SAFETY_SECONDS = 30 * 60.0
IDLE_CHECK_SECONDS = 60.0
JUMP_SECONDS = 60.0

_AGENT_HUB_STATES = frozenset(
    {
        "ok",
        "repin",
        "ended",
        "recovering",
        "superseded",
        "revoked",
        "renamed",
        "unverified",
        "unreachable",
        "broken",
    }
)

WATCH_STATE_FILE = "watch.json"
WATCH_STOP_FILE = "watch.stop"
WATCH_PENDING_FILE = "watch.pending"
WATCH_DISABLED_FILE = "watch.disabled"
WATCH_PENDING_TTL_SECONDS = 60
WATCH_LOG_FILE = "watch.log"
WATCH_NONCE_ENV = "AGENTSAND_WATCH_NONCE"
# Bump whenever managed.json gains a harness or Spec field an older watcher cannot parse.
WATCH_COMPAT_GENERATION = 3

# Allowlisted environment variables inherited by the detached background watcher.
# Never forward PYTHON*, LD_*, DYLD_*, or arbitrary worktree variables.
_WATCHER_ENV_ALLOWLIST = (
    "HOME",
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "SSH_AUTH_SOCK",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
    "AGENTSAND_KEYSTORE",
    "AGENTSAND_HUB_ORIGIN",
    "AGENTSAND_ID_ORIGIN",
    "HUB_API_KEY",
)


@dataclass(frozen=True)
class WatcherStatus:
    running: bool
    pid: int | None = None
    mode: str | None = None  # "loop" | "once" | "starting"
    hub: str | None = None
    started_at: str | None = None
    hub_status: str | None = None  # "checking" | "ok" | "local" | "error"
    hub_error: str | None = None
    checked_at: str | None = None
    disabled: bool = False
    realtime: str | None = None  # "open" | "retrying" | "absent" | "polling" | "idle"
    agents: dict[str, dict[str, str]] | None = None
    compat: int | None = None
    outdated: bool = False

    def to_dict(self) -> dict:
        if not self.running:
            return {"running": False, "disabled": True} if self.disabled else {"running": False}
        data: dict = {"running": True}
        if self.pid is not None:
            data["pid"] = self.pid
        if self.mode is not None:
            data["mode"] = self.mode
        if self.hub is not None:
            data["hub"] = self.hub
        if self.started_at is not None:
            data["started_at"] = self.started_at
        if self.hub_status is not None:
            data["hub_status"] = self.hub_status
        if self.hub_error is not None:
            data["hub_error"] = self.hub_error
        if self.checked_at is not None:
            data["checked_at"] = self.checked_at
        if self.outdated:
            data["outdated"] = True
        return data


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_private_json(registry: Registry, filename: str, payload: dict) -> None:
    tmp = registry.root / (f".{filename}-" + uuid.uuid4().hex)
    target = registry.root / filename
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(json.dumps(payload, separators=(",", ":")).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _read_private_json(registry: Registry, filename: str) -> dict | None:
    try:
        raw = read_private(registry.root / filename)
        data = json.loads(raw)
    except (FileNotFoundError, CliError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    return data


def _unlink_if_nonce(registry: Registry, filename: str, nonce: str) -> None:
    data = _read_private_json(registry, filename)
    if data is not None and isinstance(data.get("nonce"), str) and hmac.compare_digest(data["nonce"], nonce):
        (registry.root / filename).unlink(missing_ok=True)


def _parse_utc_iso(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _pending_start(registry: Registry, *, now: float | None = None) -> tuple[str, int | None, str] | None:
    """Return (nonce, pid, started_at) if a live, non-stale pending start exists."""
    data = _read_private_json(registry, WATCH_PENDING_FILE)
    if data is None:
        return None
    nonce = data.get("nonce")
    if not isinstance(nonce, str) or not PROFILE_ID.fullmatch(nonce):
        return None
    started_ts = _parse_utc_iso(data.get("started_at"))
    current_time = time.time() if now is None else now
    if started_ts is None or not -60 <= current_time - started_ts <= WATCH_PENDING_TTL_SECONDS:
        return None
    pid = data.get("pid")
    if pid is not None:
        if type(pid) is not int or pid <= 1 or not _pid_alive(pid):
            return None
    return (nonce, pid, data["started_at"])


def watcher_disabled(registry: Registry) -> bool:
    """Return True if an explicit --stop disabled automatic background starts."""
    return _read_private_json(registry, WATCH_DISABLED_FILE) is not None


def watcher_status(registry: Registry) -> WatcherStatus:
    """Inspect whether a watcher holds .watch.lock (or a live pending start exists) and read its health file."""
    lock = registry.watcher_lock_info()
    if lock is None:
        pending = _pending_start(registry)
        if pending is not None:
            return WatcherStatus(
                running=True, pid=pending[1], mode="starting", started_at=pending[2], hub_status="checking"
            )
        return WatcherStatus(running=False, disabled=watcher_disabled(registry))
    lock_pid, lock_nonce, lock_mode = lock
    pid = lock_pid if lock_pid > 1 else None
    data = _read_private_json(registry, WATCH_STATE_FILE)
    if data is None:
        return WatcherStatus(running=True, pid=pid, mode=lock_mode, hub_status="checking")
    state_pid = data.get("pid")
    if type(state_pid) is not int or state_pid <= 1 or (pid is not None and state_pid != pid):
        return WatcherStatus(running=True, pid=pid, mode=lock_mode, hub_status="checking")
    if lock_nonce is not None and data.get("nonce") != lock_nonce:
        return WatcherStatus(running=True, pid=pid, mode=lock_mode, hub_status="checking")
    mode = data.get("mode") if data.get("mode") in {"loop", "once"} else lock_mode
    hub_status = data.get("hub_status")
    if hub_status not in {"checking", "ok", "local", "error"}:
        hub_status = "checking"
    hub_error = data.get("hub_error")
    if not isinstance(hub_error, str) or not hub_error.strip():
        hub_error = None
    hub = data.get("hub") if isinstance(data.get("hub"), str) else None
    started_at = data.get("started_at") if isinstance(data.get("started_at"), str) else None
    checked_at = data.get("checked_at") if isinstance(data.get("checked_at"), str) else None
    realtime = data.get("realtime")
    if realtime not in {"open", "retrying", "absent", "polling", "idle"}:
        realtime = None
    raw_agents = data.get("agents")
    agents: dict[str, dict[str, str]] | None = None
    if isinstance(raw_agents, dict):
        parsed_agents: dict[str, dict[str, str]] = {}
        for agent_name, entry in raw_agents.items():
            if not isinstance(agent_name, str) or not isinstance(entry, dict):
                continue
            st_val = entry.get("status")
            if not isinstance(st_val, str) or st_val not in _AGENT_HUB_STATES:
                continue
            item: dict[str, str] = {"status": st_val}
            detail_val = entry.get("detail")
            if isinstance(detail_val, str) and REASON.fullmatch(detail_val):
                item["detail"] = detail_val
            parsed_agents[agent_name] = item
        agents = parsed_agents
    raw_compat = data.get("compat")
    compat = raw_compat if type(raw_compat) is int and raw_compat >= 1 else None
    outdated = compat is None or compat < WATCH_COMPAT_GENERATION
    return WatcherStatus(
        running=True,
        pid=state_pid,
        mode=mode,
        hub=hub,
        started_at=started_at,
        hub_status=hub_status,
        hub_error=hub_error,
        checked_at=checked_at,
        realtime=realtime,
        agents=agents,
        compat=compat,
        outdated=outdated,
    )


def _watcher_compatible(st: WatcherStatus) -> bool:
    return st.running and st.mode == "loop" and not st.outdated and st.compat is not None


def format_watcher_status(st: WatcherStatus) -> str:
    if not st.running:
        if st.disabled:
            return "stopped (auto-start off; run 'agentsand launch watch --daemon' to start)"
        return "stopped"
    pid_part = f" (pid {st.pid})" if st.pid else ""
    if st.mode == "once":
        return f"one-shot check{pid_part}"
    if st.mode == "starting":
        return f"starting{pid_part}"
    if st.outdated:
        return f"running{pid_part} (older CLI version; run 'agentsand launch watch --daemon' to restart)"
    if st.hub_status == "error":
        reason = st.hub_error or "Hub read failed."
        return f"running{pid_part} — cannot read Hub: {reason}"
    if st.hub_status == "checking":
        return f"running{pid_part} (checking Hub)"
    if st.hub_status == "local":
        return f"running{pid_part} (local only)"
    if st.realtime == "open":
        return f"running{pid_part} (wake signal)"
    if st.realtime in {"retrying", "absent"}:
        return f"running{pid_part} (polling fallback)"
    return f"running{pid_part}"


def open_watch_log(registry: Registry) -> int:
    log_path = registry.root / WATCH_LOG_FILE
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        check_file(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _watcher_env(registry: Registry) -> dict[str, str]:
    """Build a minimal allowlisted environment with pre-resolved launcher paths."""
    env: dict[str, str] = {}
    for key in _WATCHER_ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["AGENTSAND_LAUNCH_DIR"] = str(registry.root)
    keys_dir = os.environ.get("AGENTSAND_KEYS_DIR")
    if keys_dir:
        env["AGENTSAND_KEYS_DIR"] = str(Path(keys_dir).expanduser().resolve())
    return env


_SPAWN_DETACHED = (
    "import subprocess, sys; "
    "fd = int(sys.argv[1]); "
    "cwd = sys.argv[2]; "
    "p = subprocess.Popen(sys.argv[3:], cwd=cwd, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, "
    "start_new_session=True, close_fds=True); "
    "sys.stdout.write(str(p.pid))"
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def ensure_watcher(
    registry: Registry,
    *,
    recover: bool = False,
    wait_seconds: float = 5.0,
    argv: list[str] | None = None,
    respect_disabled: bool = False,
) -> tuple[bool, WatcherStatus]:
    """Ensure a persistent background watcher is running for this launcher directory.

    Elects a single starter under .watch.start.lock before spawning so concurrent
    callers never spawn extra children that could take over after a later stop.
    When respect_disabled is True (auto-start from new/wake), honors a sticky
    --stop marker until an explicit --daemon or foreground watch clears it.
    Starts both the spawner helper and watcher in isolated Python mode (-I) from
    the trusted launcher directory with an allowlisted environment. If a transient
    `watch --once` holds the lock, waits for it to finish before starting the loop.
    Returns (started_by_us, status).
    """
    if respect_disabled:
        current = watcher_status(registry)
        if _watcher_compatible(current):
            return False, current

    with registry.watcher_control():
        current = watcher_status(registry)
        if current.running and current.mode == "loop" and current.compat is None and not current.outdated:
            # A newly launched watcher holds .watch.lock but has not published watch.json yet.
            publish_deadline = time.monotonic() + min(1.5, max(0.2, wait_seconds))
            while time.monotonic() < publish_deadline:
                time.sleep(0.05)
                current = watcher_status(registry)
                if not current.running or current.compat is not None or current.outdated:
                    break

        if _watcher_compatible(current):
            if not respect_disabled:
                (registry.root / WATCH_DISABLED_FILE).unlink(missing_ok=True)
            return False, current

        replaced_outdated = False
        if current.running and current.mode == "loop":
            # An older CLI watcher cannot parse this version's managed.json (e.g. Codex rows).
            # Request a clean generation-bound stop before starting the compatible replacement.
            try:
                _stop_live_locked(registry, timeout=min(15.0, max(1.0, wait_seconds)), disable=False)
            except CliError:
                raise CliError(
                    "An older launcher watcher is still running and cannot read this version's registry. "
                    "Stop it ('agentsand launch watch --stop' or exit the foreground watcher) and run "
                    "'agentsand launch watch --daemon'."
                ) from None
            replaced_outdated = True
            current = watcher_status(registry)

        if respect_disabled and not replaced_outdated and watcher_disabled(registry):
            return False, WatcherStatus(running=False, disabled=True)
        if not respect_disabled:
            (registry.root / WATCH_DISABLED_FILE).unlink(missing_ok=True)

        if current.running:
            # A transient one-shot check or pending start holds state: wait for it.
            transient_deadline = time.monotonic() + max(0.2, wait_seconds)
            while time.monotonic() < transient_deadline:
                current = watcher_status(registry)
                if not current.running:
                    break
                if _watcher_compatible(current):
                    return False, current
                time.sleep(0.05)
            if current.running:
                if _watcher_compatible(current):
                    return False, current
                if current.mode == "starting":
                    return False, current
                if current.mode == "loop":
                    raise CliError(
                        "An older launcher watcher is still running and cannot read this version's registry. "
                        "Stop it ('agentsand launch watch --stop' or exit the foreground watcher) and run "
                        "'agentsand launch watch --daemon'."
                    )
                raise CliError(
                    "A one-shot watch check is still running; retry 'agentsand launch watch --daemon' when it finishes."
                )

        cmd = list(argv) if argv is not None else [sys.executable, "-I", "-m", "agentsand_cli", "launch", "watch"]
        if recover and "--recover" not in cmd:
            cmd.append("--recover")

        start_nonce = uuid.uuid4().hex
        started_at = _utc_iso()
        _write_private_json(registry, WATCH_PENDING_FILE, {"v": 1, "nonce": start_nonce, "started_at": started_at})

        trusted_cwd = str(registry.root)
        env = _watcher_env(registry)
        env[WATCH_NONCE_ENV] = start_nonce
        log_fd = open_watch_log(registry)
        try:
            spawned = subprocess.run(
                [sys.executable, "-I", "-c", _SPAWN_DETACHED, str(log_fd), trusted_cwd, *cmd],
                cwd=trusted_cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log_fd,
                pass_fds=(log_fd,),
                check=True,
            )
        except BaseException:
            _unlink_if_nonce(registry, WATCH_PENDING_FILE, start_nonce)
            if not isinstance(sys.exc_info()[1], subprocess.CalledProcessError):
                raise
            raise CliError(
                f"Could not start the background watcher. Inspect {registry.root / WATCH_LOG_FILE} or run 'agentsand launch watch'."
            ) from None
        finally:
            os.close(log_fd)

        try:
            child_pid = int(spawned.stdout.decode("ascii").strip())
        except ValueError:
            child_pid = 0

        if child_pid > 1 and registry.watcher_lock_info() is None:
            pending_now = _read_private_json(registry, WATCH_PENDING_FILE)
            if pending_now is not None and pending_now.get("nonce") == start_nonce:
                _write_private_json(
                    registry,
                    WATCH_PENDING_FILE,
                    {"v": 1, "nonce": start_nonce, "pid": child_pid, "started_at": started_at},
                )

        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            st = watcher_status(registry)
            if _watcher_compatible(st) and st.hub_status in {"ok", "local", "error"}:
                return (st.pid == child_pid or st.pid is None), st
            if child_pid > 1 and not _pid_alive(child_pid):
                _unlink_if_nonce(registry, WATCH_PENDING_FILE, start_nonce)
                st = watcher_status(registry)
                if _watcher_compatible(st):
                    return False, st
                raise CliError(
                    f"Background watcher exited on startup. Inspect {registry.root / WATCH_LOG_FILE} or run 'agentsand launch watch'."
                )
            if time.monotonic() >= deadline:
                if _watcher_compatible(st):
                    return (st.pid == child_pid or st.pid is None), st
                # Child is still starting; watch.pending stays on disk so status shows it and --stop can cancel it.
                return True, WatcherStatus(
                    running=True,
                    pid=child_pid if child_pid > 1 else None,
                    mode="starting",
                    hub_status="checking",
                )
            time.sleep(0.05)


def _matching_lock_generation(registry: Registry, *, pending_nonce: str | None = None) -> tuple[int, str] | None:
    """Return (pid, nonce) when .watch.lock matches watch.json or an adopted pending_nonce."""
    lock = registry.watcher_lock_info()
    if lock is None:
        return None
    lock_pid, lock_nonce, _ = lock
    if lock_pid <= 1 or lock_nonce is None:
        return (0, "")
    if pending_nonce is not None and hmac.compare_digest(lock_nonce, pending_nonce):
        return (lock_pid, lock_nonce)
    data = _read_private_json(registry, WATCH_STATE_FILE)
    if data is None or data.get("pid") != lock_pid or data.get("nonce") != lock_nonce:
        return (0, "")
    return (lock_pid, lock_nonce)


def _stop_live_locked(registry: Registry, *, timeout: float, disable: bool) -> int | None:
    """Stop the live watcher (or cancel a pending start) while holding .watch.start.lock."""
    pending = _pending_start(registry)
    pending_nonce = pending[0] if pending is not None else None
    if pending_nonce is not None:
        _unlink_if_nonce(registry, WATCH_PENDING_FILE, pending_nonce)

    match = _matching_lock_generation(registry, pending_nonce=pending_nonce)
    if match is None:
        if disable:
            _write_private_json(registry, WATCH_DISABLED_FILE, {"v": 1, "stopped_at": _utc_iso()})
        return 0 if pending_nonce is not None else None
    if match[0] == 0:
        for _ in range(20):
            time.sleep(0.05)
            match = _matching_lock_generation(registry, pending_nonce=pending_nonce)
            if match is None:
                if disable:
                    _write_private_json(registry, WATCH_DISABLED_FILE, {"v": 1, "stopped_at": _utc_iso()})
                return 0 if pending_nonce is not None else None
            if match[0] > 1:
                break
        if match is None or match[0] <= 1:
            raise CliError("Could not verify the running watcher; no stop request was written.")

    pid, nonce = match
    _write_private_json(registry, WATCH_STOP_FILE, {"v": 1, "nonce": nonce})

    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        cur = registry.watcher_lock_info()
        if cur is None or cur[1] != nonce:
            _unlink_if_nonce(registry, WATCH_STOP_FILE, nonce)
            if disable:
                _write_private_json(registry, WATCH_DISABLED_FILE, {"v": 1, "stopped_at": _utc_iso()})
            return pid
        time.sleep(0.05)
    _unlink_if_nonce(registry, WATCH_STOP_FILE, nonce)
    raise CliError(f"Watcher (pid {pid}) did not stop within {int(timeout)}s.")


def stop_watcher(registry: Registry, *, timeout: float = 15.0) -> int | None:
    """Request the live watcher to stop via a private generation-bound watch.stop file,
    or cancel a pending start reservation.

    Serializes with ensure_watcher under .watch.start.lock so an in-flight start
    cannot leave a stray watcher behind after stop returns. Never opens a port,
    never signals a numeric PID, never reports cancelled while .watch.lock is
    still held, and never erases another watcher's watch.json when idle.
    Returns stopped PID, 0 if a pending start was cancelled with no lock held,
    or None if no watcher or pending start existed.
    """
    with registry.watcher_control():
        return _stop_live_locked(registry, timeout=timeout, disable=True)


def upgrade_outdated_watcher(registry: Registry, *, recover: bool = False, wait_seconds: float = 5.0) -> None:
    """Replace a running older-generation loop watcher before writing new-schema rows to managed.json."""
    st = watcher_status(registry)
    if st.running and st.mode == "loop" and st.outdated:
        ensure_watcher(registry, recover=recover, wait_seconds=wait_seconds, respect_disabled=True)


def watch_log_path(registry: Registry) -> Path:
    return registry.root / WATCH_LOG_FILE


class Watcher:
    def __init__(
        self,
        manager: Manager,
        hub: Hub,
        *,
        idle_minutes: int,
        poll_seconds: int,
        log: Callable[[str], None],
        recover: bool = False,
        clock=time.monotonic,
        wall=time.time,
        idle_check_seconds: float = IDLE_CHECK_SECONDS,
        coalesce_seconds: float = COALESCE_SECONDS,
        safety_seconds: float = SAFETY_SECONDS,
        connect_fn=None,
    ):
        self.manager, self.hub = manager, hub
        self.idle_seconds, self.poll = idle_minutes * 60, poll_seconds
        self.idle_check_seconds = idle_check_seconds
        self.coalesce_seconds = coalesce_seconds
        self.safety_seconds = safety_seconds
        self._connect_fn = connect_fn
        self.recover = recover
        self.clock, self.wall, self.log = clock, wall, log
        self.quiet: dict[str, tuple[bytes, float, float]] = {}
        self.notices: dict[str, str] = {}
        self._repin_blocked: dict[str, tuple[str | None, float | None]] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._wake_pending = False
        self._nonce: str | None = None
        self.last_hub_status: str = "checking"
        self.last_hub_error: str | None = None
        self.last_checked_at: str | None = None
        self.last_realtime: str | None = None
        self.last_retry_after: float = 0.0
        self.last_agents: dict[str, dict[str, str]] = {}

    def notice(self, key, message):
        if self.notices.get(key) != message:
            self.notices[key] = message
            self.log(message)

    def _stop_requested(self) -> bool:
        if self._stop_event.is_set():
            return True
        if self._nonce is None:
            return False
        data = _read_private_json(self.manager.registry, WATCH_STOP_FILE)
        if data is not None and isinstance(data.get("nonce"), str) and hmac.compare_digest(data["nonce"], self._nonce):
            self._stop_event.set()
            return True
        return False

    def _wait_poll(self) -> None:
        end = time.monotonic() + self.poll
        while not self._stop_requested():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            self._stop_event.wait(min(0.15, remaining))

    def _wait_step(self, seconds: float) -> None:
        """Sleep up to `seconds`, waking immediately on stop or a WebSocket wake signal."""
        end = time.monotonic() + max(0.0, seconds)
        while not self._stop_requested():
            if self._wake_event.is_set():
                self._wake_event.clear()
                return
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            self._wake_event.wait(min(0.15, remaining))

    def _repin_retry_due(self, native: str, sid: str | None, now: float) -> bool:
        blocked = self._repin_blocked.get(native)
        return blocked is None or blocked[0] != sid or (blocked[1] is not None and not 0 <= now - blocked[1] < 300)

    def _has_hub_credentials(self) -> bool:
        has_cred_fn = getattr(self.hub.auth, "has_credentials", None)
        if callable(has_cred_fn):
            return bool(has_cred_fn())
        return callable(getattr(self.hub.auth, "bearer", None))

    def _scan_targets(
        self,
    ) -> tuple[dict[str, tuple[Entry, frozenset[str]]], dict[str, list[Entry]], bool, dict[str, Entry], bool]:
        """Read-only local scan of managed sessions for the every-second loop and local idle checks.

        Never contacts ID or mutates verified.json. Reports `repin_due=True` when a
        reconnected session needs a one-shot auto-repin in `tick()`, plus running
        standalone sessions and whether the watcher should operate in `local_mode`
        (no Hub-bound entries exist, and either standalone entries exist or the
        computer has no saved Hub/ID sign-in).
        """
        registry, runner = self.manager.registry, self.manager.runner
        inspect_fn = getattr(runner, "inspect_binding", None)
        groups: dict[str, list[Entry]] = defaultdict(list)
        targets: dict[str, tuple[Entry, frozenset[str]]] = {}
        standalone_running: dict[str, Entry] = {}
        has_any_hub_entries = False
        has_standalone = False
        repin_due = False
        now = self.clock()
        for row in registry.entries():
            s = row.spec
            if s.standalone:
                has_standalone = True
                if row.phase == "running" and row.started:
                    standalone_running[s.native] = row
                continue
            has_any_hub_entries = True
            if (
                row.phase not in {"running", "asleep"}
                or not row.started
                or not row.agent_id
                or s.hub != self.hub.auth.hub
            ):
                continue
            if callable(inspect_fn):
                check = inspect_fn(s, row.agent_id)
                if check.status == "repin":
                    if self._repin_retry_due(s.native, check.sid, now):
                        repin_due = True
                    continue
                if check.status != "ok":
                    continue
                projects = check.projects
            else:
                try:
                    projects = runner.confirm_binding(s, row.agent_id)
                except (CliError, OSError):
                    continue
            targets[s.native] = row, projects
            for project in sorted(projects):
                groups[project].append(row)
        local_mode = not has_any_hub_entries and (has_standalone or not self._has_hub_credentials())
        return targets, groups, repin_due, standalone_running, local_mode

    def _idle_gap_limit(self) -> float:
        return 2 * max(float(self.poll), float(self.idle_check_seconds)) + 2

    def _sleep_standalone_idle(self, standalone_running: dict[str, Entry]) -> None:
        """Check and auto-sleep standalone running sessions locally with zero Hub calls."""
        runner = self.manager.runner
        max_gap = self._idle_gap_limit()
        for native, row in standalone_running.items():
            if self._stop_requested():
                break
            name = row.spec.name
            now = self.clock()
            try:
                if not runner.running(row.spec):
                    raise CliError(
                        f"tmux session is gone while marked running. Run 'agentsand launch recover {name}', 'agentsand launch wake {name}', or 'agentsand launch sleep {name}'."
                    )
                stamp = runner.idle(row.spec, row.instance)
                if stamp is None:
                    self.quiet.pop(native, None)
                    self.notices.pop(native, None)
                    continue
                previous, since, last = self.quiet.get(native, (None, now, now))
                if previous != stamp or not 0 <= now - last <= max_gap:
                    since = now
                if now - since < self.idle_seconds:
                    self.quiet[native] = stamp, since, now
                    self.notices.pop(native, None)
                    continue
                self.manager.park(name, stopped=False, expected=row, stamp=stamp)
                self.log(f"{name}: asleep after {self.idle_seconds // 60} idle minutes.")
            except (CliError, OSError) as exc:
                detail = str(exc) if isinstance(exc, CliError) else "Local storage unavailable."
                self.notice(native, f"{name}: {detail}")
            else:
                self.notices.pop(native, None)
            self.quiet.pop(native, None)

    def check_idle_local(self) -> bool:
        """Observe local idle state for running agents without contacting the Hub.

        Sleeps idle standalone sessions directly, and returns True when at least one
        Hub-bound running agent has reached `idle_seconds` and needs a Hub `waiting`
        confirmation before sleeping.
        """
        if self._stop_requested():
            return False
        runner = self.manager.runner
        targets, _groups, _repin_due, standalone_running, _only_standalone = self._scan_targets()
        active_keys = targets.keys() | standalone_running.keys()
        for key in self.quiet.keys() - active_keys:
            del self.quiet[key]
        self._sleep_standalone_idle(standalone_running)
        needs_hub_confirm = False
        max_gap = self._idle_gap_limit()
        for native, (row, _projects) in targets.items():
            if self._stop_requested():
                break
            if row.phase != "running":
                self.quiet.pop(native, None)
                continue
            name = row.spec.name
            now = self.clock()
            try:
                if not runner.running(row.spec):
                    raise CliError(
                        f"tmux session is gone while marked running. Run 'agentsand launch recover {name}', 'agentsand launch wake {name}', or 'agentsand launch sleep {name}'."
                    )
                stamp = runner.idle(row.spec, row.instance)
            except (CliError, OSError) as exc:
                detail = str(exc) if isinstance(exc, CliError) else "Local storage unavailable."
                self.notice(native, f"{name}: {detail}")
                self.quiet.pop(native, None)
                continue
            if stamp is None:
                self.quiet.pop(native, None)
                self.notices.pop(native, None)
                continue
            previous, since, last = self.quiet.get(native, (None, now, now))
            if previous != stamp or not 0 <= now - last <= max_gap:
                since = now
            self.quiet[native] = stamp, since, now
            self.notices.pop(native, None)
            if now - since >= self.idle_seconds:
                needs_hub_confirm = True
        return needs_hub_confirm

    def tick(self):
        if self._stop_requested():
            return
        registry, runner = self.manager.registry, self.manager.runner
        inspect_fn = getattr(runner, "inspect_binding", None)
        repin_fn = getattr(self.manager, "repin", None)
        http = getattr(self.hub.auth, "http", None)
        expected_issuer = getattr(self.hub.auth, "issuer", None)
        groups: dict[str, list[Entry]] = defaultdict(list)
        targets: dict[str, tuple[Entry, frozenset[str]]] = {}
        standalone_running: dict[str, Entry] = {}
        seen_natives: set[str] = set()
        standalone_natives: set[str] = set()
        has_any_hub_entries = False
        has_standalone = False
        agent_health: dict[str, dict[str, str]] = {}
        for row in registry.entries():
            s = row.spec
            if s.standalone:
                has_standalone = True
                if row.phase in {"running", "asleep"} and row.started:
                    standalone_natives.add(s.native)
                    if row.phase == "running":
                        standalone_running[s.native] = row
                continue
            has_any_hub_entries = True
            if (
                row.phase not in {"running", "asleep"}
                or not row.started
                or not row.agent_id
                or s.hub != self.hub.auth.hub
            ):
                continue
            seen_natives.add(s.native)
            if callable(inspect_fn):
                check = inspect_fn(s, row.agent_id)
                if check.status == "repin":
                    # Auto-repin once per new sid via a single read-only ID check
                    # (never a background poll on healthy sessions).
                    now = self.clock()
                    retry_due = self._repin_retry_due(s.native, check.sid, now)
                    if (
                        retry_due
                        and callable(repin_fn)
                        and callable(getattr(runner, "repin_binding", None))
                        and http is not None
                        and isinstance(expected_issuer, str)
                        and expected_issuer
                    ):
                        if self._stop_requested():
                            return
                        try:
                            _, _, projects = repin_fn(s.name, http, expected_issuer)
                        except (CliError, OSError) as exc:
                            detail = str(exc) if isinstance(exc, CliError) else "Local storage or network unavailable."
                            transient = (
                                not isinstance(exc, CliError)
                                or "Retry when ID is reachable" in detail
                                or "changed while verifying" in detail
                                or "interrupted token rotation" in detail
                            )
                            self._repin_blocked[s.native] = (check.sid, now if transient else None)
                            self.notice(s.native, f"{s.name}: cannot re-pin reconnected session. {detail}")
                            agent_health[s.name] = {"status": "repin"}
                            continue
                        else:
                            self._repin_blocked.pop(s.native, None)
                            self.notices.pop(s.native, None)
                            self.log(f"{s.name}: re-pinned session after AgentsAnd ID reconnect.")
                    else:
                        if retry_due:
                            self.notice(s.native, f"{s.name}: session was reconnected at ID (pin stale). Left alone.")
                        agent_health[s.name] = {"status": "repin"}
                        continue
                elif check.status != "ok":
                    self.notice(s.native, f"{s.name}: cannot verify its saved session. Left alone.")
                    agent_health[s.name] = {"status": "broken"}
                    continue
                else:
                    self._repin_blocked.pop(s.native, None)
                    projects = check.projects
            else:
                try:
                    projects = runner.confirm_binding(s, row.agent_id)
                except (CliError, OSError):
                    self.notice(s.native, f"{s.name}: cannot verify its saved session. Left alone.")
                    agent_health[s.name] = {"status": "broken"}
                    continue
            targets[s.native] = row, projects
            for project in sorted(projects):
                groups[project].append(row)
        active_keys = targets.keys() | standalone_running.keys()
        for key in self.quiet.keys() - active_keys:
            del self.quiet[key]
        for key in self._repin_blocked.keys() - seen_natives:
            del self._repin_blocked[key]
        local_mode = not has_any_hub_entries and (has_standalone or not self._has_hub_credentials())
        keep_notices = (
            seen_natives
            | standalone_natives
            | groups.keys()
            | ({"__hub__"} if (not groups and not local_mode) else set())
        )
        for key in self.notices.keys() - keep_notices:
            self.notices.pop(key, None)

        self._sleep_standalone_idle(standalone_running)
        if self._stop_requested():
            return
        if local_mode:
            self.last_hub_status = "local"
            self.last_hub_error = None
            self.last_retry_after = 0.0
            self.last_checked_at = _utc_iso(self.wall())
            self.last_agents = {}
            return

        answers = {}
        hub_error: str | None = None
        failed_projects: list[str] = []
        retry_after_seconds = 0.0
        if groups:
            for project, rows in groups.items():
                project_failed = False
                for i in range(0, len(rows), 50):
                    if self._stop_requested():
                        return
                    batch = rows[i : i + 50]
                    try:
                        values = self.hub.waiting(project, [r.agent_id for r in batch])
                    except (CliError, OSError) as exc:
                        detail = str(exc) if isinstance(exc, CliError) else "Local storage or network unavailable."
                        if isinstance(exc, Refusal) and exc.retry_after is not None:
                            retry_after_seconds = max(retry_after_seconds, min(float(exc.retry_after), 3600.0))
                        project_failed = True
                        if hub_error is None:
                            hub_error = f"{project}: {detail}"
                        self.notice(project, f"{project}: waiting check failed. {detail}")
                        continue
                    at = self.clock()
                    for value in values:
                        answers[project, value["id"]] = value["name"], bool(value["threads"]), at
                    self.notices.pop(project, None)
                if project_failed:
                    failed_projects.append(project)
            if hub_error is not None and len(failed_projects) > 1:
                extra = len(failed_projects) - 1
                hub_error = f"{hub_error} (+{extra} other project{'s' if extra != 1 else ''})"
        elif callable(getattr(self.hub.auth, "bearer", None)):
            if self._stop_requested():
                return
            try:
                self.hub.auth.bearer()
            except (CliError, OSError) as exc:
                detail = str(exc) if isinstance(exc, CliError) else "Local storage or network unavailable."
                if isinstance(exc, Refusal) and exc.retry_after is not None:
                    retry_after_seconds = max(retry_after_seconds, min(float(exc.retry_after), 3600.0))
                hub_error = detail
                self.notice("__hub__", f"Hub read check failed. {detail}")
            else:
                self.notices.pop("__hub__", None)

        self.last_hub_status = "error" if hub_error else "ok"
        self.last_hub_error = hub_error[:500] if hub_error else None
        self.last_retry_after = retry_after_seconds if hub_error else 0.0
        self.last_checked_at = _utc_iso(self.wall())
        failed_set = set(failed_projects)

        for native, (row, projects) in targets.items():
            if self._stop_requested():
                break
            name = row.spec.name
            now = self.clock()

            states = [answers.get((p, row.agent_id)) for p in projects]
            present = [s for s in states if s and 0 <= now - s[2] <= self.poll]
            known = [s for s in present if s[0] == name]
            waiting = any(s[1] for s in known)

            status_val, detail_val = classify_hub_status(
                id_state=None,
                id_reason=None,
                hub_failed=any(p in failed_set for p in projects),
                all_present=len(present) == len(states),
                all_named=len(known) == len(states),
            )
            item: dict[str, str] = {"status": status_val}
            if detail_val:
                item["detail"] = detail_val
            agent_health[name] = item

            try:
                if row.phase == "asleep":
                    if waiting:
                        if self.manager.auto_wake(row, projects, int(self.wall())):
                            self.log(f"{name}: woke the same session; the Hub has work waiting.")
                    elif not known or len(known) != len(states):
                        raise CliError(
                            "No current waiting result for every saved project; cannot tell whether work waits for it."
                        )
                elif row.phase == "running":
                    if not runner.running(row.spec):
                        raise CliError(
                            f"tmux session is gone while marked running. Run 'agentsand launch recover {name}', 'agentsand launch wake {name}', or 'agentsand launch sleep {name}'."
                        )
                    if not known or len(known) != len(states):
                        raise CliError("No current waiting result for every saved project. Not putting it to sleep.")
                    if not waiting:
                        stamp = runner.idle(row.spec, row.instance)
                        if stamp is not None:
                            previous, since, last = self.quiet.get(native, (None, now, now))
                            if previous != stamp or not 0 <= now - last <= self._idle_gap_limit():
                                since = now  # transcript changed, laptop suspended, or a look was missed
                            if now - since < self.idle_seconds:
                                self.quiet[native] = stamp, since, now
                                self.notices.pop(native, None)
                                continue
                            self.manager.park(name, stopped=False, expected=row, projects=projects, stamp=stamp)
                            self.log(f"{name}: asleep after {self.idle_seconds // 60} idle minutes.")
            except (CliError, OSError) as exc:
                detail = str(exc) if isinstance(exc, CliError) else "Local storage unavailable."
                self.notice(native, f"{name}: {detail}")
            else:
                self.notices.pop(native, None)  # resolved; report a later hold even if the reason is the same
            self.quiet.pop(native, None)
        self.last_agents = agent_health

    def _publish_state(self, started_at: str, nonce: str, mode: str) -> None:
        try:
            _write_private_json(
                self.manager.registry,
                WATCH_STATE_FILE,
                {
                    "v": 1,
                    "compat": WATCH_COMPAT_GENERATION,
                    "pid": os.getpid(),
                    "nonce": nonce,
                    "mode": mode,
                    "hub": self.hub.auth.hub,
                    "started_at": started_at,
                    "hub_status": self.last_hub_status,
                    "hub_error": self.last_hub_error,
                    "checked_at": self.last_checked_at,
                    "agents": self.last_agents,
                    **({"realtime": self.last_realtime} if self.last_realtime else {}),
                },
            )
        except OSError:
            pass

    def run(self, *, once=False):
        started_at = _utc_iso(self.wall())
        raw_pending = os.environ.get(WATCH_NONCE_ENV, "")
        pending_nonce = raw_pending if not once and PROFILE_ID.fullmatch(raw_pending) else None
        nonce = pending_nonce or uuid.uuid4().hex
        mode = "once" if once else "loop"
        stop_event = threading.Event()
        wake_event = threading.Event()
        self._stop_event = stop_event
        self._wake_event = wake_event
        self._wake_pending = False
        self._nonce = nonce
        prev_sigterm = None
        main_thread = threading.current_thread() is threading.main_thread()
        if main_thread:

            def _on_sigterm(_signum, _frame):
                stop_event.set()
                wake_event.set()

            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            with self.manager.registry.watcher(nonce=nonce, mode=mode):
                if pending_nonce is not None:
                    pending = _pending_start(self.manager.registry)
                    if pending is None or not hmac.compare_digest(pending[0], pending_nonce):
                        self.log("Pending watcher start was cancelled before taking ownership.")
                        return
                    _unlink_if_nonce(self.manager.registry, WATCH_PENDING_FILE, pending_nonce)
                elif not once:
                    # Explicit foreground `launch watch` re-enables the watcher.
                    (self.manager.registry.root / WATCH_DISABLED_FILE).unlink(missing_ok=True)
                self._publish_state(started_at, nonce, mode)
                try:
                    if self._stop_requested():
                        self.log("Watcher stopped.")
                        return
                    if self.recover:
                        standalone_recovered: set[str] = set()
                        recovered = self.manager.recover(
                            on_skip=lambda name, detail: self.log(f"{name}: skipped recovery ({detail})"),
                            standalone_names=standalone_recovered,
                        )
                        for name in recovered:
                            if name in standalone_recovered:
                                self.log(
                                    f"{name}: marked asleep after tmux exit; run 'agentsand launch wake {name}' to resume."
                                )
                            else:
                                self.log(f"{name}: marked asleep after tmux exit; will wake when work waits.")
                    self.manager.report_places(None)
                    use_realtime = not once and callable(getattr(self.hub, "wake_ticket", None))
                    rooms: dict[str, WakeRoom] = {}
                    _, _, _, _, initial_local = self._scan_targets()
                    if initial_local:
                        self.log(
                            f"Watching managed agents (local only): sleep after {self.idle_seconds // 60} idle minutes "
                            f"(checked every {int(self.idle_check_seconds)}s)."
                        )
                    elif use_realtime:
                        self.log(
                            f"Watching managed agents: wake via Hub realtime signal (fallback {self.poll}s); "
                            f"sleep after {self.idle_seconds // 60} idle minutes (checked every {int(self.idle_check_seconds)}s)."
                        )
                    else:
                        self.log(
                            f"Watching managed agents: sleep after {self.idle_seconds // 60} idle minutes; check Hub every {self.poll}s."
                        )

                    woken_projects: set[str] = set()
                    woken_lock = threading.Lock()

                    def _on_room_wake(project: str) -> None:
                        with woken_lock:
                            woken_projects.add(project)
                        wake_event.set()

                    def _on_room_change(project: str, state: str) -> None:
                        if state == "open":
                            self.log(f"{project}: waiting on the Hub's wake signal.")
                        elif state == "absent":
                            self.log(f"{project}: no wake signal on this Hub; polling every {self.poll}s.")
                        elif state == "retrying":
                            self.log(
                                f"{project}: wake signal unavailable; polling every {self.poll}s until it returns."
                            )
                        wake_event.set()

                    last_hub_tick = -float("inf")
                    last_idle_check = -float("inf")
                    last_step = self.clock()
                    last_wall = self.wall()
                    hub_retry_at = 0.0
                    known_asleep: dict[str, set[str]] = {}
                    published_realtime: str | None = None
                    published_hub_status: str | None = None
                    self._wake_pending = True
                    try:
                        while not self._stop_requested():
                            now = self.clock()
                            wall_now = self.wall()
                            if once:
                                self.tick()
                                self._publish_state(started_at, nonce, mode)
                                break
                            if not use_realtime:
                                self.last_realtime = "polling"
                                self.tick()
                                self._publish_state(started_at, nonce, mode)
                                if self._stop_requested():
                                    break
                                self._wait_poll()
                                continue

                            # Detect machine sleep: on macOS time.monotonic() pauses during sleep
                            # while wall time advances, so watch both monotonic and wall jumps.
                            if now - last_step > JUMP_SECONDS or wall_now - last_wall > JUMP_SECONDS:
                                for room in rooms.values():
                                    room.reset()
                                self._wake_pending = True
                            last_step = now
                            last_wall = wall_now

                            _, active_groups, repin_due, standalone_running, local_mode = self._scan_targets()
                            if not local_mode and self.last_hub_status == "local":
                                # A Hub-bound agent (or Hub credential) appeared; check Hub promptly.
                                self._wake_pending = True
                            if repin_due:
                                # A freshly reconnected session needs one-shot auto-repin in tick()
                                # promptly, even when no other agent is asleep.
                                self._wake_pending = True
                            projects = set(active_groups)
                            for project in list(rooms):
                                if project not in projects:
                                    rooms.pop(project).close()
                            for project in sorted(projects):
                                if project not in rooms:
                                    rooms[project] = WakeRoom(
                                        lambda p=project: self.hub.wake_ticket(p),
                                        on_wake=lambda p=project: _on_room_wake(p),
                                        on_change=lambda st, p=project: _on_room_change(p, st),
                                        clock=self.clock,
                                        wall=self.wall,
                                        connect_fn=self._connect_fn,
                                    )
                                    self._wake_pending = True
                                rooms[project].step()

                            current_asleep = {
                                project: {row.spec.native for row in rows if row.phase == "asleep"}
                                for project, rows in active_groups.items()
                            }
                            if any(
                                current_asleep[project] - known_asleep.get(project, set()) for project in current_asleep
                            ):
                                # An agent just transitioned to asleep (e.g. manual `launch sleep` or `recover`);
                                # check Hub promptly so any message that arrived just before sleep is not missed.
                                self._wake_pending = True
                            known_asleep = current_asleep

                            with woken_lock:
                                newly_woken = set(woken_projects)
                                woken_projects.clear()
                            # A wake only concerns projects with at least one asleep managed agent;
                            # skip redundant Hub waiting() calls during busy chats when all are running.
                            if any(current_asleep.get(project) for project in newly_woken):
                                self._wake_pending = True

                            states = {r.state for r in rooms.values()}
                            pushed = bool(rooms) and states == {"open"}
                            if pushed:
                                self.last_realtime = "open"
                            elif not rooms:
                                self.last_realtime = "idle"
                            elif "absent" in states:
                                self.last_realtime = "absent"
                            else:
                                self.last_realtime = "retrying"

                            if local_mode:
                                hub_retry_at = 0.0
                                self._wake_pending = False
                                hub_due = (
                                    -float("inf")
                                    if self.last_hub_status != "local"
                                    else last_idle_check + self.idle_check_seconds
                                )
                            elif hub_retry_at > 0:
                                hub_due = (
                                    max(hub_retry_at, last_hub_tick + self.coalesce_seconds)
                                    if self._wake_pending
                                    else hub_retry_at
                                )
                            elif self._wake_pending:
                                hub_due = last_hub_tick + self.coalesce_seconds
                            else:
                                hub_due = last_hub_tick + (self.safety_seconds if pushed else float(self.poll))

                            need_local_idle = pushed or bool(standalone_running)
                            ran_hub = False
                            if now >= hub_due:
                                self._wake_pending = False
                                last_hub_tick = now
                                last_idle_check = now
                                self.tick()
                                ran_hub = True
                            elif need_local_idle and now >= last_idle_check + self.idle_check_seconds:
                                last_idle_check = now
                                needs_hub_confirm = self.check_idle_local()
                                if needs_hub_confirm and pushed and hub_retry_at == 0:
                                    self._wake_pending = False
                                    last_hub_tick = self.clock()
                                    self.tick()
                                    ran_hub = True

                            if ran_hub:
                                if self.last_hub_status == "error":
                                    retry_delay = max(float(self.poll), self.last_retry_after)
                                    hub_retry_at = self.clock() + retry_delay
                                else:
                                    hub_retry_at = 0.0

                            if (
                                ran_hub
                                or self.last_hub_status == "checking"
                                or self.last_realtime != published_realtime
                                or self.last_hub_status != published_hub_status
                            ):
                                self._publish_state(started_at, nonce, mode)
                                published_realtime = self.last_realtime
                                published_hub_status = self.last_hub_status

                            if self._stop_requested():
                                break
                            # Wake on WebSocket push, stop signal, or next scheduled step (capped at 1s so room renewals
                            # and newly added managed sessions are noticed promptly without busy-spinning).
                            now2 = self.clock()
                            if local_mode:
                                next_hub = last_idle_check + self.idle_check_seconds
                            elif hub_retry_at > 0:
                                next_hub = (
                                    max(hub_retry_at, last_hub_tick + self.coalesce_seconds)
                                    if self._wake_pending
                                    else hub_retry_at
                                )
                            elif self._wake_pending:
                                next_hub = last_hub_tick + self.coalesce_seconds
                            else:
                                next_hub = last_hub_tick + (self.safety_seconds if pushed else float(self.poll))
                            next_idle = (
                                last_idle_check + self.idle_check_seconds
                                if (pushed or local_mode or bool(standalone_running))
                                else next_hub
                            )
                            wait_for = min(1.0, max(0.05, min(next_hub, next_idle) - now2))
                            self._wait_step(wait_for)
                    finally:
                        for room in rooms.values():
                            room.close()
                    if self._stop_requested():
                        self.log("Watcher stopped.")
                finally:
                    _unlink_if_nonce(self.manager.registry, WATCH_PENDING_FILE, nonce)
                    _unlink_if_nonce(self.manager.registry, WATCH_STOP_FILE, nonce)
                    _unlink_if_nonce(self.manager.registry, WATCH_STATE_FILE, nonce)
        finally:
            self._nonce = None
            if main_thread and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
