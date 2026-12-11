"""Tell the owner's ID the last place a managed session ran, not that it is online."""

import json
import re
from collections.abc import Callable, Iterable, Iterator

from .auth import Auth
from .managed import Entry, Registry, read_private
from .native_state import require_dir
from .wire import CliError

REPORT_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,79}")


def batches(places: Iterable[dict]) -> Iterator[list[dict]]:
    """Leave room for the fresh proof and envelope in ID's 8 KiB JSON limit."""
    batch = []
    for place in places:
        if batch and (len(batch) >= 20 or len(json.dumps([*batch, place], separators=(",", ":"))) > 6000):
            yield batch
            batch = []
        batch.append(place)
    if batch:
        yield batch


class PlaceReporter:
    def __init__(self, registry: Registry, auth: Auth, warn: Callable[[str], None]):
        self.registry, self.auth, self.warn = registry, auth, warn

    def enabled(self) -> bool:
        # A running watcher must respect a disabled or unreadable setting without a restart.
        return self.registry.config().get("tell_places") is True

    def place(self, row: Entry) -> dict | None:
        s = row.spec
        if (
            s.standalone
            or not row.started
            or not row.agent_id
            or row.phase not in {"running", "asleep"}
            or s.hub != self.auth.hub
        ):
            return None
        root = self.registry.sessions / s.native
        require_dir(self.registry.sessions)
        require_dir(root)
        # Use only the non-secret receipt from the successful join. Pin both
        # services to prevent disclosing a local folder to a different issuer.
        receipt = json.loads(read_private(root / "verified.json"))
        expected = {
            "v": 1,
            "issuer": self.auth.issuer,
            "hub": s.hub,
            "agentId": row.agent_id,
            "nativeSessionId": s.native,
        }
        if not isinstance(receipt, dict) or not all(receipt.get(k) == v for k, v in expected.items()):
            raise CliError("Unverified destination or session.")
        if len(s.directory.encode("utf-16-le")) > 1024:  # server uses JavaScript string length
            raise CliError("Working directory exceeds ID's place limit.")
        place = {
            "harness": s.harness,
            "nativeSessionId": s.native,
            "folder": s.directory,
            "account": s.account,
        }
        if s.model is not None and REPORT_MODEL.fullmatch(s.model):
            place["model"] = s.model
        return place

    def send(self, name: str | None = None) -> None:
        """Non-fatal after launch/wake and on watcher start. Never retry a request here."""
        try:
            if not self.enabled():
                return
            rows = [self.registry.get(name)] if name is not None else self.registry.entries()
            if all(r.spec.standalone for r in rows):
                return
            if self.auth.explicit_key is not None:
                self.warn("Place not reported: HUB_API_KEY overrides machine sign-in.")
                return
            places = []
            skipped = False
            for row in rows:
                try:
                    place = self.place(row)
                    if place is not None:
                        places.append(place)
                except (CliError, OSError, ValueError, RecursionError):
                    skipped = True
            if skipped:
                self.warn("Skipped a place with an unverified session, destination or folder.")
            for batch in batches(places):
                if not self.enabled():
                    return
                count = self.auth.report_sessions(batch)
                if count is None:
                    self.warn("Place not reported: this computer is not signed in to ID.")
                    return
                if count != len(batch):
                    self.warn("ID did not record every place. It accepts only this owner's current sessions.")
        except (CliError, OSError, ValueError, RecursionError):
            self.warn("Could not confirm the place report at ID. Local launch state was not changed by the report.")
