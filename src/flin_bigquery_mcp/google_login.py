"""Local Google OAuth with an explicit, user-opened authorization link."""

from __future__ import annotations

import hmac
import secrets
import socket
import socketserver
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

from google_auth_oauthlib.flow import InstalledAppFlow

from .auth import (
    _TOKEN_LOCK,
    BIGQUERY_SCOPES,
    AuthenticationRequiredError,
    _load_token_info,
    save_credentials,
)
from .config import Settings, resolve_token_path

_CALLBACK_TIMEOUT = 180
_TOKEN_TIMEOUT = 20
_BIND_WAIT = 3.0
_LOCK = Lock()


@dataclass
class _Attempt:
    token_path: Path
    login_id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    ready: Event = field(default_factory=Event)
    status: str = "starting"
    authorization_url: str | None = None


_attempt: _Attempt | None = None


class _LoopbackServer(HTTPServer):
    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # HTTPServer normally reverse-resolves the address; numeric loopback needs no DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def get_request(self) -> tuple[socket.socket, Any]:
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Never log a callback request or a traceback containing its data.
        pass


def _run(attempt: _Attempt, settings: Settings) -> None:
    status = "failed"
    try:
        client_config = {
            "installed": {
                "client_id": settings.client_id,
                "client_secret": settings.client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = InstalledAppFlow.from_client_config(
            client_config, BIGQUERY_SCOPES, autogenerate_code_verifier=True
        )
        reply: dict[str, str] = {}
        expected_state = ""

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                try:
                    path = urlsplit(self.path)
                    args = parse_qs(path.query, max_num_fields=32)
                except ValueError:
                    self.send_error(400)
                    return
                candidate = args.get("state", [])
                correct = (
                    path.path == "/"
                    and not path.scheme
                    and not path.netloc
                    and time.monotonic() < expires
                    and self.headers.get("Host")
                    == f"127.0.0.1:{self.server.server_port}"
                    and len(candidate) == 1
                    and hmac.compare_digest(
                        candidate[0].encode(), expected_state.encode()
                    )
                )
                code, error = args.get("code", []), args.get("error", [])
                if correct and (
                    (len(code) == 1 and not error) or (len(error) == 1 and not code)
                ):
                    reply["code" if code else "denied"] = code[0] if code else ""
                    body = b"Return to your MCP client and check Google login status."
                    self.send_response(200)
                else:
                    body = b"Invalid Google sign-in callback. Return to your original sign-in link."
                    self.send_response(400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with _LoopbackServer(
            ("127.0.0.1", settings.oauth_port), Callback
        ) as browser_callback:
            flow.redirect_uri = f"http://127.0.0.1:{browser_callback.server_port}/"
            url, expected_state = flow.authorization_url(
                prompt="consent select_account",
                access_type="offline",
            )
            expires = time.monotonic() + _CALLBACK_TIMEOUT
            with _LOCK:
                attempt.status = "pending"
                attempt.authorization_url = url
            attempt.ready.set()
            while not reply:
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    break
                browser_callback.timeout = remaining
                browser_callback.handle_request()
        if not reply:
            status = "expired"
        elif "denied" in reply:
            status = "cancelled"
        else:
            with _LOCK:
                attempt.authorization_url = None
            flow.fetch_token(code=reply["code"], timeout=_TOKEN_TIMEOUT)
            with _TOKEN_LOCK:
                save_credentials(flow.credentials, attempt.token_path)
            status = "authorized"
    except Exception:
        # Google and transport exceptions can include authorization URLs or secrets.
        pass
    finally:
        with _LOCK:
            attempt.authorization_url = None
            attempt.status = status
        attempt.ready.set()


def start_login(settings: Settings, account: str | None = None) -> dict[str, Any]:
    """Return an OAuth URL without launching a browser or waiting for consent."""
    global _attempt
    if settings.auth_mode != "oauth":
        return {
            "status": "unsupported",
            "next_step": "Google login requires OAuth mode, not ADC.",
        }
    path = resolve_token_path(settings=settings, account=account)
    try:
        _load_token_info(path)
    except AuthenticationRequiredError:
        pass
    with _LOCK:
        if _attempt and _attempt.status in {"starting", "pending"}:
            if _attempt.token_path != path:
                return {
                    "status": "busy",
                    "next_step": "Finish the other Google login first.",
                }
            attempt = _attempt
        else:
            attempt = _attempt = _Attempt(path)
            Thread(target=_run, args=(attempt, settings), daemon=True).start()
    attempt.ready.wait(_BIND_WAIT)
    with _LOCK:
        result: dict[str, Any] = {
            "status": attempt.status,
            "login_id": attempt.login_id,
        }
        if attempt.authorization_url:
            result.update(
                authorization_url=attempt.authorization_url,
                timeout_seconds=_CALLBACK_TIMEOUT,
                next_step=(
                    "Show the user this link verbatim. Do not open it for them or share it. "
                    "They must open it in their chosen browser profile on this computer, "
                    "choose the intended Google account, and approve. Then call google_login_status."
                ),
            )
        elif attempt.status == "failed":
            result["next_step"] = (
                "Check OAuth configuration, callback port and private token storage; retry start_google_login."
            )
        return result


def login_status(login_id: str) -> dict[str, str]:
    """Report only the current flow status, never its URL, code or credentials."""
    with _LOCK:
        if not _attempt or not hmac.compare_digest(
            _attempt.login_id.encode(), login_id.encode()
        ):
            return {"status": "not_found"}
        return {"status": _attempt.status}
