"""Credential-bearing requests: one explicit origin, no redirects or ambient auth."""

import http.client
import ipaddress
import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from . import cli_version


class CliError(Exception):
    """A diagnostic safe to show in a terminal (never includes a bearer or proof)."""


def origin(value: str) -> str:
    try:
        if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]+", value) or any(c in value for c in "?#\\@%"):
            raise ValueError
        u = urlsplit(value)
        host, port = u.hostname, u.port
        if not host or u.path not in ("", "/") or u.netloc.endswith(":"):
            raise ValueError
        if u.scheme != "https" and not (u.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}):
            raise ValueError
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host).compressed}]"
        elif not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError
        return f"{u.scheme}://{host}" + (f":{port}" if port not in (None, 443 if u.scheme == "https" else 80) else "")
    except (TypeError, ValueError):
        raise CliError(
            "Expected an HTTPS origin without credentials, path or query (HTTP is allowed only on loopback)."
        ) from None


def expiry(raw: object) -> float:
    try:
        dt = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        if dt is None or dt.tzinfo is None:
            raise ValueError
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        raise CliError("Invalid expiry in service response.") from None


# Refusal bodies are untrusted. Don't echo arbitrary text, command-line paths, certificates or tokens.
_ID_ERRORS = {"invalid", "forbidden", "expired", "ended", "conflict", "unauthenticated", "rate_limited", "unavailable"}
_HUB_ERRORS = {
    "Invalid or expired machine pass.": "Invalid or expired machine pass.",
    "This machine was signed out at AgentsAnd ID. Run agentsand auth login.": "Machine signed out at ID. Run agentsand auth login.",
    "This machine's Hub key was revoked. Run agentsand auth login again.": "Hub key revoked. Run agentsand auth login again.",
    "Sign in to the Hub in a browser once to finish creating your Hub account.": "Finish creating your Hub account in a browser.",
    "Too many signed-in machines hold live Hub keys (20 maximum).": "20 live machine keys; revoke an unused key.",
}


class Refusal(CliError):
    def __init__(self, service: str, status: int, reason: object = None, retry_after: str = ""):
        self.status = status
        self.retry_after = int(retry_after) if status == 429 and re.fullmatch(r"[0-9]{1,6}", retry_after) else None
        text = reason if isinstance(reason, str) else ""
        self.code = text if service == "ID" and text in _ID_ERRORS else _HUB_ERRORS.get(text, "")
        detail = self.code or ("Service unavailable." if status == 503 else "Request refused.")
        if self.retry_after is not None:
            detail += f" Retry after {self.retry_after}s."
        super().__init__(f"{service}: HTTP {status}. {detail}")


class Http:
    def request(
        self,
        service: str,
        at: str,
        path: str,
        *,
        body: dict | None = None,
        bearer: str | None = None,
        idem: str | None = None,
    ) -> dict:
        u = urlsplit(origin(at))
        if not path.startswith("/") or path.startswith("//") or any(ord(c) <= 32 for c in path):
            raise CliError("Invalid request path.")
        headers = {"Accept": "application/json"}
        version = cli_version()
        if version is not None:
            headers["User-Agent"] = f"agentsand-cli/{version}"
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
            headers["Content-Type"] = "application/json"
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        if idem is not None:
            headers["Idempotency-Key"] = idem
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port, timeout=15)
        try:
            conn.request("POST" if data is not None else "GET", path, body=data, headers=headers)
            response = conn.getresponse()
            if 300 <= response.status < 400:
                raise CliError(f"{service} returned a redirect; no credentials were forwarded.")
            raw = response.read(1_048_577)
            result = None
            if len(raw) <= 1_048_576:
                try:
                    result = json.loads(raw)
                except (ValueError, RecursionError):
                    pass
            if not 200 <= response.status < 300:
                raise Refusal(
                    service,
                    response.status,
                    result.get("error") if isinstance(result, dict) else None,
                    response.getheader("Retry-After", ""),
                )
            if not isinstance(result, dict):
                raise CliError(f"{service} returned an invalid or oversized JSON response.")
            return result
        except (http.client.HTTPException, OSError):
            raise CliError(f"{service} did not answer. No automatic replay was made.") from None
        finally:
            conn.close()
