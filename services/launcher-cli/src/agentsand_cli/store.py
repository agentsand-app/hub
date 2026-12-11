"""One credential store per private directory; no bearer ever travels through argv."""

import base64
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .wire import CliError

_SAFE_BIN_PATH = "/usr/bin:/usr/local/bin:/bin"


def _service_name(directory: Path) -> str:
    suffix = hashlib.sha256(os.fsencode(directory.resolve())).hexdigest()[:32]
    return f"app.agentsand.python-cli.{suffix}"


def _decode_state(raw: bytes, label: str) -> dict:
    try:
        state = json.loads(base64.b64decode(raw.strip(), validate=True))
        if not isinstance(state, dict):
            raise TypeError
        return state
    except (TypeError, ValueError, RecursionError):
        raise CliError(f"Invalid {label} credential record.") from None


class Keychain:
    """macOS login Keychain backend via /usr/bin/security (stdin only, never argv)."""

    def __init__(self, directory: Path):
        self.service = _service_name(directory)

    def run(self, *args: str, data: bytes | None = None):
        try:
            return subprocess.run(
                ["/usr/bin/security", *args],
                input=data or b"",
                capture_output=True,
                env={"HOME": str(Path.home())},
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise CliError("Could not access the login Keychain.") from None

    def read(self) -> dict:
        res = self.run("find-generic-password", "-a", "machine", "-s", self.service, "-w")
        if res.returncode == 44:  # errSecItemNotFound (not a locked keychain)
            return {}
        if res.returncode != 0:
            raise CliError("Cannot read the login Keychain. Unlock it and retry.")
        return _decode_state(res.stdout, "Keychain")

    def save(self, state: dict) -> None:
        encoded = base64.b64encode(json.dumps(state, separators=(",", ":")).encode()).decode()
        # security -i accepts subcommands on stdin. The service name is generated and
        # the encoded value contains only base64 characters, not command syntax.
        res = self.run("-i", data=f'add-generic-password -U -a machine -s {self.service} -w "{encoded}"\n'.encode())
        if res.returncode != 0 or self.read() != state:
            raise CliError(
                "Keychain write could not be verified. Unlock the login Keychain, or use AGENTSAND_KEYSTORE=file."
            )

    def clear(self) -> None:
        res = self.run("delete-generic-password", "-a", "machine", "-s", self.service)
        if res.returncode not in (0, 44) or self.read():
            raise CliError("Local Keychain deletion was not confirmed. Unlock it and retry logout.")


class SecretService:
    """Linux desktop keyring backend via secret-tool (libsecret; stdin only, never argv)."""

    def __init__(self, directory: Path):
        self.service = _service_name(directory)

    def _binary(self) -> str:
        exe = shutil.which("secret-tool", path=_SAFE_BIN_PATH)
        if not exe:
            raise CliError("secret-tool is not installed. Use AGENTSAND_KEYSTORE=file or install libsecret-tools.")
        return exe

    def _env(self) -> dict[str, str]:
        env = {"HOME": str(Path.home()), "PATH": _SAFE_BIN_PATH}
        for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DISPLAY", "WAYLAND_DISPLAY"):
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env

    def run(self, *args: str, data: bytes | None = None):
        exe = self._binary()
        try:
            return subprocess.run(
                [exe, *args],
                input=data or b"",
                capture_output=True,
                env=self._env(),
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise CliError("Could not access the Linux Secret Service keyring.") from None

    def read(self) -> dict:
        res = self.run("lookup", "service", self.service, "account", "machine")
        if res.returncode == 1 and not res.stdout and not res.stderr:
            return {}
        if res.returncode != 0:
            raise CliError("Cannot read the Linux Secret Service keyring. Unlock it and retry.")
        return _decode_state(res.stdout, "Secret Service")

    def save(self, state: dict) -> None:
        encoded = base64.b64encode(json.dumps(state, separators=(",", ":")).encode())
        res = self.run(
            "store",
            "--label",
            "AgentsAnd CLI",
            "service",
            self.service,
            "account",
            "machine",
            data=encoded,
        )
        if res.returncode != 0 or self.read() != state:
            raise CliError(
                "Secret Service write could not be verified. Unlock the system keyring, or use AGENTSAND_KEYSTORE=file."
            )

    def clear(self) -> None:
        res = self.run("clear", "service", self.service, "account", "machine")
        if res.returncode != 0 or self.read():
            raise CliError("Secret Service deletion was not confirmed. Unlock the system keyring and retry logout.")


class Store:
    """Credential operations share a stable lock inode, never the inode being replaced."""

    def __init__(
        self,
        root: Path,
        backend: str | None = None,
        *,
        on_fallback: Callable[[str], None] | None = None,
    ):
        self.root = root.expanduser().absolute()
        backend = backend or None
        self.explicit = backend is not None
        self.on_fallback = on_fallback or (lambda msg: print(msg, file=sys.stderr))
        if backend is None:
            if sys.platform == "darwin":
                self.preferred = "keychain"
            elif sys.platform.startswith("linux") and shutil.which("secret-tool", path=_SAFE_BIN_PATH):
                self.preferred = "secret-service"
            else:
                self.preferred = "file"
        else:
            self.preferred = backend
        if (
            self.preferred not in {"file", "keychain", "secret-service"}
            or (self.preferred == "keychain" and sys.platform != "darwin")
            or (self.preferred == "secret-service" and not sys.platform.startswith("linux"))
        ):
            raise CliError("Choose a supported AGENTSAND_KEYSTORE: file, keychain (macOS), or secret-service (Linux).")
        self.keychain = Keychain(self.root)
        self.secret_service = SecretService(self.root)

    def keyring(self, backend: str):
        if backend == "keychain":
            return self.keychain
        if backend == "secret-service":
            return self.secret_service
        raise CliError("Unsupported credential backend.")

    def has_record(self) -> bool:
        """Read-only check whether a machine sign-in marker exists without creating directories or opening a keyring."""
        return os.path.lexists(self.root / Vault.file)

    @contextmanager
    def lock(self, *, enrollment: bool = False):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise CliError("Credential directory must belong to you and have mode 0700.")
            name = "python-login.lock" if enrollment else "python-auth.lock"
            lock = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                check_file(lock)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if enrollment else 0))
                except BlockingIOError:
                    raise CliError("Another login or logout is in progress.") from None
                yield Vault(self, fd)
            finally:
                os.close(lock)
        finally:
            os.close(fd)


def check_file(fd: int) -> None:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise CliError("Unsafe credential file. Expected a private regular file owned by you.")


class Vault:
    file = "python-auth.json"

    def __init__(self, store: Store, fd: int):
        self.store, self.fd = store, fd

    def _record(self) -> dict | None:
        try:
            fd = os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        try:
            check_file(fd)
            with os.fdopen(fd, "rb", closefd=False) as f:
                raw = f.read(65_537)
            if len(raw) > 65_536:
                raise ValueError
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or data.get("version") != 1
                or data.get("backend") not in {"file", "keychain", "secret-service"}
            ):
                raise ValueError
            return data
        except (ValueError, RecursionError):
            raise CliError("Invalid credential file. Not replacing it.") from None
        finally:
            os.close(fd)

    def read(self) -> tuple[dict, str]:
        record = self._record()
        if record is None:
            return {}, self.store.preferred
        # Once selected, the backend is authoritative; a locked or unavailable
        # system keystore cannot be mistaken for an empty file store, even over SSH.
        backend = record["backend"]
        state = record.get("state") if backend == "file" else self.store.keyring(backend).read()
        if not isinstance(state, dict):
            raise CliError("Invalid credential state.")
        return state, backend

    def _write(self, record: dict) -> None:
        name = f".auth-{uuid.uuid4().hex}"
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=self.fd)
            with os.fdopen(fd, "wb") as f:
                f.write(json.dumps(record, separators=(",", ":")).encode())
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.file, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(name, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def _unlink_marker(self) -> None:
        try:
            os.unlink(self.file, dir_fd=self.fd)
            os.fsync(self.fd)
        except FileNotFoundError:
            pass

    def save(self, state: dict, backend: str) -> str:
        record = {"version": 1, "backend": backend}
        if backend in {"keychain", "secret-service"}:
            keyring = self.store.keyring(backend)
            was_new = self._record() is None
            # A crash after the keystore write must not orphan a credential that
            # a later logout would mistake for an empty store.
            if was_new:
                self._write(record)
            try:
                keyring.save(state)
                return backend
            except CliError:
                if not was_new:
                    raise
                # Only clean up the new marker if the keyring has no stored item.
                has_item = False
                try:
                    has_item = bool(keyring.read())
                except CliError:
                    pass
                if has_item:
                    raise
                self._unlink_marker()
                if self.store.explicit:
                    raise
                self.store.on_fallback("System keystore unavailable; storing machine credential in private 0600 file.")
                self._write({"version": 1, "backend": "file", "state": state})
                return "file"
        record["state"] = state
        self._write(record)
        return "file"

    def clear(self, backend: str) -> None:
        if backend in {"keychain", "secret-service"}:
            self.store.keyring(backend).clear()
        self._unlink_marker()
