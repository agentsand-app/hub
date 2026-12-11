"""Compatibility boundary for *fresh* managed sessions. Nothing imports a harness plugin.

Only the harness rotates or renews session credentials. The launcher may read
holder.json's refreshToken solely for read-only POST /api/holder-status checks
against the configured AgentsAnd ID origin; it never rotates, spends or mints
a session credential after publication.
"""

import hashlib
import ipaddress
import json
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .hub import project_path
from .managed import Registry, Spec, read_private
from .store import check_file
from .wire import CliError, Http, Refusal, origin

UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
GRANT = re.compile(r"[A-Za-z0-9_-]{21}")
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
TOKEN = re.compile(r"aht_[A-Za-z0-9_-]{43}")
REASON = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class BindingCheck:
    status: str  # "ok" | "repin" | "broken"
    projects: frozenset[str] = frozenset()
    issuer: str | None = None
    sid: str | None = None
    grant_id: str | None = None


def has_pending_token_attempt(holder: dict) -> bool:
    pending = holder.get("pendingTokenAttempt")
    return isinstance(pending, dict) and matches(SECRET, pending.get("attemptId"))


def classify_hub_status(
    *,
    id_state: str | None,
    id_reason: str | None,
    hub_failed: bool,
    all_present: bool,
    all_named: bool,
) -> tuple[str, str | None]:
    """Single status classifier shared by Watcher.tick() and Manager.hub_states().

    When id_state is None (watcher background tick without ID polling), 'ok'
    reflects confirmed Hub grant standing across every saved project. When
    id_state is provided (explicit `launch list --check`), 'ok' requires both
    ID 'live' and Hub grant standing.
    """
    if id_state == "ended":
        return ("ended", id_reason)
    if id_state == "superseded":
        return ("superseded", None)
    if id_state == "recovering":
        return ("recovering", None)
    if hub_failed:
        return ("unreachable", None)
    if not all_present:
        return ("revoked", None)
    if not all_named:
        return ("renamed", None)
    if id_state is not None and id_state != "live":
        return ("unverified", None)
    return ("ok", None)


def matches(pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def plugin_origin(raw: str, *, harness: str | None = None) -> str:
    """File lookup only. Never send network requests to a rewritten authority."""
    u = urlsplit(origin(raw))
    if harness not in {"antigravity", "codex"} and u.hostname in {"localhost", "::1"}:
        return f"{u.scheme}://127.0.0.1" + (f":{u.port}" if u.port else "")
    # WHATWG URL (the readers) and Python must agree on the host. Don't
    # reinterpret trailing dots or noncanonical numeric/IP shorthand.
    host = u.hostname
    if ":" not in host:
        parts = host.split(".")
        if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in parts):
            raise CliError("Use a canonical Hub host for managed sessions.")
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", parts[-1]):
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise CliError("Use a canonical Hub IP address.") from None
    return raw


def _metadata_file(harness: str) -> str | None:
    if harness == "pi":
        return None
    if harness in {"antigravity", "codex"}:
        return "codex-identity.json"
    return "relay-identity.json"


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_private(path: Path, content: dict | str) -> None:
    # All callers hold the local mutation lock. A reader gets an entire
    # registration or receipt, never a partially written credential.
    temp = path.with_name(".tmp-" + uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(
                (
                    (
                        content
                        if isinstance(content, str)
                        else json.dumps(content, separators=(",", ":"), allow_nan=False)
                    )
                    + "\n"
                ).encode()
            )
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def require_dir(path: Path) -> None:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise CliError("Unsafe private session directory.")


def checked_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        check_file(fd)
    finally:
        os.close(fd)


class NativeState:
    def __init__(self, registry: Registry, spec: Spec):
        self.spec = spec
        self.root = registry.sessions / spec.native
        self.hub = plugin_origin(spec.hub, harness=spec.harness)
        self.host = urlsplit(self.hub).netloc
        if spec.harness == "pi" and not re.fullmatch(r"[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*", spec.project):
            raise CliError("Pi needs a canonical lowercase owner/slug made of letters, digits, underscores or hyphens.")
        self.key = spec.project.lower().replace("/", "--") + f"--t{spec.thread}"
        self.holder = self.root / "id" / "sessions" / spec.harness / spec.native / "holder.json"
        self.directory = self.root / "hub" / self.host / "sessions" / spec.native
        self.profile = self.directory / "grants" / self.key
        self.binding = self.directory / "binding.json"
        self.receipt = self.root / "join.json"  # private, transient, never read on wake
        self.ready = self.root / "verified.json"  # non-secret scope and issuer pin

    def dirs(self, *, new: bool) -> None:
        require_dir(self.root.parent)
        require_dir(self.root)
        if new and any(self.root.iterdir()):
            raise CliError("Session directory is not empty. Nothing was minted or overwritten.")
        for dest in (self.holder.parent, self.profile if new else self.directory / "grants"):
            parent = self.root
            for part in dest.relative_to(self.root).parts:
                child = parent / part
                if new:
                    child.mkdir(mode=0o700, exist_ok=False)
                    sync_dir(parent)
                require_dir(child)
                parent = child

    def fields(self):
        s = self.spec
        return {"key": self.key, "scope": "thread", "project": s.project, "thread": s.thread}

    def publish(self, agent: dict, issuer: str, sid: str, grant_id: str, token: str, lifetime: dict) -> None:
        # This session didn't exist before new. Never replace a bound grant,
        # copy another holder/cursor, or initialize a cursor on a wake.
        s, at = self.spec, stamp()
        fields = self.fields()
        grant = {
            **fields,
            "tokenFile": f"grants/{self.key}/token",
            "cursorFile": f"grants/{self.key}/cursor",
            "grantedAt": at,
        }
        binding = {
            "v": 2,
            "hub": self.hub,
            "hubHost": self.host,
            "harness": s.harness,
            "nativeSessionId": s.native,
            "agent": agent,
            "grants": [grant],
            "active": self.key,
            "createdAt": at,
            "updatedAt": at,
        }
        write_private(self.profile / "token", token)
        write_private(self.profile / "cursor", "0")
        if s.harness == "pi":
            grant["grantId"] = grant_id
            binding["identity"] = {"issuer": issuer}
        else:
            grant["id"] = grant_id
            fingerprint = digest(token)
            metadata = {
                **fields,
                **lifetime,
                "id": grant_id,
                "agentId": agent["id"],
                "fingerprint": fingerprint,
                "connectionId": fingerprint,
            }
            if s.harness == "claude-code":
                metadata["version"] = 2
            meta_name = _metadata_file(s.harness)
            assert meta_name is not None
            write_private(self.profile / meta_name, metadata)
        write_private(self.binding, binding)  # publish last, after all referenced files
        write_private(
            self.ready,
            {
                "v": 1,
                "issuer": issuer,
                "sid": sid,
                "grantId": grant_id,
                "hub": s.hub,
                "agentId": agent["id"],
                "nativeSessionId": s.native,
                "role": s.role,
            },
        )
        self.receipt.unlink()
        sync_dir(self.root)

    def _read_verified_parts(self, agent_id: str) -> tuple[dict, dict, dict, dict[str, str], frozenset[str]]:
        """Validate private dirs, pin, holder, binding and grant files.

        Does not require holder.sid == pin.sid or matching initial grantId;
        callers compare those to distinguish 'ok' from 'repin'.
        """
        s = self.spec
        self.dirs(new=False)
        pin, holder, binding = (json.loads(read_private(p)) for p in (self.ready, self.holder, self.binding))
        agent = {"id": agent_id, "name": s.name}
        if (
            not matches(UUID, agent_id)
            or pin.get("v") != 1
            or pin.get("hub") != s.hub
            or pin.get("nativeSessionId") != s.native
            or pin.get("agentId") != agent_id
            or pin.get("role") != s.role
            or not matches(GRANT, pin.get("grantId"))
            or origin(pin["issuer"]) != pin["issuer"]
            or not matches(UUID, pin.get("sid"))
            or holder.get("v") != 1
            or holder.get("issuer") != pin["issuer"]
            or not matches(UUID, holder.get("sid"))
            or holder.get("services", {}).get("hub") != s.hub
            or holder.get("agent") != agent
            or holder.get("harness") != s.harness
            or holder.get("nativeSessionId") != s.native
            or not matches(SECRET, holder.get("refreshToken"))
            or not matches(re.compile("[0-9a-f]{64}"), holder.get("claimDigest"))
            or binding.get("v") != 2
            or binding.get("agent") != agent
            or binding.get("nativeSessionId") != s.native
            or binding.get("harness") != s.harness
            or binding.get("hub") != self.hub
            or binding.get("hubHost") != self.host
            or s.harness == "pi"
            and binding.get("identity", {}).get("issuer") != pin["issuer"]
        ):
            raise ValueError
        by_key: dict[str, str] = {}
        ids, projects = set(), set()
        grants = binding["grants"]
        if not isinstance(grants, list) or not 1 <= len(grants) <= 256:
            raise ValueError
        for g in grants:
            project, scope, thread = g["project"], g["scope"], g["thread"]
            project_path(project)
            if (
                scope not in {"thread", "project"}
                or scope == "project"
                and thread is not None
                or scope == "thread"
                and (type(thread) is not int or not 1 <= thread <= 2147483647)
            ):
                raise ValueError
            key = project.lower().replace("/", "--") + (f"--t{thread}" if scope == "thread" else "")
            gid = g["grantId" if s.harness == "pi" else "id"]
            if (
                not matches(GRANT, gid)
                or gid in ids
                or key in by_key
                or g.get("key") != key
                or g.get("tokenFile") != f"grants/{key}/token"
                or g.get("cursorFile") != f"grants/{key}/cursor"
            ):
                raise ValueError
            profile = self.directory / "grants" / key
            require_dir(profile)
            meta_name = _metadata_file(s.harness)
            required_files = ["token", "cursor"] if meta_name is None else ["token", "cursor", meta_name]
            for name in required_files:
                checked_file(profile / name)
            by_key[key] = gid
            ids.add(gid)
            projects.add(project)
        if binding["active"] not in by_key:
            raise ValueError
        return pin, holder, binding, by_key, frozenset(projects)

    def inspect(self, agent_id: str) -> BindingCheck:
        """Inspect local session binding without mutating files or contacting services."""
        try:
            pin, holder, _binding, by_key, projects = self._read_verified_parts(agent_id)
        except (CliError, OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError):
            return BindingCheck("broken")
        sid_ok = holder["sid"] == pin["sid"]
        if self.key in by_key:
            next_gid = by_key[self.key]
            grant_ok = next_gid == pin["grantId"]
        else:
            next_gid = pin["grantId"]
            grant_ok = pin["grantId"] not in by_key.values()
        status = "ok" if sid_ok and grant_ok else "repin"
        return BindingCheck(
            status=status,
            projects=projects,
            issuer=pin["issuer"],
            sid=holder["sid"],
            grant_id=next_gid,
        )

    def confirm(self, agent_id: str) -> frozenset[str]:
        """Check the original holder, not an immutable membership list. The Hub
        decides current standing. Local project names are only where to ask it.
        """
        check = self.inspect(agent_id)
        if check.status != "ok":
            raise CliError("Missing or mismatched verified session binding. No new claim, token use or session start.")
        return check.projects

    def holder_status(
        self,
        agent_id: str,
        http: Http,
        expected_issuer: str,
        *,
        expected_sid: str | None = None,
        allow_repin: bool = False,
        sleep=time.sleep,
    ) -> tuple[str, str | None]:
        """Read-only ID holder status check via POST /api/holder-status.

        Never rotates or writes holder.json. Requires expected_issuer and only
        contacts that configured ID origin. Returns (status, reason) where
        status is 'live', 'ended', 'recovering', 'superseded', or 'unknown'.
        Retries once if a live plugin rotated refreshToken on disk between reads.
        """
        try:
            target_issuer = origin(expected_issuer)
            pin, holder, _, by_key, _ = self._read_verified_parts(agent_id)
        except (CliError, OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError):
            return ("unknown", None)
        issuer = pin["issuer"]
        if issuer != target_issuer:
            return ("unknown", None)
        if expected_sid is not None and holder["sid"] != expected_sid:
            return ("unknown", None)
        if not allow_repin:
            sid_ok = holder["sid"] == pin["sid"]
            grant_ok = (
                (by_key[self.key] == pin["grantId"]) if self.key in by_key else (pin["grantId"] not in by_key.values())
            )
            if not (sid_ok and grant_ok):
                return ("unknown", None)
        current_holder = holder
        token = holder["refreshToken"]
        for attempt in range(2):
            try:
                data = http.request("ID", issuer, "/api/holder-status", body={"refreshToken": token})
            except (Refusal, CliError, OSError):
                return ("unknown", None)
            ended = data.get("ended")
            if ended is True:
                raw_reason = data.get("reason")
                reason = raw_reason if isinstance(raw_reason, str) and REASON.fullmatch(raw_reason) else None
                return ("ended", reason)
            if ended is False:
                current = data.get("current")
                if current is True:
                    return ("live", None)
                if current is False:
                    if attempt == 0:
                        sleep(0.25)
                        try:
                            _, fresh_holder, _, _, _ = self._read_verified_parts(agent_id)
                        except (CliError, OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError):
                            return (
                                ("recovering", None)
                                if has_pending_token_attempt(current_holder)
                                else ("superseded", None)
                            )
                        if fresh_holder["sid"] != holder["sid"]:
                            return ("unknown", None)
                        current_holder = fresh_holder
                        if fresh_holder["refreshToken"] != token:
                            token = fresh_holder["refreshToken"]
                            continue
                    if has_pending_token_attempt(current_holder):
                        return ("recovering", None)
                    return ("superseded", None)
                return ("unknown", None)
            return ("unknown", None)
        return ("unknown", None)

    def repin(self, agent_id: str, http: Http, expected_issuer: str) -> tuple[bool, frozenset[str]]:
        """Verify a reconnected session for the same agent/issuer/hub/native session
        with AgentsAnd ID (read-only) and update verified.json atomically.
        """
        check = self.inspect(agent_id)
        if check.status == "broken" or not check.issuer or not check.sid or not check.grant_id:
            raise CliError(
                "Missing or mismatched session binding. Only a reconnected session for this exact agent, issuer, and Hub can be repinned."
            )
        if check.issuer != origin(expected_issuer):
            raise CliError("This session belongs to a different AgentsAnd ID origin; no status request was sent.")
        id_state, reason = self.holder_status(agent_id, http, expected_issuer, expected_sid=check.sid, allow_repin=True)
        if id_state == "ended":
            suffix = f" ({reason})" if reason else ""
            raise CliError(
                f"AgentsAnd ID reports this session has ended{suffix}. Claim a fresh Reconnect link inside the agent session first."
            )
        if id_state == "recovering":
            raise CliError(
                "Saved session has an interrupted token rotation pending recovery; open the session so it can finish recovery."
            )
        if id_state == "superseded":
            raise CliError(
                "Saved session token was superseded by another session. Claim a fresh Reconnect link inside the agent session first."
            )
        if id_state != "live":
            raise CliError("Could not confirm the session with AgentsAnd ID. Retry when ID is reachable.")
        post = self.inspect(agent_id)
        if post.status == "broken" or post.sid != check.sid or post.grant_id != check.grant_id:
            raise CliError("Session binding changed while verifying with AgentsAnd ID; will retry.")
        changed = post.status == "repin"
        if changed:
            s = self.spec
            write_private(
                self.ready,
                {
                    "v": 1,
                    "issuer": check.issuer,
                    "sid": check.sid,
                    "grantId": check.grant_id,
                    "hub": s.hub,
                    "agentId": agent_id,
                    "nativeSessionId": s.native,
                    "role": s.role,
                },
            )
        return changed, post.projects
