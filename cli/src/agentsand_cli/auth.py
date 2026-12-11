"""The computer acts as its owner. Its sign-in is independent of any Hub exchange."""

import re
import time
from collections.abc import Callable

from .machine import HUB_KEY, Pass, new_machine, proof
from .store import Store
from .wire import CliError, Http, Refusal, expiry, origin


class Auth:
    def __init__(
        self,
        store: Store,
        issuer: str,
        hub: str,
        *,
        explicit_key: str | None = None,
        http: Http | None = None,
        now=time.time,
        sleep=time.sleep,
    ):
        self.store, self.issuer, self.hub = store, origin(issuer), origin(hub)
        self.http, self.now, self.sleep = http or Http(), now, sleep
        if explicit_key is not None and not HUB_KEY.fullmatch(explicit_key):
            raise CliError("HUB_API_KEY is set but is not a valid personal key.")
        self.explicit_key = explicit_key

    def has_credentials(self) -> bool:
        """Return True if HUB_API_KEY is set or a saved machine sign-in marker exists on disk."""
        return self.explicit_key is not None or self.store.has_record()

    def _id(self, machine: dict, route: str, use: str, **fields) -> dict:
        if machine.get("issuer") != self.issuer:
            raise CliError("This machine is signed in to a different ID origin. No proof was sent.")
        return self.http.request(
            "ID", self.issuer, f"/api/machines/{route}", body={"proof": proof(machine, use, self.now()), **fields}
        )

    def _pass(self, machine: dict) -> Pass:
        try:
            data = self._id(machine, "token", "pass:hub", audience="hub")
        except Refusal as exc:
            if exc.code in {"ended", "expired"}:
                raise CliError(f"Machine {exc.code} at AgentsAnd ID. Run agentsand auth login.") from None
            raise
        return Pass.parse(data, machine, self.now())

    def login(
        self, name: str, approve: Callable[[str, str, float], None], confirmed: Callable[[str, Pass, str], None]
    ) -> None:
        """The enrollment lock excludes another login/logout, not normal API use while typing a code."""
        with self.store.lock(enrollment=True):
            with self.store.lock() as vault:
                state, backend = vault.read()
                existing = state.get("machine")
                if existing and (existing.get("issuer"), existing.get("name")) != (self.issuer, name):
                    raise CliError("A different machine is signed in here. Log it out before replacing it.")
                pending = state.get("pending")
                if pending and (pending.get("issuer"), pending.get("name")) != (self.issuer, name):
                    raise CliError("A different enrollment is pending. Use its ID origin and name or run logout first.")
                machine = pending or new_machine(self.issuer, name)
                # Check storage and persist the private key BEFORE showing anything the owner can approve.
                if not pending:
                    state["pending"] = machine
                    vault.save(state, backend)
            live = None
            if pending:  # A previous process may have exited between approval and saving confirmation.
                try:
                    live = self._pass(machine)
                except Refusal as exc:
                    if exc.code != "invalid":
                        raise
            if live is None:
                request = self._id(machine, "requests", f"request:{name}", name=name)
                code = request.get("code")
                until = expiry(request.get("expiresAt"))
                if not isinstance(code, str) or not re.fullmatch(r"[A-Z2-7]{4}-[A-Z2-7]{4}", code):
                    raise CliError("ID returned an invalid approval code.")
                for attempt in range(3):
                    if until <= self.now():
                        raise CliError("Approval code expired. Run login again.")
                    approve(self.issuer + "/machines/approve", code, until)
                    try:
                        live = self._pass(machine)
                        break
                    except Refusal as exc:
                        if exc.code != "invalid" or attempt == 2:
                            raise
            assert live is not None
            with self.store.lock() as vault:
                state, backend = vault.read()
                if state.get("pending") != machine:
                    raise CliError("Pending enrollment changed. Nothing was overwritten.")
                state = {"machine": machine}
                vault.save(state, backend)  # Never roll this back because the Hub is unavailable or refused us.
                confirmed(name, live, backend)
                self._exchange(vault, state, backend, live)

    def _exchange(self, vault, state: dict, backend: str, live: Pass | None = None) -> str:
        machine = state["machine"]
        for attempt in range(2):
            live = live or self._pass(machine)
            if live.hub != self.hub:
                raise CliError(
                    "Configured Hub differs from the Hub registered at ID. No pass or bearer was sent there."
                )
            try:
                data = self.http.request("Hub", self.hub, "/api/v1/auth/exchange", body={"pass": live.token})
            except Refusal as exc:
                if attempt == 0 and exc.status == 401 and exc.code == "Invalid or expired machine pass.":
                    # The lock remains held: only this process may rotate this store's key.
                    self.sleep(1.1)
                    live = None
                    continue
                raise
            key = data.get("key")
            exp = expiry(data.get("expiresAt"))
            if not isinstance(key, str) or not HUB_KEY.fullmatch(key) or exp <= self.now():
                raise CliError("Hub returned an invalid or expired API key.")
            state["hub"] = {"origin": live.hub, "expiresAt": data["expiresAt"], "key": key}
            vault.save(state, backend)
            return key
        raise AssertionError("unreachable")

    def bearer(self, rejected: str | None = None) -> str:
        if self.explicit_key is not None:
            return self.explicit_key
        # Reread *inside* the lock and keep it through pass, exchange and durable cache write.
        with self.store.lock() as vault:
            state, backend = vault.read()
            machine = state.get("machine")
            if not machine:
                raise CliError("Not signed in. Run agentsand auth login or set HUB_API_KEY.")
            if machine.get("issuer") != self.issuer:
                raise CliError("The stored sign-in belongs to a different ID origin.")
            cached = state.get("hub") or {}
            key = cached.get("key")
            if (
                cached.get("origin") == self.hub
                and isinstance(key, str)
                and HUB_KEY.fullmatch(key)
                and key != rejected
                and expiry(cached.get("expiresAt")) - self.now() > 900
            ):
                return key
            return self._exchange(vault, state, backend)

    def identity(self) -> tuple[str, Pass, str] | None:
        with self.store.lock() as vault:
            state, backend = vault.read()
            machine = state.get("machine")
            return (machine["name"], self._pass(machine), backend) if machine else None

    def report_sessions(self, sessions: list[dict]) -> int | None:
        """Owner-machine authority only, at that machine's exact ID. Never send a Hub key or agent login."""
        if self.explicit_key is not None:
            return None  # An override can be a different Hub owner.
        with self.store.lock() as vault:
            state, _ = vault.read()
            machine = state.get("machine")
            if not machine:
                return None
            data = self._id(machine, "sessions", "sessions", sessions=sessions)
        count = data.get("recorded")
        if type(count) is not int or not 0 <= count <= len(sessions):
            raise CliError("ID did not confirm a valid place count.")
        return count

    def logout(self) -> bool:
        with self.store.lock(enrollment=True), self.store.lock() as vault:
            state, backend = vault.read()
            for slot in ("machine", "pending"):
                machine = state.get(slot)
                if machine:
                    try:
                        reply = self._id(machine, "end", "end")
                        if reply.get("ok") is not True:
                            raise CliError("ID did not confirm sign-out. Local credential retained; retry logout.")
                    except Refusal as exc:
                        if exc.code != "ended" and not (slot == "pending" and exc.code == "invalid"):
                            raise
            if state:
                vault.clear(backend)
            return bool(state)
