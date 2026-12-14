"""Review UI request security: loopback-only middleware and the CSRF guard.

Every request must come from a loopback client and name a loopback `Host` (`LoopbackOnly`:
DNS rebinding, or a server bound wider by hand). Every state-changing route is a POST that
depends on `csrf_guard`: a double-submit cookie, the token HMAC-signed with a per-process
secret (`Csrf`, kept on `app.state.csrf` by `create_app`).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from typing import Annotated

from fastapi import Form, HTTPException, Request
from fastapi.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

CSRF_COOKIE = "nychotels_csrf"


# --------------------------------------------------------------------------- #
# CSRF: double-submit cookie, HMAC-signed with a per-process secret
# --------------------------------------------------------------------------- #
class Csrf:
    def __init__(self, secret: bytes | None = None) -> None:
        self.secret = secret or secrets.token_bytes(32)

    def _sign(self, nonce: str) -> str:
        return hmac.new(self.secret, nonce.encode(), hashlib.sha256).hexdigest()

    def new(self) -> str:
        nonce = secrets.token_urlsafe(16)
        return f"{nonce}.{self._sign(nonce)}"

    def valid(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        nonce, sig = token.split(".", 1)
        return hmac.compare_digest(sig, self._sign(nonce))

    def check(self, cookie: str | None, submitted: str | None) -> None:
        """The submitted token must equal the cookie and carry this process's signature."""
        if not (cookie and submitted and self.valid(cookie)):
            raise HTTPException(status_code=403, detail="missing or invalid CSRF token")
        if not hmac.compare_digest(cookie, submitted):
            raise HTTPException(status_code=403, detail="CSRF token mismatch")


async def csrf_guard(request: Request, csrf_token: Annotated[str, Form()] = "") -> None:
    """FastAPI dependency for POST routes: 403 unless the form's `csrf_token` matches the cookie."""
    csrf: Csrf = request.app.state.csrf
    csrf.check(request.cookies.get(CSRF_COOKIE), csrf_token)


# --------------------------------------------------------------------------- #
# Loopback only, per request
# --------------------------------------------------------------------------- #
LOOPBACK_NAMES = frozenset(["localhost", "127.0.0.1", "[::1]"])


def _is_loopback_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def loopback_host(header: str) -> bool:
    """`Host` names this machine: localhost, 127.0.0.1 or [::1], any port."""
    name = header.strip().lower()
    bracketed = name.startswith("[")  # [v6] or [v6]:port
    return (name[: name.find("]") + 1] if bracketed else name.split(":", 1)[0]) in LOOPBACK_NAMES


class LoopbackOnly:
    """403 unless the client is a loopback address and `Host` is a loopback name. Stops a
    DNS-rebinding page (foreign `Host`) and a server bound to 0.0.0.0 by hand."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode("latin-1")
            if not (client and _is_loopback_ip(client[0]) and loopback_host(host)):
                await PlainTextResponse("loopback only", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
