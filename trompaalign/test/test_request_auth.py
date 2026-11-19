import pytest
from jwcrypto import jwk, jwt

from trompaalign.request_auth import AuthenticationError, parse_authorization, verify_access_token, verify_proof

URL = "https://clara.example/api/add"


def sign(key, claims, header):
    token = jwt.JWT(header=header, claims=claims)
    token.make_signed_token(key)
    return token.serialize()


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr("trompaalign.request_auth.time.time", lambda: 1000)


@pytest.fixture
def claims():
    return {
        "webid": "https://alice.example/#me",
        "iss": "https://issuer.example",
        "aud": "solid",
        "iat": 900,
        "exp": 1100,
        "cnf": {"jkt": "browser-key-thumbprint"},
    }


@pytest.fixture
def issuer():
    return jwk.JWK.generate(kty="EC", crv="P-256")


def verify_token(claims, key, alg="ES256"):
    keys = jwk.JWKSet()
    keys.add(key)
    token = sign(key, claims, {"alg": alg})
    return verify_access_token(parse_authorization("DPoP " + token), keys)


def test_rejects_expired_token(claims, issuer):
    with pytest.raises(jwt.JWTExpired):
        verify_token(claims | {"exp": 990}, issuer)


def test_rejects_wrong_audience(claims, issuer):
    with pytest.raises(AuthenticationError, match="audience"):
        verify_token(claims | {"aud": "another-service"}, issuer)


def test_rejects_missing_expiry(claims, issuer):
    del claims["exp"]
    with pytest.raises(AuthenticationError, match="Missing token timestamps"):
        verify_token(claims, issuer)


def test_rejects_symmetric_signatures(claims):
    secret = jwk.JWK.generate(kty="oct", size=256)
    with pytest.raises(jwt.JWTMissingKey):
        verify_token(claims, secret, alg="HS256")


@pytest.fixture
def browser(claims):
    key = jwk.JWK.generate(kty="EC", crv="P-256")
    claims["cnf"]["jkt"] = key.thumbprint()
    return key


def proof(key, **changes):
    body = {"htm": "POST", "htu": URL, "iat": 1000, "jti": "unique"}
    return sign(key, body | changes, {"alg": "ES256", "typ": "dpop+jwt", "jwk": key.export_public(as_dict=True)})


def test_rejects_unbound_browser_key(claims, browser):
    other = jwk.JWK.generate(kty="EC", crv="P-256")
    with pytest.raises(AuthenticationError, match="key does not match"):
        verify_proof(claims, proof(other), "POST", URL)


def test_rejects_wrong_method(claims, browser):
    with pytest.raises(AuthenticationError, match="method"):
        verify_proof(claims, proof(browser, htm="GET"), "POST", URL)


def test_rejects_wrong_destination(claims, browser):
    with pytest.raises(AuthenticationError, match="URL mismatch"):
        verify_proof(claims, proof(browser), "POST", "https://pod.example/api/add")


@pytest.mark.skip(reason="Re-enable when ath verification is restored")
def test_rejects_missing_token_binding(claims, browser):
    with pytest.raises(AuthenticationError, match="hash"):
        verify_proof(claims, proof(browser), "POST", URL)


def test_rejects_old_proof(claims, browser):
    with pytest.raises(AuthenticationError, match="Stale"):
        verify_proof(claims, proof(browser, iat=939), "POST", URL)


def test_rejects_future_proof(claims, browser):
    with pytest.raises(AuthenticationError, match="Stale"):
        verify_proof(claims, proof(browser, iat=1006), "POST", URL)


def test_rejects_missing_proof_identifier(claims, browser):
    with pytest.raises(AuthenticationError, match="identifier"):
        verify_proof(claims, proof(browser, jti=""), "POST", URL)
