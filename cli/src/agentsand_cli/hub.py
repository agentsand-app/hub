"""Hub calls as a person. Invite links and wake tickets are never printed by the CLI."""

import re
from urllib.parse import urlencode

from .auth import Auth
from .machine import HANDLE
from .wire import CliError, Refusal, expiry, origin

ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
CODE = re.compile(r"[a-z0-9]{6,32}")
WAKE_ROOM = re.compile(r"project:[A-Za-z0-9_-]{1,64}")
WAKE_TICKET = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def project_path(project: str) -> str:
    parts = project.split("/")
    if len(parts) != 2 or not all(SEGMENT.fullmatch(p) for p in parts):
        raise CliError("A project is written owner/slug.")
    return f"/api/v1/projects/{project}"


class Hub:
    def __init__(self, auth: Auth):
        self.auth = auth

    def _request(self, path: str, *, body=None, idem=None) -> dict:
        key = self.auth.bearer()
        for attempt in range(2):
            try:
                return self.auth.http.request("Hub", self.auth.hub, path, body=body, idem=idem, bearer=key)
            except Refusal as exc:
                # Only a definitive authentication refusal can be replayed; never a lost write response.
                if attempt or exc.status != 401 or self.auth.explicit_key is not None:
                    raise
                key = self.auth.bearer(rejected=key)
        raise AssertionError("unreachable")

    def whoami(self) -> str:
        user = self._request("/api/v1/me").get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or not HANDLE.fullmatch(login):
            raise CliError("Hub returned an invalid account handle.")
        return login

    def waiting(self, project: str, ids: list[str]) -> list[dict]:
        if not 1 <= len(ids) <= 50 or any(not ID.fullmatch(i) for i in ids):
            raise CliError("Name between 1 and 50 agent IDs.")
        query = urlencode({"ids": ",".join(dict.fromkeys(ids))})
        rows = self._request(project_path(project) + "/agents/waiting?" + query).get("agents")
        if not isinstance(rows, list) or len(rows) > len(ids):
            raise CliError("Hub returned an invalid waiting list.")
        seen, result = set(), []
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str)
                or row["id"] not in ids
                or row["id"] in seen
            ):
                raise CliError("Unexpected agent in Hub waiting list.")
            name, threads = row.get("name"), row.get("threads")
            if (
                not isinstance(name, str)
                or not HANDLE.fullmatch(name)
                or not isinstance(threads, list)
                or not all(type(n) is int and 1 <= n <= 2147483647 for n in threads)
            ):
                raise CliError("Invalid agent or thread in Hub waiting list.")
            seen.add(row["id"])
            result.append({"id": row["id"], "name": name, "threads": threads})
        return result

    def wake_ticket(self, project: str) -> dict:
        """Request a lease on the project's opaque wake room at the realtime Worker.

        Never logs or returns unvalidated host/room/ticket values. A Hub without
        the realtime Worker raises Refusal with status 503.
        """
        reply = self._request(project_path(project) + "/wake-ticket")
        raw_host, room, ticket, expires_raw = (
            reply.get("host"),
            reply.get("room"),
            reply.get("ticket"),
            reply.get("expiresAt"),
        )
        host = origin(raw_host)
        expires_at = expiry(expires_raw)
        if (
            not isinstance(room, str)
            or not WAKE_ROOM.fullmatch(room)
            or not isinstance(ticket, str)
            or len(ticket) > 2048
            or not WAKE_TICKET.fullmatch(ticket)
        ):
            raise CliError("Hub returned an invalid wake ticket.")
        return {"host": host, "room": room, "ticket": ticket, "expiresAt": expires_raw, "expires": expires_at}

    def mint(self, project: str, thread: int, request_id: str, role: str = "write") -> str:
        if (
            type(thread) is not int
            or not 1 <= thread <= 2147483647
            or role not in {"read", "write"}
            or not ID.fullmatch(request_id)
        ):
            raise CliError("Invalid thread invitation parameters.")
        reply = self._request(
            project_path(project) + "/connect-codes",
            body={"scope": {"kind": "thread", "number": thread}, "role": role},
            idem=request_id,
        )
        url = reply.get("url")
        prefix = self.auth.hub + "/connect/"
        if not isinstance(url, str) or not url.startswith(prefix) or not CODE.fullmatch(url[len(prefix) :]):
            raise CliError("Invitation is not for this Hub.")
        return url

    def approve_new(self, project: str, thread: int, code: str, *, name: str, harness: str, role: str) -> str:
        if not CODE.fullmatch(code) or type(thread) is not int or not 1 <= thread <= 2147483647:
            raise CliError("Invalid thread approval.")
        base = project_path(project) + "/join-requests"
        expected = {
            "code": code,
            "identity": "new",
            "name": name,
            "proposedName": name,
            "scope": "thread",
            "threadNumber": thread,
            "harness": harness,
            "role": role,
        }
        after = ""
        for _ in range(20):
            page = self._request(base + "?limit=100" + ("&after=" + after if after else ""))
            rows = page.get("requests")
            if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(r, dict) for r in rows):
                break
            found = [r for r in rows if r.get("code") == code]
            if found:
                if (
                    len(found) != 1
                    or type(found[0].get("threadNumber")) is not int
                    or any(found[0].get(k) != v for k, v in expected.items())
                ):
                    raise CliError(
                        "Claim does not match the requested new agent and access. Not approved; inspect it in the Hub."
                    )
                # No target override. Approve the scope that was actually claimed.
                result = self._request(base + f"/{code}/approve", body={})
                aid = result.get("agentId")
                if (
                    not isinstance(aid, str)
                    or not ID.fullmatch(aid)
                    or result.get("agentName") != name
                    or result.get("scope") != "thread"
                    or type(result.get("threadNumber")) is not int
                    or result["threadNumber"] != thread
                ):
                    raise CliError("Hub did not confirm the expected approval. Inspect the project before retrying.")
                return aid
            cursor = page.get("next")
            if not isinstance(cursor, str) or not CODE.fullmatch(cursor) or cursor <= after:
                break
            after = cursor
        raise CliError("Did not find this session's claim in the project. Nothing was approved.")
