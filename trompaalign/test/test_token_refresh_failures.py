from types import SimpleNamespace
from unittest.mock import Mock

from flask import g
from solidauth import client as solid_client

from trompaalign import api_auth, tasks, webserver


def test_permission_check_returns_temporary_error_without_deleting_token(client, monkeypatch):
    def identify_caller():
        g.webid = "webid"

    monkeypatch.setattr(api_auth, "authenticate_request", identify_caller)
    backend = Mock()
    monkeypatch.setattr(webserver.extensions.backend, "backend", backend, raising=False)
    monkeypatch.setattr(webserver, "lookup_provider_from_profile", lambda _: "issuer")
    monkeypatch.setattr(
        solid_client.SolidClient, "get_valid_access_token", Mock(side_effect=solid_client.TokenRefreshRateLimited(5))
    )
    response = client.get("/api/check_user_perms")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json == {"error": "token_refresh_rate_limited"}
    backend.delete_token_response.assert_not_called()


def test_scheduled_refresh_preserves_temporary_failures_and_continues(monkeypatch):
    backend = Mock()
    backend.get_token_responses.return_value = [
        SimpleNamespace(issuer="issuer", webid="first", client_id="document-id", client_registration=None),
        SimpleNamespace(issuer="issuer", webid="second", client_id="document-id", client_registration=None),
    ]
    monkeypatch.setattr(tasks.backend, "backend", backend, raising=False)
    refresh = Mock(side_effect=[solid_client.TokenRefreshRateLimited(5), "valid"])
    monkeypatch.setattr(solid_client.SolidClient, "get_valid_access_token", refresh)
    tasks.refresh_all_authentication_tokens.run()
    assert refresh.call_count == 2
    backend.delete_token_response.assert_not_called()
