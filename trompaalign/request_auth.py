import json
import time
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from jwcrypto import jwk, jws, jwt

# asymmetric signing algorithms supported by jwcrypto: RFC 9449 §4.3, item 5.
SIGNING_ALGORITHMS = [alg for alg in jws.default_allowed_algs if alg != "none" and not alg.startswith("HS")]


class AuthenticationError(ValueError):
    """Invalid credentials for this request."""


def _require(condition, message):
    if not condition:
        raise AuthenticationError(message)


def _request_uri(value):
    """Normalize the request origin and path for DPoP's htu comparison."""
    parts = urlsplit(value)
    port = parts.port
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    default_port = {"http": 80, "https": 443}.get(parts.scheme)
    authority = host if port in (None, default_port) else f"{host}:{port}"
    return urlunsplit((parts.scheme, authority, parts.path or "/", "", ""))


def _parse_token(token):
    parsed = jwt.JWT(algs=SIGNING_ALGORITHMS, expected_type="JWS", strict_serialization=True)
    parsed.leeway = 5
    parsed.deserialize(token)
    return parsed


def _verified_claims(token, key):
    token.validate(key)
    return json.loads(token.claims)


@dataclass(frozen=True)
class VerifiedRequest:
    """Verified WebID and proof details for replay tracking (RFC 9449 §11.1)."""

    webid: str
    proof_key_thumbprint: str
    proof_id: str


def verify_access_token(token, issuer_keys: jwk.JWKSet):
    """Verify the Solid access token with signing keys from its trusted issuer."""
    # jwcrypto also checks claim formats, expiry and not-before times (RFC 7519 §7.2).
    claims = _verified_claims(token, issuer_keys)
    audience = claims.get("aud")
    _require(audience == "solid" or isinstance(audience, list) and "solid" in audience, "Invalid audience")
    _require(claims.get("exp") is not None and claims.get("iat") is not None, "Missing token timestamps")
    return claims


def parse_authorization(authorization):
    scheme, token = authorization.split(" ", 1)
    _require(scheme.lower() == "dpop", "DPoP credentials required")
    return _parse_token(token)


def verify_proof(claims, proof: str, method: str, url: str) -> VerifiedRequest:
    """Verify the DPoP proof's signature with the browser's public key.

    Check that the key's thumbprint matches cnf.jkt in the access token and
    that the signed HTTP method and URL match the request.

    Returns:
        VerifiedRequest: The WebID from the verified access token, the proof
            key's thumbprint, and the proof ID (jti) used for replay detection.

    Raises:
        AuthenticationError: If required claims are missing, the proof or its
            signature is invalid, the key thumbprint differs from cnf.jkt,
            or the proof fails the method, URL, or freshness check.
    """
    try:
        # Check the proof's JWT format and DPoP type, and require a public-only key.
        # RFC 9449 §4.3, items 2–5 and 7.
        signed_proof = _parse_token(proof)
        header = signed_proof.token.jose_header
        _require(header.get("typ") == "dpop+jwt", "Invalid proof type")
        public = jwk.JWK(**header["jwk"])
        _require(not public.has_private, "Expected public proof key")

        # Verify the proof's signature, then confirm its key is the one the
        # issuer bound to the access token.
        # RFC 9449 §4.3, items 6 and 12.
        body = _verified_claims(signed_proof, public)
        thumbprint = public.thumbprint()
        _require(claims["cnf"]["jkt"] == thumbprint, "Proof key does not match access token")

        # Confirm the proof was made for this HTTP method and destination.
        # Compare the URL's scheme, authority and path; require htu to contain those parts alone.
        # RFC 9449 §4.3, items 8–9; §4.2 defines htu without query or fragment.
        _require(body.get("htm") == method, "Proof method mismatch")
        _require(_request_uri(body["htu"]) == _request_uri(url), "Proof URL mismatch")
        _require(
            not urlsplit(body["htu"]).query and not urlsplit(body["htu"]).fragment,
            "Proof URL includes query or fragment",
        )

        # Check that the token hash in the proof matches the access token we received.
        # RFC 9449 §4.3, item 12; §4.2 defines the hash encoding.
        # TODO: Pass the raw access token here and reactivate this check once
        # Clara uses an Inrupt release that includes ath in its DPoP proofs.
        # Upstream fix: https://github.com/inrupt/solid-client-authn-js/pull/4479
        # digest = base64.urlsafe_b64encode(hashlib.sha256(token.encode("ascii")).digest()).rstrip(b"=").decode()
        # _require(body.get("ath") == digest, "Proof access-token hash mismatch")

        # Accept proofs issued within the last minute, allowing the client's
        # clock to be up to five seconds ahead of ours.
        # RFC 9449 §4.3, item 11: check the proof's creation time is within an acceptable window.
        now = time.time()
        _require(now - 60 < body["iat"] <= now + 5, "Stale proof")

        # The proof identifier and key fingerprint identify a replay.
        # RFC 9449 §4.2: jti identifies the proof. §11.1: store it to detect repeated use.
        identifier = body.get("jti")
        _require(bool(identifier), "Missing proof identifier")
        return VerifiedRequest(claims["webid"], thumbprint, identifier)
    except AuthenticationError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, jws.JWException) as exc:
        # Report parsing and library validation failures as authentication errors.
        raise AuthenticationError("Invalid Solid credentials") from exc
