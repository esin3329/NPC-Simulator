import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse

SESSION_COOKIE_NAME = "npcsim_session"
SESSION_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
_SESSION_ID_CHARACTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
_SIGNATURE_CHARACTERS = "0123456789abcdef"


class SessionCookieMiddleware:
    def __init__(self, app, secret: bytes | None = None) -> None:
        self.app = app
        configured_secret = os.getenv("SESSION_SECRET")
        if secret is not None:
            self.secret = secret
        elif configured_secret:
            self.secret = configured_secret.encode("utf-8")
            if len(self.secret) < 32:
                raise ValueError("SESSION_SECRET must contain at least 32 bytes.")
        else:
            self.secret = secrets.token_bytes(32)

    def _sign(self, session_id: str, issued_at: int) -> str:
        value = f"{session_id}.{issued_at}"
        signature = hmac.new(self.secret, value.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{value}.{signature}"

    def _verify(self, token: str | None) -> str | None:
        if not token:
            return None
        parts = token.split(".")
        if len(parts) != 3 or len(parts[1]) > 12 or not parts[1].isdigit():
            return None
        session_id, issued_text, signature = parts
        if not session_id or any(char not in _SESSION_ID_CHARACTERS for char in session_id):
            return None
        if len(signature) != 64 or any(char not in _SIGNATURE_CHARACTERS for char in signature):
            return None
        issued_at = int(issued_text)
        now = int(time.time())
        if issued_at > now + 60 or now - issued_at > SESSION_MAX_AGE_SECONDS:
            return None
        expected = self._sign(session_id, issued_at).rsplit(".", 1)[1]
        if not hmac.compare_digest(signature, expected):
            return None
        return session_id

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        session_id = self._verify(request.cookies.get(SESSION_COOKIE_NAME))
        issue_cookie = session_id is None
        if issue_cookie:
            session_id = secrets.token_urlsafe(32)
        request.state.owner_id = hashlib.sha256(session_id.encode("ascii")).hexdigest()
        token = self._sign(session_id, int(time.time())) if issue_cookie else None
        request_headers = dict(scope.get("headers", []))
        forwarded_proto = request_headers.get(b"x-forwarded-proto", b"").split(b",", 1)[0].strip().lower()
        secure = scope.get("scheme") == "https" or forwarded_proto == b"https"

        async def send_with_session_cookie(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if scope.get("path", "").startswith("/api/v1/"):
                    headers.append((b"cache-control", b"private, no-store"))
                if issue_cookie:
                    cookie = (
                        f"{SESSION_COOKIE_NAME}={quote(token, safe='.-_')}"
                        f"; Path=/; Max-Age={SESSION_MAX_AGE_SECONDS}; HttpOnly; SameSite=Lax"
                    )
                    if secure:
                        cookie += "; Secure"
                    headers.append((b"set-cookie", cookie.encode("ascii")))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_with_session_cookie)


class RequestBodyLimitMiddleware:
    def __init__(self, app, max_bytes: int = 65_536) -> None:
        self.app = app
        self.max_bytes = max(1, max_bytes)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    await JSONResponse(
                        status_code=413,
                        content={"detail": f"Request body exceeds the {self.max_bytes}-byte limit."},
                    )(scope, receive, send)
                    return
            except ValueError:
                pass

        received_bytes = 0

        async def limited_receive():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_bytes:
                    raise _RequestBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _RequestBodyTooLarge:
            await JSONResponse(
                status_code=413,
                content={"detail": f"Request body exceeds the {self.max_bytes}-byte limit."},
            )(scope, receive, send)


class _RequestBodyTooLarge(Exception):
    pass
