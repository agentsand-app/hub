"""Transcript-based busy detection for managed Claude Code, Pi, Antigravity, and Codex sessions.

Defines busy, not idle: a session is busy while a tool call is open or its
transcript tail cannot be safely read. Never logs, returns, or persists
transcript content.
"""

import json
import os
import re
import stat
import time
from pathlib import Path

from .managed import HARNESSES, Spec
from .profiles import Profiles
from .wire import CliError

TAIL_WINDOW = 512 * 1024
MAX_TAIL_WINDOW = 2 * 1024 * 1024


def _claude_cwd_dir(directory: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", directory)


def _pi_cwd_dir(directory: str) -> str:
    return "--" + re.sub(r"[/\\:]", "-", directory.lstrip("/\\")) + "--"


def _harness_config_dir(spec: Spec, home: str, profiles: Profiles | None) -> Path | None:
    if spec.harness not in HARNESSES:
        return None
    env: dict[str, str] = {}
    if spec.account != "default":
        if profiles is None:
            return None
        try:
            env = profiles.environment(spec)
        except (CliError, OSError):
            return None
    if spec.harness == "claude-code":
        raw = env.get("CLAUDE_CONFIG_DIR")
        return Path(raw).expanduser() if raw else Path(home) / ".claude"
    if spec.harness == "antigravity":
        return Path(home) / ".gemini" / "antigravity-cli"
    if spec.harness == "codex":
        raw = env.get("CODEX_HOME")
        return Path(raw).expanduser() if raw else Path(home) / ".codex"
    raw = env.get("PI_CODING_AGENT_DIR")
    return Path(raw).expanduser() if raw else Path(home) / ".pi" / "agent"


def _regular_owned(path: Path) -> os.stat_result | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return None
    return st


def _scan_dir_for_pi(directory: Path, native: str) -> list[tuple[int, Path]]:
    suffix = f"_{native}.jsonl"
    exact = f"{native}.jsonl"
    found: list[tuple[int, Path]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name == exact or entry.name.endswith(suffix):
                    candidate = Path(entry.path)
                    st = _regular_owned(candidate)
                    if st is not None:
                        found.append((st.st_mtime_ns, candidate))
    except OSError:
        return []
    return found


def _pi_dir_has_any_entry(directory: Path, native: str) -> bool:
    """Return True if any entry (regular file, symlink, etc.) matches `native`, or if directory scan fails."""
    suffix = f"_{native}.jsonl"
    exact = f"{native}.jsonl"
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name == exact or entry.name.endswith(suffix):
                    return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _scan_dir_for_codex(directory: Path, native: str) -> Path | None:
    suffix = f"-{native}.jsonl"
    matches: list[tuple[int, Path]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not (entry.name.startswith("rollout-") and entry.name.endswith(suffix)):
                    continue
                candidate = Path(entry.path)
                if candidate.is_symlink():
                    return candidate  # let transcript_file_stamp fail closed via O_NOFOLLOW
                st = _regular_owned(candidate)
                if st is not None:
                    matches.append((st.st_mtime_ns, candidate))
    except OSError:
        return None
    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]


def _find_codex_rollout(base: Path, spec: Spec) -> Path | None:
    if spec.rollout:
        parts = Path(spec.rollout).parts
        cur = base
        for part in parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                return None
        candidate = cur / parts[-1]
        if candidate.exists() or candidate.is_symlink():
            return candidate
    sessions = base / "sessions"
    if sessions.is_symlink():
        return None
    try:
        with os.scandir(sessions) as it:
            years = sorted(
                (e for e in it if e.name.isdigit() and len(e.name) == 4 and e.is_dir(follow_symlinks=False)),
                key=lambda e: e.name,
                reverse=True,
            )
    except OSError:
        return None
    for year in years:
        try:
            with os.scandir(year.path) as it:
                months = sorted(
                    (e for e in it if e.name.isdigit() and len(e.name) == 2 and e.is_dir(follow_symlinks=False)),
                    key=lambda e: e.name,
                    reverse=True,
                )
        except OSError:
            continue
        for month in months:
            try:
                with os.scandir(month.path) as it:
                    days = sorted(
                        (e for e in it if e.name.isdigit() and len(e.name) == 2 and e.is_dir(follow_symlinks=False)),
                        key=lambda e: e.name,
                        reverse=True,
                    )
            except OSError:
                continue
            for day in days:
                hit = _scan_dir_for_codex(Path(day.path), spec.native)
                if hit is not None:
                    return hit
    return None


def find_transcript(spec: Spec, home: str, profiles: Profiles | None = None) -> Path | None:
    """Locate the native transcript file for a managed session, or return None to hold."""
    base = _harness_config_dir(spec, home, profiles)
    if base is None:
        return None
    if spec.harness == "claude-code":
        projects = base / "projects"
        primary = projects / _claude_cwd_dir(spec.directory) / f"{spec.native}.jsonl"
        if primary.exists() or primary.is_symlink():
            return primary
        try:
            with os.scandir(projects) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    candidate = Path(entry.path) / f"{spec.native}.jsonl"
                    if candidate.exists() or candidate.is_symlink():
                        return candidate
        except OSError:
            pass
        return None

    if spec.harness == "antigravity":
        brain = base / "brain"
        conv = brain / spec.native
        sys_gen = conv / ".system_generated"
        logs = sys_gen / "logs"
        for ancestor in (brain, conv, sys_gen, logs):
            if ancestor.is_symlink():
                return None
        candidate = logs / "transcript.jsonl"
        if candidate.exists() or candidate.is_symlink():
            return candidate
        return None

    if spec.harness == "codex":
        return _find_codex_rollout(base, spec)

    sessions = base / "sessions"
    primary_dir = sessions / _pi_cwd_dir(spec.directory)
    matches = _scan_dir_for_pi(primary_dir, spec.native)
    if not matches:
        try:
            with os.scandir(sessions) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    matches.extend(_scan_dir_for_pi(Path(entry.path), spec.native))
        except OSError:
            pass
    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]


def transcript_missing_cleanly(spec: Spec, home: str, profiles: Profiles | None = None) -> bool:
    """Return True only when the harness config path is safe and no transcript file (or symlink) exists yet.

    Used exclusively by manual `launch sleep` / `launch stop` for brand-new sessions
    that have not written a first turn yet. Automatic watcher sleep still requires a
    real transcript stamp so a moved transcript path fails closed.
    """
    base = _harness_config_dir(spec, home, profiles)
    if base is None or base.is_symlink():
        return False
    if spec.harness == "claude-code":
        projects = base / "projects"
        cwd_dir = projects / _claude_cwd_dir(spec.directory)
        if projects.is_symlink() or cwd_dir.is_symlink():
            return False
        primary = cwd_dir / f"{spec.native}.jsonl"
        if os.path.lexists(primary):
            return False
        try:
            with os.scandir(projects) as it:
                for entry in it:
                    if entry.is_symlink():
                        return False
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if os.path.lexists(Path(entry.path) / f"{spec.native}.jsonl"):
                        return False
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    if spec.harness == "antigravity":
        brain = base / "brain"
        conv = brain / spec.native
        sys_gen = conv / ".system_generated"
        logs = sys_gen / "logs"
        for ancestor in (brain, conv, sys_gen, logs):
            if ancestor.is_symlink():
                return False
        return not os.path.lexists(logs / "transcript.jsonl")

    if spec.harness == "codex":
        if spec.rollout:
            cur = base
            for part in Path(spec.rollout).parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    return False
            if os.path.lexists(cur / Path(spec.rollout).name):
                return False
        sessions = base / "sessions"
        if sessions.is_symlink():
            return False
        return _find_codex_rollout(base, spec) is None

    sessions = base / "sessions"
    primary_dir = sessions / _pi_cwd_dir(spec.directory)
    if sessions.is_symlink() or primary_dir.is_symlink():
        return False
    if _pi_dir_has_any_entry(primary_dir, spec.native):
        return False
    try:
        with os.scandir(sessions) as it:
            for entry in it:
                if entry.is_symlink():
                    return False
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if _pi_dir_has_any_entry(Path(entry.path), spec.native):
                    return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _read_tail_entries(fd: int, size: int) -> list[object] | None:
    """Read and parse complete JSONL entries from the tail of an open file.

    Returns None on any decode/parse error or when a non-empty file has no
    complete line within MAX_TAIL_WINDOW (fail closed).
    """
    if size == 0:
        return []
    for window in (TAIL_WINDOW, MAX_TAIL_WINDOW):
        truncated = size > window
        os.lseek(fd, size - window if truncated else 0, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = window if truncated else size
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if truncated:
            newline = raw.find(b"\n")
            if newline == -1:
                if window < MAX_TAIL_WINDOW:
                    continue
                return None
            raw = raw[newline + 1 :]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            if truncated and window < MAX_TAIL_WINDOW:
                continue
            return [] if not truncated else None
        entries: list[object] = []
        for line in lines:
            try:
                entries.append(json.loads(line))
            except (ValueError, RecursionError):
                return None
        return entries
    return None


def _claude_tail_state(entries: list[object]) -> tuple[bool, bool]:
    """Return (busy, finished_turn) for Claude Code transcript tail entries."""
    open_tools: set[str] = set()
    finished_turn = False
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "assistant":
            msg = obj.get("message")
            if isinstance(msg, dict):
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_use"
                            and isinstance(block.get("id"), str)
                            and block["id"]
                        ):
                            open_tools.add(block["id"])
                stop = msg.get("stop_reason")
                if isinstance(stop, str) and stop and stop != "tool_use":
                    open_tools.clear()
                finished_turn = stop == "end_turn" and not open_tools
        elif kind == "user":
            msg = obj.get("message")
            if isinstance(msg, dict):
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_result"
                            and isinstance(block.get("tool_use_id"), str)
                        ):
                            open_tools.discard(block["tool_use_id"])
            finished_turn = False
        elif kind == "system" and obj.get("subtype") == "turn_duration":
            open_tools.clear()
    return bool(open_tools), finished_turn


def _pi_tail_state(entries: list[object]) -> tuple[bool, bool]:
    """Return (busy, finished_turn) for Pi transcript tail entries."""
    open_tools: set[str] = set()
    finished_turn = False
    for obj in entries:
        if not isinstance(obj, dict) or obj.get("type") != "message":
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "toolCall"
                        and isinstance(block.get("id"), str)
                        and block["id"]
                    ):
                        open_tools.add(block["id"])
            stop = msg.get("stopReason")
            if isinstance(stop, str) and stop and stop != "toolUse":
                open_tools.clear()
            finished_turn = stop == "stop" and not open_tools
        elif role == "toolResult":
            tid = msg.get("toolCallId")
            if isinstance(tid, str) and tid:
                open_tools.discard(tid)
            finished_turn = False
        elif role == "user":
            finished_turn = False
    return bool(open_tools), finished_turn


def _antigravity_tail_state(entries: list[object]) -> tuple[bool, bool]:
    """Return (busy, finished_turn) for Antigravity transcript tail entries.

    A DONE PLANNER_RESPONSE with non-empty tool_calls opens that many calls;
    each subsequent MODEL GENERIC entry (DONE, ERROR, CANCELED, or RUNNING for
    a background/daemon task that returned immediately) closes one open call.
    A DONE PLANNER_RESPONSE with no tool_calls finishes the turn (even when an
    IsDaemon listener task was launched earlier in the turn).
    """
    open_tools = 0
    planner_running = False
    finished_turn = False
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        source = obj.get("source")
        kind = obj.get("type")
        status = obj.get("status")
        if source == "MODEL" and kind == "PLANNER_RESPONSE":
            tool_calls = obj.get("tool_calls")
            has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
            if status == "RUNNING":
                planner_running = True
                open_tools = len(tool_calls) if has_tools else 0
                finished_turn = False
            elif status == "DONE":
                planner_running = False
                if has_tools:
                    open_tools = len(tool_calls)
                    finished_turn = False
                else:
                    open_tools = 0
                    finished_turn = True
            else:
                planner_running = False
                open_tools = 0
                finished_turn = False
        elif source == "MODEL" and kind == "GENERIC":
            if status in {"DONE", "ERROR", "CANCELED", "RUNNING"}:
                open_tools = max(0, open_tools - 1)
            finished_turn = False
        elif kind in {"USER_INPUT", "SYSTEM_MESSAGE"}:
            finished_turn = False
        elif kind == "ERROR_MESSAGE":
            planner_running = False
            open_tools = 0
            finished_turn = False
    return (planner_running or open_tools > 0), finished_turn


_CODEX_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call", "mcp_tool_call"})
_CODEX_OUTPUT_TYPES = frozenset(
    {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "mcp_tool_call_output"}
)


def _codex_tail_state(entries: list[object]) -> tuple[bool, bool]:
    """Return (busy, finished_turn) for Codex rollout tail entries.

    Tool calls open on response_item {function,custom_tool,local_shell,mcp_tool}_call
    and close on the matching *_output with the same call_id. Background terminal
    commands emit *_output and task_complete right away, so an active $agent-hub
    watcher does not keep an idle Codex agent awake.
    """
    open_tools: set[str] = set()
    finished_turn = False
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type")
        if kind == "response_item":
            if ptype in _CODEX_CALL_TYPES:
                cid = payload.get("call_id") or payload.get("id")
                if isinstance(cid, str) and cid:
                    open_tools.add(cid)
                finished_turn = False
            elif ptype in _CODEX_OUTPUT_TYPES:
                cid = payload.get("call_id") or payload.get("id")
                if isinstance(cid, str) and cid:
                    open_tools.discard(cid)
                finished_turn = False
        elif kind == "event_msg":
            if ptype in {"task_started", "user_message"}:
                finished_turn = False
            elif ptype == "task_complete":
                open_tools.clear()
                finished_turn = payload.get("error") is None
            elif ptype == "turn_aborted":
                open_tools.clear()
                finished_turn = False
    return bool(open_tools), finished_turn


def transcript_file_stamp(
    path: Path,
    harness: str,
    *,
    min_quiet_seconds: float = 0.0,
    unfinished_quiet_seconds: float | None = None,
    now: float | None = None,
) -> bytes | None:
    """Return a stable metadata stamp when the transcript has no open tool call, or None if busy/unreadable.

    When `min_quiet_seconds > 0`, also requires the transcript file's mtime to be
    at least `min_quiet_seconds` old after a finished turn (or
    `unfinished_quiet_seconds` when the last conversational entry is not a
    finished turn) so manual `sleep`/`stop` cannot interrupt an active turn
    between transcript writes.
    """
    if harness not in HARNESSES:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        entries = _read_tail_entries(fd, st.st_size)
        if entries is None:
            return None
        if harness == "claude-code":
            busy, finished_turn = _claude_tail_state(entries)
        elif harness == "antigravity":
            busy, finished_turn = _antigravity_tail_state(entries)
        elif harness == "codex":
            busy, finished_turn = _codex_tail_state(entries)
        else:
            busy, finished_turn = _pi_tail_state(entries)
        if busy:
            return None
        required_quiet = (
            min_quiet_seconds if (finished_turn or unfinished_quiet_seconds is None) else unfinished_quiet_seconds
        )
        if required_quiet > 0:
            wall_now = time.time() if now is None else now
            age = wall_now - (st.st_mtime_ns / 1_000_000_000)
            if age < required_quiet:
                return None
        st_after = os.fstat(fd)
        if st_after.st_size != st.st_size or st_after.st_mtime_ns != st.st_mtime_ns:
            return None
        return f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}".encode("ascii")
    except OSError:
        return None
    finally:
        os.close(fd)


def codex_needs_initial_effort(spec: Spec, home: str, profiles: Profiles | None = None) -> bool:
    """Return True only when a Codex rollout is safely readable and has no turn_context yet."""
    if spec.harness != "codex" or not spec.effort:
        return False
    path = find_transcript(spec, home, profiles)
    if path is None:
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > 65_536:
            return False
        entries = _read_tail_entries(fd, st.st_size)
        if entries is None:
            return False
        return not any(isinstance(obj, dict) and obj.get("type") == "turn_context" for obj in entries)
    except OSError:
        return False
    finally:
        os.close(fd)


def transcript_stamp(
    spec: Spec,
    home: str,
    profiles: Profiles | None = None,
    *,
    min_quiet_seconds: float = 0.0,
    unfinished_quiet_seconds: float | None = None,
    now: float | None = None,
) -> bytes | None:
    """Return a non-empty stamp when the session's transcript exists and has no open tool call, else None to hold."""
    path = find_transcript(spec, home, profiles)
    if path is None:
        return None
    return transcript_file_stamp(
        path,
        spec.harness,
        min_quiet_seconds=min_quiet_seconds,
        unfinished_quiet_seconds=unfinished_quiet_seconds,
        now=now,
    )
