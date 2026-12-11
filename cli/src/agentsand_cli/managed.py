"""Private registry. Only `new` can allocate a native session; never import an existing one."""

import fcntl
import json
import os
import re
import stat
import time
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .hub import ID, project_path
from .store import check_file
from .wire import CliError, origin

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")  # Hub connect claims allow up to 48 characters.
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}")
ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
PROFILE_ID = re.compile(r"[0-9a-f]{32}")
# Canonical lowercase RFC 4122 / RFC 9562 UUID (covers launcher UUIDv4 and Pi's UUIDv7).
NATIVE = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
CODEX_ROLLOUT = re.compile(
    r"sessions/\d{4}/\d{2}/\d{2}/rollout-[A-Za-z0-9._-]+-[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\.jsonl"
)
CODEX_EFFORT = re.compile(r"[a-z]{1,16}")
INSTANCE = re.compile(r"[1-9]\d{0,15}:\d{1,16}:%\d{1,12}:[1-9]\d{0,15}")
HARNESSES = frozenset({"claude-code", "pi", "antigravity", "codex"})
PHASES = {"joining", "unconfirmed", "ready", "starting", "running", "asleep", "stopped"}


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True, parents=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise CliError("Launcher directories must be private directories (0700) owned by you.")
    return path.resolve(strict=True)


def read_private(file: Path, limit=65_536) -> bytes:
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        check_file(fd)
        data = f.read(limit + 1)
    if len(data) > limit:
        raise CliError("Private launcher file is too large.")
    return data


def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise CliError("Choose a 1–48 character lowercase agent handle (letters, digits, hyphens and underscores).")
    return name


@dataclass(frozen=True)
class Spec:
    name: str
    native: str
    harness: str
    hub: str | None
    project: str | None
    thread: int | None
    role: str | None
    directory: str
    model: str | None = None
    account: str = "default"
    profile_id: str | None = None  # local registration, never an ID or model credential
    rollout: str | None = None  # Codex relative rollout path under CODEX_HOME (O(1) transcript lookup)
    effort: str | None = None  # Codex configured reasoningEffort from thread/start (used on first start only)

    @property
    def standalone(self) -> bool:
        return self.hub is None

    def __post_init__(self):
        check_name(self.name)
        hub_fields = (self.hub, self.project, self.thread, self.role)
        all_none = all(v is None for v in hub_fields)
        none_missing = all(v is not None for v in hub_fields)
        if not (all_none or none_missing):
            raise CliError("Invalid managed agent settings.")
        if none_missing:
            assert self.project is not None and self.hub is not None
            project_path(self.project)
        if (
            not isinstance(self.account, str)
            or not ACCOUNT.fullmatch(self.account)
            or (self.account == "default") != (self.profile_id is None)
            or self.profile_id is not None
            and not PROFILE_ID.fullmatch(self.profile_id)
        ):
            raise CliError("Invalid model profile selection.")
        if (
            not NATIVE.fullmatch(self.native)
            or self.harness not in HARNESSES
            or (
                none_missing
                and (
                    origin(self.hub) != self.hub
                    or type(self.thread) is not int
                    or not 1 <= self.thread <= 2147483647
                    or self.role not in {"read", "write"}
                )
            )
            or not Path(self.directory).is_absolute()
            or not self.directory.isprintable()
            or self.model is not None
            and not MODEL.fullmatch(self.model)
            or self.rollout is not None
            and (
                self.harness != "codex"
                or not isinstance(self.rollout, str)
                or not CODEX_ROLLOUT.fullmatch(self.rollout)
                or not self.rollout.endswith(f"-{self.native}.jsonl")
            )
            or self.effort is not None
            and (self.harness != "codex" or not isinstance(self.effort, str) or not CODEX_EFFORT.fullmatch(self.effort))
        ):
            raise CliError("Invalid managed agent settings.")


@dataclass(frozen=True)
class Entry:
    spec: Spec
    phase: str = "joining"
    agent_id: str | None = None
    # Claude uses --session-id only on its first start, --resume thereafter.
    started: bool = False
    instance: str | None = None  # tmux server PID:creation:unique pane:pane PID, set only at start
    auto_at: int = 0
    auto_count: int = 0

    def __post_init__(self):
        invalid_binding = (
            (self.agent_id is not None or self.phase in {"joining", "unconfirmed"})
            if self.spec.standalone
            else (
                (self.agent_id is None) != (self.phase in {"joining", "unconfirmed"})
                or (self.agent_id is not None and not ID.fullmatch(self.agent_id))
            )
        )
        if (
            self.phase not in PHASES
            or type(self.started) is not bool
            or self.instance is not None
            and (not isinstance(self.instance, str) or not INSTANCE.fullmatch(self.instance))
            or any(type(v) is not int or v < 0 for v in (self.auto_at, self.auto_count))
            or invalid_binding
        ):
            raise CliError("Invalid managed agent state.")


class Registry:
    def __init__(self, root: Path):
        self.root = private_dir(root.expanduser().absolute())
        self.state_file = self.root / "managed.json"
        self.sessions = private_dir(self.root / "sessions")

    def config(self) -> dict:
        try:
            data = tomllib.loads(read_private(self.root / "runner.toml").decode())
        except FileNotFoundError:
            raise CliError("Create a private runner.toml in the launcher directory first (see README).") from None
        except (UnicodeError, tomllib.TOMLDecodeError):
            raise CliError("Invalid runner.toml.") from None
        if type(data.get("tell_places", False)) is not bool:
            raise CliError("tell_places must be true or false.")
        return data

    def mutation(self):
        return self._exclusive(".lock", "Another launcher operation is in progress. Retry when it finishes.")

    def watcher(self, *, nonce: str | None = None, mode: str = "loop"):
        return self._exclusive(
            ".watch.lock",
            "A watcher already runs for this launcher directory.",
            record_pid=True,
            nonce=nonce,
            mode=mode,
            retry_seconds=0.3,
        )

    def watcher_control(self, *, retry_seconds: float = 20.0):
        """Serialize watcher start/stop transitions so at most one starter spawns a child."""
        return self._exclusive(
            ".watch.start.lock",
            "Another watcher start or stop is already in progress. Retry in a moment.",
            retry_seconds=retry_seconds,
        )

    def watcher_lock_info(self) -> tuple[int, str | None, str | None] | None:
        """Return (pid, nonce, mode) holding .watch.lock if a watcher is live, else None.

        Probes with LOCK_SH so concurrent status/list/stop probes never block
        each other or look like a live watcher.
        """
        lock_path = self.root / ".watch.lock"
        try:
            fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            check_file(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raw = os.pread(fd, 128, 0).decode("ascii", errors="ignore").strip()
                parts = raw.split(":")
                try:
                    pid = int(parts[0])
                except ValueError:
                    return (0, None, None)  # locked, PID not written yet
                nonce = parts[1] if len(parts) >= 2 and PROFILE_ID.fullmatch(parts[1]) else None
                mode = parts[2] if len(parts) >= 3 and parts[2] in {"loop", "once"} else None
                return (pid, nonce, mode) if pid > 1 else (0, None, None)
            # Shared lock acquired -> no exclusive watcher holds it.
            return None
        finally:
            os.close(fd)

    def watcher_lock_pid(self) -> int | None:
        info = self.watcher_lock_info()
        return None if info is None else info[0]

    @contextmanager
    def _exclusive(
        self,
        name,
        busy,
        *,
        record_pid: bool = False,
        nonce: str | None = None,
        mode: str = "loop",
        retry_seconds: float = 0.0,
    ):
        fd = os.open(self.root / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        locked = False
        try:
            check_file(fd)
            deadline = time.monotonic() + max(0.0, retry_seconds)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CliError(busy) from None
                    time.sleep(0.01)
            if record_pid:
                token = f"{os.getpid()}:{nonce}:{mode}\n" if nonce else f"{os.getpid()}\n"
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, token.encode("ascii"))
                os.fsync(fd)
            yield
        finally:
            if locked and record_pid:
                try:
                    os.ftruncate(fd, 0)
                    os.fsync(fd)
                except OSError:
                    pass
            os.close(fd)

    def _load_map(self) -> dict[str, Entry]:
        try:
            raw = read_private(self.state_file, limit=1_048_576)
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or set(data) != {"v", "agents"} or data["v"] != 1:
                raise ValueError
            agents = data["agents"]
            if not isinstance(agents, dict):
                raise ValueError
            out: dict[str, Entry] = {}
            for key, record in agents.items():
                check_name(key)
                if not isinstance(record, dict):
                    raise ValueError
                row = dict(record)
                spec_data = row.pop("spec")
                if not isinstance(spec_data, dict):
                    raise ValueError
                entry = Entry(spec=Spec(**spec_data), **row)
                if entry.spec.name != key:
                    raise ValueError
                out[key] = entry
            return out
        except (CliError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise CliError("Invalid managed registry. No action was taken.") from None

    def _serialize_entry(self, entry: Entry) -> dict:
        row = asdict(entry)
        for field in ("rollout", "effort"):
            if row["spec"].get(field) is None:
                row["spec"].pop(field, None)
        return row

    def _write_map(self, entries: dict[str, Entry]) -> None:
        tmp = self.root / (".managed-" + uuid.uuid4().hex)
        payload = {"v": 1, "agents": {k: self._serialize_entry(entries[k]) for k in sorted(entries)}}
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(json.dumps(payload, separators=(",", ":")).encode())
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)

    def reserve(self, spec: Spec) -> Entry:
        entries = self._load_map()
        if spec.name in entries:
            suffix = "No session was started." if spec.standalone else "No invitation was minted."
            raise CliError(f"A managed entry already has that name. {suffix}")
        (self.sessions / spec.native).mkdir(mode=0o700)  # Never reuse a holding directory.
        entry = Entry(spec, phase="ready" if spec.standalone else "joining")
        entries[spec.name] = entry
        self._write_map(entries)
        return entry

    def save(self, entry: Entry) -> None:
        entries = self._load_map()
        entries[entry.spec.name] = entry
        self._write_map(entries)

    def set(self, entry: Entry, **changes) -> Entry:
        entry = replace(entry, **changes)
        self.save(entry)
        return entry

    def delete(self, name: str) -> None:
        check_name(name)
        entries = self._load_map()
        if name not in entries:
            raise CliError("No managed agent with that name.")
        del entries[name]
        self._write_map(entries)

    def get(self, name: str) -> Entry:
        check_name(name)
        entries = self._load_map()
        try:
            return entries[name]
        except KeyError:
            raise CliError("No managed agent with that name.") from None

    def entries(self) -> list[Entry]:
        entries = self._load_map()
        return [entries[k] for k in sorted(entries)]
