"""Managed new and local lifecycle. No lifecycle command imports an existing session."""

import json
import os
import shutil
import stat
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from .hub import CODE, Hub
from .managed import Entry, Registry, Spec, read_private
from .native_state import UUID, BindingCheck, classify_hub_status, matches, sync_dir
from .runner import Runner
from .wire import CliError, Http


class Manager:
    def __init__(
        self,
        registry: Registry,
        runner: Runner,
        cap: int,
        *,
        report_places: Callable[[str | None], None] = lambda _: None,
        wake_cooldown_seconds: int = 120,
    ):
        self.registry, self.runner, self.cap = registry, runner, cap
        self.report_places = report_places
        self.wake_cooldown_seconds = wake_cooldown_seconds

    def room(self):
        # Exclusive registry mutation spans both this check and start.
        if (
            sum(
                self.runner.running(row.spec) for row in self.registry.entries() if row.phase in {"starting", "running"}
            )
            >= self.cap
        ):
            raise CliError("At the configured running limit. No new session was started.")

    def _start(self, row: Entry) -> Entry:
        self.registry.set(row, phase="starting")  # After a crash, check the named server, don't create another.
        instance = self.runner.start(row.spec, resume=row.started)
        return self.registry.set(row, phase="running", started=True, instance=instance)

    def new(
        self,
        hub: Hub | None = None,
        join: Callable[[Registry, Hub, Spec], str] | None = None,
        *,
        name: str,
        harness: str,
        directory: str,
        model: str | None,
        project: str | None = None,
        thread: int | None = None,
        role: str | None = None,
        account: str = "default",
    ) -> Entry:
        if (project is None) != (thread is None):
            raise CliError(
                "Pass both --project and --thread to join a Hub thread, or omit both for a standalone local session."
            )
        standalone = project is None and thread is None
        if standalone:
            if role is not None:
                raise CliError("--role requires --project and --thread.")
            hub_origin = None
            effective_role = None
        else:
            if hub is None or join is None:
                raise CliError("Hub configuration is required to join a Hub thread.")
            hub_origin = hub.auth.hub
            effective_role = "write" if role is None else role
        with self.registry.mutation():
            profile = self.runner.profile_id(harness, account) if account != "default" else None
            probe = Spec(
                name,
                str(uuid.uuid4()),
                harness,
                hub_origin,
                project,
                thread,
                effective_role,
                directory,
                model,
                account,
                profile,
            )
            self.runner.preflight(probe)
            self.room()
            if any(r.spec.name == name for r in self.registry.entries()):
                suffix = "No session was started." if standalone else "No invitation was minted."
                raise CliError(f"A managed entry already has that name. {suffix}")
            allocate = getattr(self.runner, "allocate_native", None)
            if callable(allocate):
                allocated = allocate(probe)
                spec = allocated if isinstance(allocated, Spec) else replace(probe, native=allocated)
            else:
                spec = probe
            row = self.registry.reserve(spec)
            if not standalone:
                assert hub is not None and join is not None
                try:
                    aid = join(self.registry, hub, spec)
                    row = self.registry.set(row, phase="ready", agent_id=aid)
                except BaseException:
                    # Keep private receipts. No automatic re-mint or start after an ambiguous join.
                    self.registry.set(row, phase="unconfirmed")
                    raise
            row = self._start(row)
        if not row.spec.standalone:
            self.report_places(row.spec.name)  # never hold the registry lock across an optional report
        return row

    def wake(self, name: str) -> Entry:
        with self.registry.mutation():
            row = self.registry.get(name)
            if not row.spec.standalone and not row.agent_id:
                raise CliError("Join was not confirmed. Inspect the Hub request or grant; not starting a session.")
            if self.runner.running(row.spec):
                row = self.registry.set(row, phase="running", started=True)
            else:
                if row.phase == "starting" and not row.started:
                    raise CliError("First start was interrupted. Verify its transcript before choosing how to retry.")
                self.runner.preflight(row.spec)
                if not row.spec.standalone:
                    assert row.agent_id is not None
                    self.runner.confirm_binding(row.spec, row.agent_id)
                self.room()
                row = self._start(row)
        if not row.spec.standalone:
            self.report_places(name)
        return row

    def auto_wake(self, expected: Entry, projects: frozenset[str], now: int) -> bool:
        """Recheck the snapshot under the same lock as stop/forget/other starts.
        Bound repeated wake attempts across watcher restarts and reserve budget
        before launching. An ambiguous start stays 'starting', not retryable.
        """
        with self.registry.mutation():
            row = self.registry.get(expected.spec.name)
            if row != expected or row.phase != "asleep" or not row.started or not row.agent_id:
                return False
            if self.runner.running(row.spec):
                return False
            if self.runner.confirm_binding(row.spec, row.agent_id) != projects:
                return False
            count = row.auto_count if now // 86400 == row.auto_at // 86400 else 0
            if count >= 48:
                raise CliError("Work is waiting. The daily limit of 48 automatic wakes resets at 00:00 UTC.")
            if row.auto_at > now:
                raise CliError("Work is waiting. The last automatic wake is in the future; check the computer clock.")
            cooldown = self.wake_cooldown_seconds
            if cooldown and row.auto_at and now - row.auto_at < cooldown:
                until = datetime.fromtimestamp(row.auto_at + cooldown, UTC).strftime("%H:%M:%S UTC")
                span = f"{cooldown // 60}-minute" if cooldown % 60 == 0 else f"{cooldown}-second"
                raise CliError(f"Work is waiting. The {span} gap between automatic wakes ends at {until}.")
            self.runner.preflight(row.spec)
            self.room()
            self._start(self.registry.set(row, auto_at=now, auto_count=count + 1))
        self.report_places(row.spec.name)
        return True

    def recover(
        self,
        name: str | None = None,
        *,
        on_skip: Callable[[str, str], None] | None = None,
        standalone_names: set[str] | None = None,
    ) -> list[str]:
        """Mark verified running sessions whose tmux server is gone as asleep.

        Intended for reboot or crash recovery. Leaves live panes, stopped
        entries, and unconfirmed joins untouched.
        """
        recovered: list[str] = []
        with self.registry.mutation():
            rows = [self.registry.get(name)] if name is not None else self.registry.entries()
            for row in rows:
                if row.phase != "running" or not row.started or (not row.spec.standalone and not row.agent_id):
                    if name is not None:
                        raise CliError("Only a previously started running session can be recovered.")
                    continue
                try:
                    if self.runner.running(row.spec):
                        if name is not None:
                            raise CliError("Session is still running; nothing to recover.")
                        continue
                    if not row.spec.standalone:
                        assert row.agent_id is not None
                        self.runner.confirm_binding(row.spec, row.agent_id)
                except (CliError, OSError) as exc:
                    if name is not None:
                        raise
                    if on_skip is not None:
                        detail = str(exc) if isinstance(exc, CliError) else "Local storage unavailable."
                        on_skip(row.spec.name, detail)
                    continue
                self.registry.set(row, phase="asleep")
                if row.spec.standalone and standalone_names is not None:
                    standalone_names.add(row.spec.name)
                recovered.append(row.spec.name)
        return recovered

    def park(
        self,
        name: str,
        *,
        stopped: bool,
        expected: Entry | None = None,
        projects: frozenset[str] | None = None,
        stamp: bytes | None = None,
    ) -> Entry:
        with self.registry.mutation():
            row = self.registry.get(name)
            if expected is not None:
                if row != expected or row.phase != "running":
                    raise CliError("Managed session or its access changed; left alone.")
                access_changed = (
                    projects is not None
                    if row.spec.standalone
                    else (not row.agent_id or self.runner.confirm_binding(row.spec, row.agent_id) != projects)
                )
                if access_changed:
                    raise CliError("Managed session or its access changed; left alone.")
            if not row.spec.standalone and not row.agent_id:
                raise CliError("Cannot change the lifecycle of an unconfirmed join.")
            if self.runner.running(row.spec):
                if row.phase != "running" or not row.instance:
                    raise CliError("No verified running pane. Exit the harness normally first.")
                self.runner.close_idle(row.spec, row.instance, stamp)
            elif expected is not None:
                raise CliError("The session already exited; not enrolling it for automatic wake.")
            # running() confirmed absence, or close_idle() did after SIGTERM. We
            # still hold the mutation lock; no other launcher can start here.
            if row.phase == "starting" and not row.started:
                raise CliError("First start is unconfirmed. Inspect the session; leaving it untouched.")
            return self.registry.set(row, phase="stopped" if stopped else "asleep")

    def repin(self, name: str, http: Http, expected_issuer: str) -> tuple[Entry, bool, frozenset[str]]:
        """Re-verify and re-pin a session after an AgentsAnd ID Reconnect link."""
        with self.registry.mutation():
            row = self.registry.get(name)
            if row.spec.standalone:
                raise CliError("Standalone local session is not connected to AgentsAnd ID or Hub.")
            if not row.agent_id:
                raise CliError("Join was not confirmed. Inspect the Hub request or grant; nothing to repin.")
            changed, projects = self.runner.repin_binding(row.spec, row.agent_id, http, expected_issuer)
        self.report_places(name)
        return row, changed, projects

    def hub_states(
        self,
        *,
        watcher_agents: dict[str, dict[str, str]] | None = None,
        hub: Hub | None = None,
        live: bool = False,
    ) -> dict[str, tuple[str, str | None]]:
        """Return per-agent Hub/ID connection state: name -> (status, detail).

        Always inspects local binding pins without network I/O so stale pins
        (after a Reconnect link) and broken bindings surface immediately.
        When live=True and hub is provided, performs read-only ID holder-status
        and Hub waiting checks right now; otherwise overlays fresh watcher health.
        """
        inspect_fn = getattr(self.runner, "inspect_binding", None)
        holder_fn = getattr(self.runner, "holder_status", None)
        states: dict[str, tuple[str, str | None]] = {}
        ok_rows: list[tuple[Entry, frozenset[str]]] = []
        for row in self.registry.entries():
            name = row.spec.name
            if row.spec.standalone:
                states[name] = ("local", None)
                continue
            if not row.agent_id or row.phase in {"joining", "unconfirmed"}:
                states[name] = ("unconfirmed", None)
                continue
            if callable(inspect_fn):
                check: BindingCheck = inspect_fn(row.spec, row.agent_id)
                if check.status == "repin":
                    states[name] = ("repin", None)
                    continue
                if check.status != "ok":
                    states[name] = ("broken", None)
                    continue
                projects = check.projects
            else:
                try:
                    projects = self.runner.confirm_binding(row.spec, row.agent_id)
                except (CliError, OSError):
                    states[name] = ("broken", None)
                    continue
            ok_rows.append((row, projects))

        if live and hub is not None:
            if not ok_rows:
                return states
            groups: dict[str, list[Entry]] = defaultdict(list)
            for row, projects in ok_rows:
                if row.spec.hub == hub.auth.hub:
                    for project in sorted(projects):
                        groups[project].append(row)
            answered: dict[tuple[str, str], str] = {}
            failed_projects: set[str] = set()
            for project, project_rows in groups.items():
                for i in range(0, len(project_rows), 50):
                    batch = project_rows[i : i + 50]
                    try:
                        values = hub.waiting(project, [r.agent_id for r in batch])
                    except (CliError, OSError):
                        failed_projects.add(project)
                        continue
                    for value in values:
                        answered[project, value["id"]] = value["name"]
            expected_issuer = getattr(hub.auth, "issuer", None)
            for row, projects in ok_rows:
                name = row.spec.name
                if callable(holder_fn) and isinstance(expected_issuer, str) and expected_issuer:
                    id_state, id_reason = holder_fn(row.spec, row.agent_id, hub.auth.http, expected_issuer)
                else:
                    id_state, id_reason = ("unknown", None)
                if row.spec.hub != hub.auth.hub and id_state not in {"ended", "superseded", "recovering"}:
                    states[name] = ("unchecked", None)
                    continue
                found_names = [answered.get((p, row.agent_id)) for p in projects]
                states[name] = classify_hub_status(
                    id_state=id_state,
                    id_reason=id_reason,
                    hub_failed=any(p in failed_projects for p in projects),
                    all_present=all(found is not None for found in found_names),
                    all_named=all(found == name for found in found_names),
                )
            return states

        cached = watcher_agents or {}
        for row, _ in ok_rows:
            name = row.spec.name
            entry = cached.get(name)
            if not isinstance(entry, dict):
                states[name] = ("unchecked", None)
                continue
            status = entry.get("status")
            detail = entry.get("detail") if isinstance(entry.get("detail"), str) else None
            if status in {
                "ok",
                "ended",
                "recovering",
                "superseded",
                "revoked",
                "renamed",
                "unverified",
                "unreachable",
                "repin",
                "broken",
            }:
                states[name] = (status, detail)
            else:
                states[name] = ("unchecked", None)
        return states

    def list(self):
        for row in self.registry.entries():
            phase = row.phase
            if phase in {"starting", "running"}:
                phase = (
                    "running" if self.runner.running(row.spec) else ("exited" if row.started else "start-unconfirmed")
                )
            yield row.spec.name, row.spec.harness, phase, row.spec.project, row.spec.thread

    def remove(self, name: str) -> dict:
        """Remove an inactive managed agent's entry and its local session login folder.

        Never removes remote Hub/ID access or harness conversation transcripts.
        If the join never confirmed, extracts only non-secret identifiers (request
        code and/or agent ID) from join.json before deleting the folder.
        """
        with self.registry.mutation():
            row = self.registry.get(name)
            self.runner.require_exited(row.spec)
            session_dir = self.registry.sessions / row.spec.native
            unconfirmed: dict | None = None
            if row.phase in {"joining", "unconfirmed"}:
                code = None
                agent_id = None
                try:
                    receipt = json.loads(read_private(session_dir / "join.json"))
                    if isinstance(receipt, dict):
                        raw_code = receipt.get("code")
                        if matches(CODE, raw_code):
                            code = raw_code
                        raw_agent = receipt.get("agent")
                        if isinstance(raw_agent, dict) and matches(UUID, raw_agent.get("id")):
                            agent_id = raw_agent["id"]
                except (CliError, OSError, ValueError, RecursionError):
                    pass
                unconfirmed = {"phase": row.phase, "code": code, "agent_id": agent_id}
            if os.path.lexists(session_dir):
                st = session_dir.lstat()
                if (
                    not stat.S_ISDIR(st.st_mode)
                    or st.st_uid != os.getuid()
                    or session_dir.parent.resolve() != self.registry.sessions.resolve()
                ):
                    raise CliError("Unsafe private session directory; refusing to remove it.")
                shutil.rmtree(session_dir)
                sync_dir(self.registry.sessions)
            self.registry.delete(row.spec.name)
            return {"name": row.spec.name, "unconfirmed": unconfirmed, "standalone": row.spec.standalone}
