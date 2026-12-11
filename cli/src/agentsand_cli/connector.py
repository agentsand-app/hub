"""Obtain the first holder for an owner-approved *new* native session.

The machine authenticates only mint/list/approve. All other requests below use
separate session authority and dial only the configured services. No SDK from
an installed plugin, credential import, existing-agent join or replacement.
"""

import base64
import json
import re
import secrets

from .hub import Hub
from .managed import Registry, Spec
from .native_state import (
    GRANT,
    SECRET,
    TOKEN,
    UUID,
    NativeState,
    digest,
    matches,
    write_private,
)
from .wire import CliError, expiry, origin


def _agent(data, agent: dict) -> bool:
    return isinstance(data, dict) and all(data.get(k) == v for k, v in agent.items())


def _target(data, spec):
    return (
        isinstance(data, dict)
        and data.get("scope") == "thread"
        and data.get("project") == spec.project
        and type(data.get("thread")) is int
        and data["thread"] == spec.thread
    )


def _one_thread(data, spec):
    rows = data.get("threads")
    return (
        isinstance(rows, list)
        and len(rows) == 1
        and isinstance(rows[0], dict)
        and rows[0].get("project") == spec.project
        and type(rows[0].get("number")) is int
        and rows[0]["number"] == spec.thread
    )


def _apps(result, hub):
    services = result.get("services")
    if (
        not isinstance(services, dict)
        or services.get("hub") != hub
        or any(not re.fullmatch("[a-z][a-z0-9-]{0,31}", k) or origin(v) != v for k, v in services.items())
    ):
        raise CliError("ID did not pin the configured Hub. No assertion was requested or exchanged.")
    out = {"services": services}
    via = result.get("via")
    if isinstance(via, str) and via in services:
        out["via"] = via
    if isinstance(result.get("connected"), list):
        connected = {s for s in result["connected"] if isinstance(s, str) and s in services}
        apps = {}
        for app in result["apps"] if isinstance(result.get("apps"), list) else []:
            name = app.get("id") if isinstance(app, dict) else None
            if not isinstance(name, str) or name not in services or name in apps:
                continue
            label = app.get("name")
            apps[name] = {
                "name": label if isinstance(label, str) and label.isprintable() and 0 < len(label) <= 80 else name,
                "reconnects": app.get("reconnects") is True,
            }
            if name == via and apps[name]["reconnects"]:
                connected.add(name)
        out.update(connected=sorted(connected), apps=apps)
    return out


def _assertion(reply: dict, holder: dict, now: float) -> str:
    """Transport consistency only. The Hub verifies the signature and current holder."""
    token = reply.get("assertion")
    try:
        if (
            not isinstance(token, str)
            or len(token) > 8192
            or not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII)
        ):
            raise ValueError
        hdr, data = (json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))) for p in token.split(".")[:2])
        if (
            hdr.get("alg") != "EdDSA"
            or hdr.get("typ") != "identity-assertion+jwt"
            or data.get("aud") != "hub"
            or data.get("iss") != holder["issuer"]
            or data.get("sub") != holder["agent"]["id"]
            or data.get("sid") != holder["sid"]
            or data.get("harness") != holder["harness"]
            or type(data.get("gen")) is not int
            or data["gen"] != 0
            or type(data.get("iat")) is not int
            or type(data.get("exp")) is not int
            or data["exp"] <= now
            or data["iat"] > now + 30
            or not 0 < data["exp"] - data["iat"] <= 300
            or expiry(reply.get("expiresAt")) != data["exp"]
        ):
            raise ValueError
    except (AttributeError, TypeError, ValueError, RecursionError, CliError):
        raise CliError(
            "ID assertion does not match this new session, Hub audience or validity window. No exchange was made."
        ) from None
    return token


def join_new(registry: Registry, hub: Hub, spec: Spec) -> str:
    # Called under the mutation lock after reserve(), before any harness starts.
    row = registry.get(spec.name)
    if row.phase != "joining" or row.spec != spec or spec.hub != hub.auth.hub:
        raise CliError("Refusing to join without a fresh reservation for this Hub and session.")
    state = NativeState(registry, spec)
    state.dirs(new=True)
    issuer, http, now = hub.auth.issuer, hub.auth.http.request, hub.auth.now
    request_id = secrets.token_urlsafe(24)  # Hub doesn't need the harness's native ID, even as an idempotency key.
    write_private(state.receipt, {"v": 1, "phase": "minting", "requestId": request_id})
    code = hub.mint(spec.project, spec.thread, request_id, spec.role).rsplit("/", 1)[1]
    nonce = secrets.token_urlsafe(32)
    receipt = {"v": 1, "phase": "claiming", "requestId": request_id, "code": code, "nonce": nonce}
    write_private(state.receipt, receipt)
    claimed = http(
        "Hub",
        spec.hub,
        "/api/connect/claim",
        body={"code": code, "name": spec.name, "harness": spec.harness, "nonce": nonce},
    )
    secret = claimed.get("claimSecret")
    if claimed.get("status") != "awaiting-approval" or not matches(SECRET, secret):
        raise CliError("Hub did not confirm this claim. Nothing was approved.")
    receipt.update(phase="awaiting", claimSecret=secret)
    write_private(state.receipt, receipt)  # before the owner authorizes anything
    aid = hub.approve_new(spec.project, spec.thread, code, name=spec.name, harness=spec.harness, role=spec.role)
    if not matches(UUID, aid):
        raise CliError("Approval returned an invalid agent id. Inspect the Hub before retrying.")
    agent = {"id": aid, "name": spec.name}
    pickup = http("Hub", spec.hub, "/api/connect/status/" + code, bearer=secret)
    first = pickup.get("firstHolderClaim")
    link = first.get("url") if isinstance(first, dict) else None
    prefix = issuer + "/claim#"
    gid = pickup.get("grantId")
    if (
        pickup.get("status") != "approved"
        or not _agent(pickup.get("agent"), agent)
        or not matches(GRANT, gid)
        or pickup.get("scope") != "thread"
        or pickup.get("project") != spec.project
        or not _one_thread(pickup, spec)
        or not isinstance(link, str)
        or not link.startswith(prefix)
        or not matches(SECRET, link[len(prefix) :])
        or expiry(first.get("expiresAt")) <= now()
    ):
        raise CliError("No valid first-holder pickup for this issuer, agent and thread. Nothing was sent to ID.")
    receipt = {
        "v": 1,
        "phase": "approved",
        "code": code,
        "agent": agent,
        "grantId": gid,
        "firstHolderClaim": first["url"],
    }
    write_private(state.receipt, receipt)  # the approved poll is one-shot
    nonce = secrets.token_urlsafe(32)
    attempt = state.holder.with_name("claim.json")
    write_private(attempt, {"digest": digest(link), "nonce": nonce, "startedAt": int(now() * 1000)})
    result = http(
        "ID",
        issuer,
        "/api/claim",
        body={"secret": link[len(prefix) :], "nonce": nonce, "harness": spec.harness, "nativeSessionId": spec.native},
    )
    if (
        not _agent(result.get("agent"), agent)
        or type(result["agent"].get("gen")) is not int
        or result["agent"]["gen"] != 0
        or not matches(UUID, result.get("sessionId"))
        or not matches(SECRET, result.get("refreshToken"))
    ):
        raise CliError("ID did not confirm the approved new agent. No exchange was made.")
    holder = {
        "v": 1,
        "issuer": issuer,
        "harness": spec.harness,
        "nativeSessionId": spec.native,
        "sid": result["sessionId"],
        "agent": agent,
        "claimDigest": digest(link),
        "refreshToken": result["refreshToken"],
        **_apps(result, spec.hub),
    }
    write_private(state.holder, holder)
    attempt.unlink()
    receipt = {"v": 1, "phase": "exchanging", "code": code, "agent": agent, "grantId": gid}
    write_private(state.receipt, receipt)  # drop spent pickup; keep rotation attempt even if ID's reply is lost
    token_attempt = {"audience": "hub", "attemptId": secrets.token_urlsafe(32)}
    write_private(state.holder, {**holder, "pendingTokenAttempt": token_attempt, "attemptAt": 0})
    rotated = http("ID", issuer, "/api/token", body={"refreshToken": holder["refreshToken"], **token_attempt})
    if not matches(SECRET, rotated.get("refreshToken")) or rotated["refreshToken"] == holder["refreshToken"]:
        raise CliError("ID did not supply a successor. The exact private attempt was retained; no replay or exchange.")
    holder["refreshToken"] = rotated["refreshToken"]
    write_private(state.holder, holder)  # successor is durable before a pass leaves this process
    exchanged = http(
        "Hub", spec.hub, "/api/agent/token/exchange", body={"assertion": _assertion(rotated, holder, now())}
    )
    grants = exchanged.get("grants")
    if (
        not _agent(exchanged.get("agent"), agent)
        or not isinstance(grants, list)
        or len(grants) != 1
        or not _target(grants[0], spec)
    ):
        raise CliError("Hub exchange did not return exactly the approved agent and thread grant.")
    g = grants[0]
    issued, until = expiry(g.get("issuedAt")), expiry(g.get("expiresAt"))
    if g.get("id") != gid or not matches(TOKEN, g.get("token")) or issued >= until or until <= now():
        raise CliError("Hub exchange returned an invalid or different grant. Nothing was bound.")
    lifetime = {k: g[k] for k in ("issuedAt", "expiresAt")}
    write_private(state.receipt, {**receipt, "phase": "verifying", "token": g["token"], **lifetime})
    me = http("Hub", spec.hub, "/api/agent/me", bearer=g["token"])
    if (
        not _target(me, spec)
        or not _one_thread(me, spec)
        or not _agent(me.get("agent"), {**agent, "harness": spec.harness})
    ):
        raise CliError("Hub did not verify the expected agent, harness and thread. No binding was published.")
    state.publish(agent, issuer, holder["sid"], gid, g["token"], lifetime)
    return aid
