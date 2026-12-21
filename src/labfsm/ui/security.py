"""Cross-site protection for the UI apps (an ASGI middleware).

labfsm has no authentication (decision D11), so the UI trusts whoever can reach it: everyone
on the network for the overview, only this PC for the local expert view. A web browser on
that PC, however, also runs pages from anywhere, and without these checks such a page could:

* post a form to ``http://127.0.0.1:8081/local/action`` (cross-site request forgery:
  browsers send cross-site form posts without asking);
* open ``ws://127.0.0.1:8081/ws`` or ``ws://labpc:8080/ws`` and send commands
  (cross-site WebSocket hijacking: WebSockets are not bound by the same-origin policy);
* re-point its own host name at ``127.0.0.1`` and read or drive the local view as if it
  were same-origin (DNS rebinding).

:class:`OriginGuard` therefore refuses, with HTTP 403:

* WebSocket handshakes and state-changing requests (POST, PUT, PATCH, DELETE) whose
  ``Origin`` is another site than the one the request is addressed to (``Host``), unless
  it was allowed explicitly (a reverse proxy's public origin). Requests without an
  ``Origin`` come from programs, not from pages a browser was made to load, and pass;
* on the local app, any request whose ``Host`` is not a loopback name (DNS rebinding);
* on the local app, state-changing requests without the app's CSRF token (header
  ``X-FSM-Token``), which only the app's own pages know.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any
from urllib.parse import urlsplit

__all__ = ["LOOPBACK_NAMES", "TOKEN_HEADER", "OriginGuard", "new_token"]

log = logging.getLogger("labfsm.ui")

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
TOKEN_HEADER = "x-fsm-token"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def new_token() -> str:
    """A fresh CSRF token (one per local app, i.e. per process)."""
    return secrets.token_urlsafe(32)


def _netloc(url_or_host: str, *, is_host: bool = False) -> str:
    """``host[:port]`` of an origin (``http://a:1`` -> ``a:1``) or of a Host header,
    lower-cased; ``""`` for an opaque origin such as ``null``."""
    value = url_or_host.strip().lower()
    if is_host:
        return value
    parts = urlsplit(value)
    return parts.netloc if parts.scheme in ("http", "https") else ""


def _hostname(host_header: str) -> str | None:
    return urlsplit("//" + host_header.strip()).hostname


class OriginGuard:
    """ASGI middleware refusing cross-site requests (see the module docstring)."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        loopback_only: bool = False,
        token: str | None = None,
        allowed_origins: Iterable[str] = (),
    ) -> None:
        """
        Args:
            app: The ASGI app to protect.
            loopback_only: Refuse requests whose ``Host`` is not a loopback name.
            token: CSRF token required (header ``x-fsm-token``) on unsafe methods; ``None``: none
                required.
            allowed_origins: Origins accepted besides the request's own host.
        """
        self.app = app
        self.loopback_only = loopback_only
        self.token = token
        self.allowed = {_netloc(o) for o in allowed_origins} - {""}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, or answer 403 if :meth:`refusal` gives a reason.

        Args:
            scope: ASGI scope.
            receive: ASGI receive channel.
            send: ASGI send channel.
        """
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        reason = self.refusal(scope, headers)
        if reason is None:
            await self.app(scope, receive, send)
            return
        log.warning(
            "UI refused %s %s from origin %r, host %r: %s",
            scope.get("method", "WEBSOCKET"),
            scope.get("path", ""),
            headers.get("origin"),
            headers.get("host"),
            reason,
        )
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 1008})  # handshake answered 403
            return
        body = f"forbidden: {reason}\n".encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def refusal(self, scope: Scope, headers: dict[str, str]) -> str | None:
        """Why the request is refused, or ``None`` if it may proceed.

        Args:
            scope: ASGI scope.
            headers: Request headers, lower-cased names.
        """
        host = headers.get("host", "")
        if self.loopback_only and _hostname(host) not in LOOPBACK_NAMES:
            return "the local view only answers to 127.0.0.1 / localhost"
        unsafe = scope["type"] == "websocket" or scope.get("method") in _UNSAFE_METHODS
        if not unsafe:
            return None
        origin = headers.get("origin")
        if origin is not None:
            netloc = _netloc(origin)
            if not netloc or (netloc != _netloc(host, is_host=True) and netloc not in self.allowed):
                return "cross-site request"
        if scope["type"] == "http" and self.token is not None:
            given = headers.get(TOKEN_HEADER, "")
            if not hmac.compare_digest(given.encode(), self.token.encode()):
                return "missing or wrong CSRF token"
        return None
