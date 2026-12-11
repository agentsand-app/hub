"""WebSocket wake-room client for the Hub's realtime Party relay Worker.

Each project room receives opaque `{"kind": "wake"}` frames when something in
the project changed (no thread, text, or recipient). The launcher then asks the
Hub which sleeping agents have work waiting. Never logs tickets or raw Worker
URLs/errors.
"""

import json
import logging
import re
import ssl
import threading
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import ClientConnection, connect

from .wire import CliError, Refusal, expiry, origin

_SILENT_WS_LOG = logging.getLogger("agentsand_cli.wake_room.ws")
_SILENT_WS_LOG.addHandler(logging.NullHandler())
_SILENT_WS_LOG.propagate = False

OPENING_SECONDS = 10.0
MAX_RETRY_SECONDS = 60.0
ABSENT_RETRY_SECONDS = 30 * 60.0
STABLE_OPEN_SECONDS = 60.0
PING_INTERVAL_SECONDS = 20.0
PING_TIMEOUT_SECONDS = 20.0

_MAX_FRAME_BYTES = 65_536
_ROOM_RE = re.compile(r"project:[A-Za-z0-9_-]{1,64}")
_TICKET_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class WakeError(Exception):
    """Internal wake-room transport error (never includes tickets or URLs)."""


class WebSocketClient:
    """Thin, bounded wrapper around `websockets.sync.client.connect` with ping/pong keepalive."""

    def __init__(
        self,
        host: str,
        room: str,
        ticket: str,
        *,
        timeout: float = OPENING_SECONDS,
        ping_interval: float = PING_INTERVAL_SECONDS,
        ping_timeout: float = PING_TIMEOUT_SECONDS,
        close_timeout: float = 2.0,
    ):
        validated_host = origin(host)
        if not isinstance(room, str) or not _ROOM_RE.fullmatch(room):
            raise WakeError("invalid room")
        if not isinstance(ticket, str) or len(ticket) > 2048 or not _TICKET_RE.fullmatch(ticket):
            raise WakeError("invalid ticket")
        u = urlsplit(validated_host)
        scheme = "wss" if u.scheme == "https" else "ws"
        uri = f"{scheme}://{u.netloc}/parties/main/{room}?ticket={ticket}"
        self._lock = threading.Lock()
        self._cm = None
        self._conn: ClientConnection | None = None
        try:
            cm = connect(
                uri,
                ssl=ssl.create_default_context() if scheme == "wss" else None,
                proxy=None,
                open_timeout=timeout,
                ping_interval=ping_interval,
                ping_timeout=ping_timeout,
                close_timeout=close_timeout,
                max_size=_MAX_FRAME_BYTES,
                max_queue=16,
                logger=_SILENT_WS_LOG,
            )
            self._conn = cm.__enter__()
            self._cm = cm
        except (WebSocketException, OSError, TimeoutError, ValueError):
            raise WakeError("connect failed") from None

    def recv_text(self) -> str | None:
        """Read the next text message; returns None on close or raises WakeError on transport failure."""
        while True:
            with self._lock:
                conn = self._conn
            if conn is None:
                return None
            try:
                msg = conn.recv()
            except ConnectionClosed:
                return None
            except (WebSocketException, OSError, TimeoutError):
                raise WakeError("read failed") from None
            if isinstance(msg, str):
                return msg

    def close(self) -> None:
        with self._lock:
            cm = self._cm
            conn = self._conn
            self._cm = None
            self._conn = None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except (WebSocketException, OSError):
                pass
        elif conn is not None:
            try:
                conn.close()
            except (WebSocketException, OSError):
                pass


class WakeRoom:
    """Manages one project's wake-room lease and WebSocket lifecycle.

    Non-blocking `step()` advances connections, half-life renewals, open
    timeouts, and exponential backoff retries. Actual socket I/O runs on a
    daemon thread per connection generation.
    """

    def __init__(
        self,
        request_ticket: Callable[[], dict],
        *,
        on_wake: Callable[[], None] = lambda: None,
        on_change: Callable[[str], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        connect_fn: Callable[[str, str, str, float], WebSocketClient] | None = None,
    ):
        self._request_ticket = request_ticket
        self._on_wake = on_wake
        self._on_change = on_change
        self._clock = clock
        self._wall = wall
        self._connect_fn = connect_fn or (
            lambda host, room, ticket, timeout: WebSocketClient(host, room, ticket, timeout=timeout)
        )
        self._lock = threading.Lock()
        self._state = "new"
        self._gen = 0
        self._client: WebSocketClient | None = None
        self._live = False
        self._connecting = False
        self._closed = False
        self._failures = 0
        self._retry_at = 0.0
        self._renew_at = float("inf")
        self._open_by = float("inf")
        self._opened_at = 0.0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def _set_state_locked(self, next_state: str) -> Callable[[], None] | None:
        if self._state == next_state:
            return None
        self._state = next_state
        return lambda: self._on_change(next_state)

    def _drop_locked(self) -> WebSocketClient | None:
        self._gen += 1
        old = self._client
        self._client = None
        self._live = False
        self._connecting = False
        self._open_by = float("inf")
        self._renew_at = float("inf")
        return old

    def _mark_failed(self, gen: int) -> None:
        cb: Callable[[], None] | None = None
        old: WebSocketClient | None = None
        with self._lock:
            if self._closed or gen != self._gen:
                return
            now = self._clock()
            if self._opened_at and now - self._opened_at >= STABLE_OPEN_SECONDS:
                self._failures = 0
            self._opened_at = 0.0
            self._failures += 1
            backoff = min(MAX_RETRY_SECONDS, float(1 << min(self._failures - 1, 6)))
            self._retry_at = now + backoff
            old = self._drop_locked()
            cb = self._set_state_locked("retrying")
        if old is not None:
            old.close()
        if cb is not None:
            cb()

    def _run_connection(self, gen: int) -> None:
        client: WebSocketClient | None = None
        try:
            try:
                lease = self._request_ticket()
            except Refusal as exc:
                if exc.status == 503:
                    cb = None
                    with self._lock:
                        if self._closed or gen != self._gen:
                            return
                        self._retry_at = self._clock() + ABSENT_RETRY_SECONDS
                        self._connecting = False
                        self._open_by = float("inf")
                        cb = self._set_state_locked("absent")
                    if cb is not None:
                        cb()
                    return
                raise
            host = origin(lease.get("host", ""))
            room = lease.get("room")
            ticket = lease.get("ticket")
            expires_at = lease.get("expires")
            if not isinstance(expires_at, (int, float)):
                expires_at = expiry(lease.get("expiresAt"))
            remaining = float(expires_at) - self._wall()
            if (
                not isinstance(room, str)
                or not _ROOM_RE.fullmatch(room)
                or not isinstance(ticket, str)
                or len(ticket) > 2048
                or not _TICKET_RE.fullmatch(ticket)
                or remaining < 1.0
            ):
                raise WakeError("invalid lease")
            with self._lock:
                if self._closed or gen != self._gen:
                    return
                now = self._clock()
                self._renew_at = now + max(1.0, remaining / 2.0)
                self._open_by = min(now + OPENING_SECONDS, self._renew_at)
                timeout = max(1.0, min(OPENING_SECONDS, remaining / 2.0))
            client = self._connect_fn(host, room, ticket, timeout)
            change_cb: Callable[[], None] | None = None
            with self._lock:
                if self._closed or gen != self._gen:
                    stale = True
                else:
                    stale = False
                    self._client = client
                    self._live = True
                    self._connecting = False
                    self._opened_at = self._clock()
                    change_cb = self._set_state_locked("open")
            if stale:
                client.close()
                return
            if change_cb is not None:
                change_cb()
            # Catch up anything that happened while no socket was open.
            self._on_wake()
            while True:
                msg = client.recv_text()
                if msg is None:
                    break
                try:
                    data = json.loads(msg)
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict) and data.get("kind") == "wake":
                    with self._lock:
                        active = not self._closed and gen == self._gen
                    if active:
                        self._on_wake()
        except (CliError, WakeError, OSError, ValueError, TypeError):
            if client is not None:
                client.close()
            self._mark_failed(gen)
            return
        # Clean close or keepalive timeout -> reconnect with backoff.
        self._mark_failed(gen)

    def step(self) -> None:
        """Advance lifecycle: connect, renew at half-life, fail stalled opens, or retry."""
        start_gen: int | None = None
        old: WebSocketClient | None = None
        failed_gen: int | None = None
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            if self._connecting:
                if now >= self._open_by:
                    failed_gen = self._gen
            elif self._live:
                if now >= self._renew_at:
                    old = self._drop_locked()
                    self._connecting = True
                    self._open_by = now + OPENING_SECONDS
                    start_gen = self._gen
            elif now >= self._retry_at:
                self._gen += 1
                self._connecting = True
                self._open_by = now + OPENING_SECONDS
                start_gen = self._gen
        if old is not None:
            old.close()
        if failed_gen is not None:
            self._mark_failed(failed_gen)
            return
        if start_gen is not None:
            t = threading.Thread(target=self._run_connection, args=(start_gen,), daemon=True)
            t.start()

    def reset(self) -> None:
        """Drop any socket and reconnect immediately (e.g. after machine sleep)."""
        old: WebSocketClient | None = None
        cb: Callable[[], None] | None = None
        with self._lock:
            if self._closed or self._state == "absent":
                return
            old = self._drop_locked()
            self._retry_at = 0.0
            self._failures = 0
            self._opened_at = 0.0
            cb = self._set_state_locked("retrying")
        if old is not None:
            old.close()
        if cb is not None:
            cb()

    def close(self) -> None:
        old: WebSocketClient | None = None
        with self._lock:
            self._closed = True
            old = self._drop_locked()
        if old is not None:
            old.close()
