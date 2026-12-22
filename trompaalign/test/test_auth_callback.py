from unittest.mock import Mock

import pytest

from trompaalign import webserver

TOKENS = {"access_token": "ACCESS-SECRET", "refresh_token": "REFRESH-SECRET", "id_token": "ID-SECRET"}


@pytest.fixture
def callback(client, monkeypatch):
    """Finish a backend login with the given result, without contacting a provider."""

    def finish(success=True, data=TOKENS, redirect_after=None):
        solid_client = Mock()
        solid_client.authentication_callback.return_value = (success, data)
        monkeypatch.setattr(webserver.client, "SolidClient", Mock(return_value=solid_client))
        with client.session_transaction() as session:
            session["provider"] = "https://issuer.example"
            session["redirect_after"] = redirect_after
        return client.get("/api/auth/callback-backend", query_string={"code": "CODE-SECRET", "state": "STATE-SECRET"})

    return finish


@pytest.mark.parametrize(
    ("success", "data", "status"),
    [
        (True, TOKENS, 302),
        (False, {"error": "invalid_grant", "error_description": "DESCRIPTION-SECRET"}, 500),
        (False, "BODY-SECRET", 500),
    ],
)
def test_callback_does_not_log_credentials(callback, capsys, caplog, success, data, status):
    assert callback(success, data).status_code == status
    output = "".join(capsys.readouterr()) + caplog.text
    assert "Backend login" in output
    assert "SECRET" not in output


@pytest.mark.parametrize(
    "redirect_after",
    [
        "https://evil.example/",
        "//evil.example/",
        "/\\evil.example/",
        "\\\\evil.example/",
        "/\t/evil.example/",
        "/\n/evil.example/",
        "javascript:alert(1)",
        "evil.example",
        "",
        None,
    ],
)
def test_callback_only_redirects_within_clara(callback, redirect_after):
    assert callback(redirect_after=redirect_after).location == "/"


@pytest.mark.parametrize("redirect_after", ["/select", "/perform?score=https://alice.example/scores/a.mei"])
def test_callback_returns_to_requested_page(callback, redirect_after):
    assert callback(redirect_after=redirect_after).location == redirect_after
