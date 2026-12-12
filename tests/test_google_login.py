from __future__ import annotations

import json
import time
import webbrowser
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest

from flin_bigquery_mcp import auth, google_login
from flin_bigquery_mcp.config import Settings


@pytest.fixture
def configured(tmp_path, monkeypatch):
    from test_auth import _settings

    monkeypatch.setattr(google_login, "_attempt", None)
    monkeypatch.setattr(
        webbrowser, "open", lambda *a, **k: pytest.fail("browser opened")
    )
    monkeypatch.setattr(
        webbrowser, "get", lambda *a, **k: pytest.fail("browser opened")
    )
    return _settings(tmp_path / "token.json")


def _finish(login_id):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        result = google_login.login_status(login_id)
        if result["status"] not in {"starting", "pending"}:
            return result
        time.sleep(0.02)
    pytest.fail("Google login did not finish")


def _params(result):
    parsed = urlsplit(result["authorization_url"])
    assert parsed.scheme == "https" and parsed.hostname == "accounts.google.com"
    return parse_qs(parsed.query)


def test_manual_link_binds_loopback_and_only_saves_to_selected_account(
    configured: Settings,
    monkeypatch,
    capsys,
):
    captured = {}

    def fetch(self, *, code, timeout):
        captured.update(code=code, timeout=timeout)
        assert self.code_verifier

    monkeypatch.setattr(google_login.InstalledAppFlow, "fetch_token", fetch)
    monkeypatch.setattr(
        google_login.InstalledAppFlow,
        "credentials",
        property(
            lambda self: SimpleNamespace(
                to_json=lambda: json.dumps({"token": "fake-test-token"})
            )
        ),
    )
    with pytest.raises(auth.AuthenticationRequiredError):
        auth.get_credentials(settings=configured, account="work")
    assert google_login._attempt is None

    first = google_login.start_login(configured, "work")
    assert first["status"] == "pending"
    assert google_login.start_login(configured, "work")["login_id"] == first["login_id"]
    assert google_login.start_login(configured, "other") == {
        "status": "busy",
        "next_step": "Finish the other Google login first.",
    }
    assert google_login.login_status("wrong-id") == {"status": "not_found"}
    assert google_login.login_status(first["login_id"]) == {"status": "pending"}
    params = _params(first)
    assert set(params["prompt"][0].split()) == {"consent", "select_account"}
    assert params["access_type"] == ["offline"]
    assert params["code_challenge_method"] == ["S256"]
    assert len(params["code_challenge"][0]) == 43
    assert params["scope"] == [" ".join(auth.BIGQUERY_SCOPES)]
    redirect = params["redirect_uri"][0]
    assert urlsplit(redirect).hostname == "127.0.0.1"
    with pytest.raises(HTTPError) as bad:
        urlopen(redirect + "?state=invalid&code=discarded", timeout=2)
    assert bad.value.code == 400
    bad.value.close()
    assert captured == {}
    args = urlencode({"state": params["state"][0], "code": "synthetic-callback"})
    with urlopen(f"{redirect}?{args}", timeout=2) as response:
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert "synthetic-callback" not in response.read().decode()
    assert _finish(first["login_id"]) == {"status": "authorized"}
    assert captured["code"] == "synthetic-callback"
    path = auth.resolve_token_path(settings=configured, account="work")
    assert json.loads(path.read_text()) == {"token": "fake-test-token"}
    assert not configured.token_path.exists()
    assert capsys.readouterr() == ("", "")


def test_cancelled_or_expired_attempt_does_not_write_credentials(
    configured, monkeypatch
):
    monkeypatch.setattr(google_login, "_CALLBACK_TIMEOUT", 0.25)
    started = google_login.start_login(configured)
    assert _finish(started["login_id"]) == {"status": "expired"}
    monkeypatch.setattr(google_login, "_CALLBACK_TIMEOUT", 3.0)
    retry = google_login.start_login(configured)
    assert retry["login_id"] != started["login_id"]
    args = _params(retry)
    with urlopen(
        args["redirect_uri"][0]
        + "?"
        + urlencode(
            {
                "state": args["state"][0],
                "error": "access_denied",
            }
        ),
        timeout=2,
    ) as response:
        assert response.status == 200
    assert _finish(retry["login_id"]) == {"status": "cancelled"}
    assert not configured.token_path.exists()


def test_login_link_and_cancel_through_stdio(tmp_path):
    import asyncio
    import os
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exercise():
        env = {
            name: val
            for name, val in os.environ.items()
            if not name.startswith("GOOGLE_")
        }
        env.update(
            {
                "GOOGLE_CLIENT_ID": "stdio-test-client",
                "GOOGLE_CLIENT_SECRET": "stdio-test-secret",
                "GOOGLE_BIGQUERY_TOKEN_PATH": str(tmp_path / "token.json"),
                "GOOGLE_BIGQUERY_TOKEN_DIR": str(tmp_path),
            }
        )
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "flin_bigquery_mcp.server"],
            env=env,
        )
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                missing = await client.call_tool("list_projects", {})
                assert missing.isError
                assert "start_google_login" in missing.content[0].text
                started = await client.call_tool("start_google_login", {})
                assert not started.isError
                result = started.structuredContent
                for _ in range(20):
                    if result["status"] != "starting":
                        break
                    await asyncio.sleep(0.05)
                    started = await client.call_tool("start_google_login", {})
                    result = started.structuredContent
                assert result["status"] == "pending"
                assert "stdio-test-secret" not in result["authorization_url"]
                args = _params(result)
                with urlopen(
                    args["redirect_uri"][0]
                    + "?"
                    + urlencode(
                        {
                            "state": args["state"][0],
                            "error": "access_denied",
                        }
                    ),
                    timeout=2,
                ) as response:
                    assert response.status == 200
                for _ in range(20):
                    status = await client.call_tool(
                        "google_login_status", {"login_id": result["login_id"]}
                    )
                    if status.structuredContent == {"status": "cancelled"}:
                        break
                    assert status.structuredContent == {"status": "pending"}
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("stdio login never completed")
        assert not (tmp_path / "token.json").exists()

    asyncio.run(exercise())
