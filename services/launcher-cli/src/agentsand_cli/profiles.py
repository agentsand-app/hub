"""Named harness account environments. Account values load inside the pane, never via argv."""

import json
import os
import stat
import uuid
from pathlib import Path

from .managed import ACCOUNT, HARNESSES, PROFILE_ID, Registry, Spec, private_dir, read_private
from .native_state import require_dir, sync_dir, write_private
from .pane import ENV_NAME, is_reserved_env, load_account_env, parse_env_file, read_private_file, validate_env_map
from .wire import CliError


class Profiles:
    def __init__(self, registry: Registry, work: Path, keys: Path):
        self.registry = registry
        self.forbidden = (registry.root, work.resolve(), keys.expanduser().resolve())
        self.root = registry.root / "accounts"

    def file(self, harness: str, label: str) -> Path:
        if harness not in HARNESSES or not ACCOUNT.fullmatch(label) or label == "default":
            raise CliError(
                "Use a named Claude Code, Pi, Antigravity, or Codex account: 1–32 lowercase letters, digits, hyphens or underscores. 'default' is reserved."
            )
        return self.root / f"{harness}.{label}.json"

    def check_env_file(self, value: str) -> Path:
        if not isinstance(value, str) or not value.isprintable():
            raise CliError("Use an absolute path to an existing private (0600) environment file.")
        path = Path(value).expanduser()
        if not path.is_absolute() or path.is_symlink():
            raise CliError("Use an absolute environment file path, not a symlink.")
        try:
            resolved = path.resolve(strict=True)
            info = resolved.lstat()
        except (OSError, RuntimeError):
            raise CliError("The account environment file is unavailable. No default login was substituted.") from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise CliError("An account environment file must be a private regular file (0600) owned by you.")
        if resolved == Path.home().resolve() or any(
            resolved.is_relative_to(p) or p.is_relative_to(resolved) for p in self.forbidden
        ):
            raise CliError("Keep account environment files separate from agent work, launcher state and machine keys.")
        try:
            parse_env_file(read_private_file(resolved))
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("reserved environment variable: "):
                raise CliError(
                    f"Account environment file cannot set reserved variable {msg.split(': ', 1)[1]}."
                ) from None
            raise CliError("Invalid syntax or value in account environment file.") from None
        except OSError:
            raise CliError("The account environment file is unavailable. No default login was substituted.") from None
        return resolved

    def _check_inline(self, env: dict[str, str]) -> dict[str, str]:
        if not isinstance(env, dict):
            raise CliError("Invalid environment variables.")
        for key in env:
            if not isinstance(key, str) or not ENV_NAME.fullmatch(key):
                raise CliError("Invalid environment variable name.")
            if is_reserved_env(key):
                raise CliError(f"Account cannot set reserved variable {key}.")
        try:
            return validate_env_map(env)
        except ValueError:
            raise CliError("Invalid environment variable name or value.") from None

    def add(
        self,
        harness: str,
        label: str,
        *,
        env: dict[str, str] | None = None,
        env_file: str | None = None,
    ) -> None:
        file = self.file(harness, label)
        inline = self._check_inline(env) if env is not None else {}
        if not inline and env_file is None:
            raise CliError("Provide at least one --env variable or an --env-file.")
        resolved_file = self.check_env_file(env_file) if env_file is not None else None
        with self.registry.mutation():
            private_dir(self.root)
            if file.is_symlink() or file.exists():
                raise CliError("That account label is already registered for this harness.")
            record: dict = {"v": 2, "id": uuid.uuid4().hex, "harness": harness, "label": label}
            if resolved_file is not None:
                record["env_file"] = str(resolved_file)
            if inline:
                record["env"] = inline
            write_private(file, record)

    def load(self, harness: str, label: str) -> dict:
        file = self.file(harness, label)
        try:
            require_dir(self.root)
            record = json.loads(read_private(file))
            if (
                not isinstance(record, dict)
                or not set(record) <= {"v", "id", "harness", "label", "env", "env_file"}
                or record.get("v") != 2
                or record.get("harness") != harness
                or record.get("label") != label
                or not PROFILE_ID.fullmatch(record.get("id", ""))
            ):
                raise ValueError
            env_file = record.get("env_file")
            env_inline = record.get("env")
            if env_file is None and not env_inline:
                raise ValueError
            if env_file is not None:
                checked = self.check_env_file(env_file)
                if str(checked) != env_file:
                    raise CliError(
                        "The registered account environment file path changed. No default login was substituted."
                    )
            if env_inline is not None:
                self._check_inline(env_inline)
            return record
        except FileNotFoundError:
            raise CliError(
                "No such account for this harness. Register it with 'agentsand launch account add'."
            ) from None
        except CliError:
            raise
        except (TypeError, KeyError, ValueError, RecursionError):
            raise CliError("Invalid account registration. No session was started.") from None

    def launch_args(self, spec: Spec) -> tuple[str, str]:
        """Validate the account and return (account_file_path, profile_id) for pane.py."""
        if spec.account == "default":
            return "-", "-"
        selected = self.load(spec.harness, spec.account)
        if selected["id"] != spec.profile_id:
            raise CliError("The named account is not the one used to launch this session.")
        return str(self.file(spec.harness, spec.account)), selected["id"]

    def environment(self, spec: Spec) -> dict[str, str]:
        """Resolve the account environment (used for validation and tests, never for argv)."""
        account_file, account_id = self.launch_args(spec)
        if account_file == "-":
            return {}
        try:
            return load_account_env(account_file, account_id, spec.harness)
        except (OSError, ValueError) as exc:
            msg = str(exc)
            if msg.startswith("reserved environment variable: "):
                raise CliError(f"Account cannot set reserved variable {msg.split(': ', 1)[1]}.") from None
            raise CliError("Invalid account environment. No session was started.") from None

    def labels(self):
        if not self.root.exists():
            return
        require_dir(self.root)
        for file in sorted(self.root.glob("*.json")):
            harness, _, label = file.stem.partition(".")
            if harness in HARNESSES and label != "default" and ACCOUNT.fullmatch(label):
                yield harness, label

    def remove(self, harness: str, label: str) -> None:
        file = self.file(harness, label)
        with self.registry.mutation():
            if any((r.spec.harness, r.spec.account) == (harness, label) for r in self.registry.entries()):
                raise CliError("A managed session uses this account. Its registration was not removed.")
            try:
                require_dir(self.root)
                file.unlink()
                sync_dir(self.root)
            except FileNotFoundError:
                raise CliError("No such account registration.") from None
