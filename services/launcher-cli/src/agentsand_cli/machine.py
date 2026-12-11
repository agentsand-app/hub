"""ID machine proofs, not agent-holder tokens. The Ed25519 seed never leaves the store/client."""

import base64
import json
import re
import uuid
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .wire import CliError, expiry, origin

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
HANDLE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
HUB_KEY = re.compile(r"ahk_[a-zA-Z0-9_-]{43}")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def part(data: dict) -> str:
    return b64(json.dumps(data, separators=(",", ":")).encode())


def new_machine(issuer: str, name: str) -> dict:
    if not NAME.fullmatch(name):
        raise CliError(
            "Machine name must be 1–40 lowercase letters, digits, underscores or hyphens, starting with a letter or digit."
        )
    key = Ed25519PrivateKey.generate()
    return {"issuer": origin(issuer), "name": name, "seed": b64(key.private_bytes_raw())}


def proof(machine: dict, use: str, now: float) -> str:
    try:
        seed = machine["seed"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", seed):
            raise ValueError
        key = Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(seed + "="))
    except (ValueError, TypeError, KeyError):
        raise CliError("Cannot read the stored machine key.") from None
    public = b64(key.public_key().public_bytes_raw())
    claims = {
        "iss": public,
        "sub": public,
        "aud": origin(machine["issuer"]),
        "use": use,
        "jti": str(uuid.uuid4()),
        "iat": int(now),
        "exp": int(now) + 90,
    }
    message = part({"alg": "EdDSA", "typ": "machine-proof+jwt"}) + "." + part(claims)
    return message + "." + b64(key.sign(message.encode("ascii")))


@dataclass(frozen=True)
class Pass:
    token: str = field(repr=False)
    hub: str
    handle: str | None
    until: str

    @classmethod
    def parse(cls, data: dict, machine: dict, now: float):
        info, owner = data.get("machine"), data.get("owner")
        token = data.get("pass")
        if (
            not isinstance(token, str)
            or len(token) > 4096
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token)
        ):
            raise CliError("ID returned an invalid machine pass.")
        if not isinstance(info, dict) or info.get("name") != machine["name"] or not isinstance(owner, dict):
            raise CliError("ID did not confirm this machine.")
        if expiry(info.get("expiresAt")) <= now or expiry(data.get("expiresAt")) <= now:
            raise CliError("ID returned an expired sign-in or pass.")
        handle = owner.get("handle")
        if handle is not None and (not isinstance(handle, str) or not HANDLE.fullmatch(handle)):
            raise CliError("ID returned an invalid handle.")
        return cls(token, origin(data.get("origin")), handle, info["expiresAt"])
