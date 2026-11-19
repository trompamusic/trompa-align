import hashlib
import json
from functools import wraps
from typing import cast

import flask
import redis
import requests
from jwcrypto import jwk, jws
from solidauth import solid
from solidauth.client import SolidClient

from trompaalign import extensions
from trompaalign.request_auth import AuthenticationError, parse_authorization, verify_access_token, verify_proof


def init_app(app):
    app.extensions["api_redis"] = redis.Redis.from_url(
        app.config["REDIS_URL"],
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=5,
    )


def require_trusted_issuer(webid, issuer):
    store = flask.current_app.extensions["api_redis"]
    cache_key = "auth:issuers:" + hashlib.sha256(webid.encode()).hexdigest()
    cached = store.get(cache_key)
    if cached is None:
        issuers = solid.issuers_for_webid(webid)
        store.set(cache_key, json.dumps(issuers), ex=300)
    else:
        issuers = json.loads(cached)
    if issuer not in issuers:
        raise AuthenticationError("Issuer is not trusted by WebID")


def authenticate_request():
    """Verify the access token and the DPoP proof for this request.

    The access token in the Authorization header identifies the user that made
    this request. We check that an issuer listed in the user's profile signed
    the token.

    The DPoP proof shows that the caller holds the private key for this access
    token. We check that the signed HTTP method and URL match the request and
    verify the proof's signature with the client key identified by the token.

    The same DPoP proof can only be used once.

    On success, set flask.g.webid to the authenticated user's WebID.
    """
    try:
        authorization = flask.request.headers.get("Authorization", "")
        proofs = flask.request.headers.getlist("DPoP")
        if len(proofs) != 1 or "," in proofs[0]:
            raise AuthenticationError("Expected one DPoP proof")
        token = parse_authorization(authorization)
        # Unverified claims locate the issuer keys used to validate this same token.
        unverified = json.loads(cast(bytes, token.token.objects["payload"]))
        issuer = unverified["iss"]
        require_trusted_issuer(unverified["webid"], issuer)
        client = SolidClient(extensions.backend.backend)
        keys = client.get_issuer_signing_keys(issuer, token.token.jose_header.get("kid"))
        claims = verify_access_token(token, jwk.JWKSet.from_json(json.dumps(keys)))
        public_url = flask.current_app.config["BASE_URL"].rstrip("/") + flask.request.path
        verified = verify_proof(claims, proofs[0], flask.request.method, public_url)
        # A proof can be accepted for 60 seconds plus 5 seconds of clock skew.
        proof_key = hashlib.sha256(json.dumps([verified.proof_key_thumbprint, verified.proof_id]).encode()).hexdigest()
        store = flask.current_app.extensions["api_redis"]
        if not store.set("auth:proof:" + proof_key, "1", nx=True, ex=65):
            raise AuthenticationError("DPoP proof already used")
        flask.g.webid = verified.webid

    except (redis.RedisError, requests.RequestException, solid.RdfFetchError):
        return flask.jsonify({"error": "authentication_unavailable"}), 503
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, jws.JWException):
        return flask.jsonify({"error": "invalid_dpop_proof"}), 401, {"WWW-Authenticate": "DPoP"}
    return None


def require_signed_request(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        error = authenticate_request()
        if error is not None:
            return error
        return view(*args, **kwargs)

    return wrapped
