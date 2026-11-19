import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import rdflib
import redis
from flask import Flask
from jwcrypto import jwk, jwt
from solidauth.httpclient import make_dpop_proof

from trompaalign import api_auth, tasks, webserver
from trompaalign.api_auth import require_trusted_issuer


class MemoryStore:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True


def sign(key, claims, header):
    token = jwt.JWT(header=header, claims=claims)
    token.make_signed_token(key)
    return token.serialize()


def issuer_profile(webid):
    graph = rdflib.Graph()
    graph.add(
        (
            rdflib.URIRef(webid),
            rdflib.URIRef("http://www.w3.org/ns/solid/terms#oidcIssuer"),
            rdflib.URIRef("https://issuer.example"),
        )
    )
    return graph


@pytest.fixture
def api(monkeypatch):
    app = Flask(__name__)
    app.config.update(BASE_URL="https://clara.example", TESTING=True)
    app.register_blueprint(webserver.webserver_bp)
    store = MemoryStore()
    app.extensions["api_redis"] = store
    issuer = jwk.JWK.generate(kty="EC", crv="P-256")
    browser = jwk.JWK.generate(kty="EC", crv="P-256")
    backend = Mock()
    backend.get_resource_server_keys.return_value = {"keys": [issuer.export_public(as_dict=True)]}
    monkeypatch.setattr(api_auth.extensions.backend, "backend", backend, raising=False)
    monkeypatch.setattr(api_auth.solid, "fetch_graph", lambda _: issuer_profile("https://alice.example/#me"))
    submit_to_celery = Mock(return_value=SimpleNamespace(task_id="task-add"))
    monkeypatch.setattr(tasks.add_score, "delay", submit_to_celery)

    now = int(time.time())
    token = sign(
        issuer,
        {
            "webid": "https://alice.example/#me",
            "iss": "https://issuer.example",
            "aud": ["client", "solid"],
            "iat": now,
            "exp": now + 300,
            "cnf": {"jkt": browser.thumbprint()},
        },
        {"alg": "ES256"},
    )

    def headers():
        proof = make_dpop_proof(browser, "https://clara.example/api/add", "POST")
        return {"Authorization": "DPoP " + token, "DPoP": proof}

    return SimpleNamespace(client=app.test_client(), store=store, headers=headers, submit_to_celery=submit_to_celery)


def add(api, headers):
    return api.client.post("/api/add", json={"score": "score"}, headers=headers)


def test_replayed_add_does_not_submit_to_celery_twice(api):
    headers = api.headers()
    assert add(api, headers).status_code == 200
    assert add(api, headers).status_code == 401
    api.submit_to_celery.assert_called_once_with("https://alice.example/#me", "score")
    assert add(api, api.headers()).status_code == 200
    assert api.submit_to_celery.call_count == 2


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/add"),
        ("POST", "/api/align"),
        ("GET", "/api/add/status"),
        ("GET", "/api/align/status"),
        ("GET", "/api/check_user_perms"),
    ],
)
def test_protected_route_requires_credentials(client, method, path):
    assert client.open(path, method=method).status_code == 401


def test_add_returns_503_when_proof_cannot_be_recorded(api, monkeypatch):
    with api.client.application.app_context():
        require_trusted_issuer("https://alice.example/#me", "https://issuer.example")
    monkeypatch.setattr(api.store, "set", Mock(side_effect=redis.ConnectionError()))
    assert add(api, api.headers()).status_code == 503
    api.submit_to_celery.assert_not_called()


def test_preflight_does_not_require_credentials(client):
    assert client.options("/api/add").status_code == 200


def test_add_rejects_issuer_only_listed_by_another_webid(api, monkeypatch):
    monkeypatch.setattr(api_auth.solid, "fetch_graph", lambda _: issuer_profile("https://bob.example/#me"))
    assert add(api, api.headers()).status_code == 401
    api.submit_to_celery.assert_not_called()


def test_add_rejects_tampered_proof_signature(api):
    headers = api.headers()
    body, signature = headers["DPoP"].rsplit(".", 1)
    signature = ("A" if signature[0] != "A" else "B") + signature[1:]
    headers["DPoP"] = f"{body}.{signature}"
    assert add(api, headers).status_code == 401
    api.submit_to_celery.assert_not_called()


def test_trusted_issuer_check_caches_profile(app, monkeypatch):
    fetch = Mock(return_value=issuer_profile("https://alice.example/#me"))
    monkeypatch.setattr(api_auth.solid, "fetch_graph", fetch)
    app.extensions["api_redis"] = MemoryStore()
    with app.app_context():
        require_trusted_issuer("https://alice.example/#me", "https://issuer.example")
        require_trusted_issuer("https://alice.example/#me", "https://issuer.example")
    fetch.assert_called_once()
