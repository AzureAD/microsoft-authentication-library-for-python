"""Explicit installed-wheel consumer lane; run from the external test directory."""
import os
from pathlib import Path
import sys
import sysconfig
from unittest.mock import Mock, patch

import jwt
import msal
import pytest
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm

from msal.oauth2cli.assertion import JwtAssertionCreator
from tests.mldsa_verifier import verify_with_jdk
from tests.test_ec_certificate import DISCOVERY, certificate, pem_cert, pem_key, rsa_key
from tests.test_mldsa_certificate import PARAMETERS, application, transport, verified_claims


@pytest.fixture(scope="module", autouse=True)
def installed_wheel():
    checkout = Path(os.environ["MSAL_SOURCE_ROOT"]).resolve()
    assert Path(msal.__file__).resolve().is_relative_to(Path(sysconfig.get_path("purelib")).resolve())
    assert not any(Path(p).resolve().is_relative_to(checkout) for p in sys.path)


@pytest.fixture(scope="module", params=PARAMETERS, ids=["44", "65", "87"])
def signer(request):
    from cryptography.hazmat.primitives.asymmetric import mldsa
    n, _, size = request.param
    key = getattr(mldsa, "MLDSA{}PrivateKey".format(n)).generate()
    return n, size, key, certificate(key, rsa_key())


@pytest.mark.parametrize("requested", ["absent", "matching", "none", "RS256"])
def test_caller_algorithm_header(signer, requested):
    n, size, key, _ = signer
    algorithm = f"ML-DSA-{n}"
    headers = {"kid": "caller-key"}
    if requested != "absent":
        headers["alg"] = algorithm if requested == "matching" else requested
    original = headers.copy()
    creator = JwtAssertionCreator(key, algorithm, headers=headers, sha256_thumbprint="aabb")
    assertion = creator.create_normal_assertion("audience", "issuer")
    assert headers == original
    assert jwt.get_unverified_header(assertion) == {
        "alg": algorithm, "typ": "JWT", "kid": "caller-key", "x5t#S256": "qrs"}
    message, signature = assertion.rsplit(b".", 1)
    raw = jwt.utils.base64url_decode(signature)
    assert len(raw) == size
    key.public_key().verify(raw, message, context=b"")


@pytest.mark.parametrize("bit", [None, "digital_signature", "content_commitment", "key_cert_sign", "crl_sign"])
def test_jdk_verifies_accepted_leaf(signer, bit):
    n, _, key, _ = signer
    usage = None if bit is None else x509.KeyUsage(
        digital_signature=bit == "digital_signature", content_commitment=bit == "content_commitment",
        key_cert_sign=bit == "key_cert_sign", crl_sign=bit == "crl_sign",
        key_encipherment=False, data_encipherment=False, key_agreement=False,
        encipher_only=False, decipher_only=False)
    cert = certificate(key, rsa_key(), usage=usage)
    http = transport()
    app = application({"private_key": key, "public_certificate": pem_cert(cert)}, http)
    assert app.acquire_token_for_client(["scope"])["access_token"]
    token = http.post_calls[0]["data"]["client_assertion"]
    jdk = os.environ["MSAL_MLDSA_TEST_JDK"]
    verify_with_jdk(jdk, f"ML-DSA-{n}", cert, token)
    message, signature = token.rsplit(b".", 1)
    with pytest.raises(ValueError, match="signature verification failed"):
        verify_with_jdk(jdk, f"ML-DSA-{n}", cert, message + b"A." + signature)


def check_call(call, cert, n, size, grant, fields):
    assert call["url"] == DISCOVERY["token_endpoint"]
    body = call["data"]
    assert body["grant_type"] == grant
    assert all(body[k] == value for k, value in fields.items())
    assert body["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
    token = body["client_assertion"]
    claims = verified_claims(token, cert, n, size, True)
    verify_with_jdk(os.environ["MSAL_MLDSA_TEST_JDK"], "ML-DSA-{}".format(n), cert, token)
    assert claims["exp"] - claims["iat"] == 600
    assert claims["custom"] == "preserved"
    return claims


@pytest.mark.parametrize("flow", ["client_credentials", "authorization_code", "refresh_token", "obo"])
def test_public_grant(signer, flow):
    n, size, key, cert = signer
    http = transport()
    app = application({"private_key": pem_key(key), "public_certificate": pem_cert(cert)},
                      http, {"custom": "preserved"})
    grant, fields = exercise_grant(app, flow)
    assert len(http.post_calls) == 1
    check_call(http.post_calls[0], cert, n, size, grant, fields)


def exercise_grant(app, flow):
    scope = ["api://resource/read"]
    grant, fields = flow, {}
    if flow == "client_credentials":
        result = app.acquire_token_for_client(scope)
        assert app.acquire_token_for_client(scope)["token_source"] == "cache"
    elif flow == "authorization_code":
        auth = app.initiate_auth_code_flow(scope, redirect_uri="https://app.example/callback",
                                           response_mode="form_post")
        result = app.acquire_token_by_auth_code_flow(auth, {"code": "code", "state": auth["state"]})
        fields = {"code": "code", "redirect_uri": auth["redirect_uri"]}
    elif flow == "refresh_token":
        result = app.acquire_token_by_refresh_token("refresh", scope)
        fields = {"refresh_token": "refresh"}
    else:
        result = app.acquire_token_on_behalf_of("incoming", scope)
        grant = "urn:ietf:params:oauth:grant-type:jwt-bearer"
        fields = {"assertion": "incoming", "requested_token_use": "on_behalf_of"}
    assert result.get("access_token")
    return grant, fields


def test_assertion_expiry_boundary(signer):
    n, size, key, cert = signer
    http = transport()
    app = application({"private_key": key, "public_certificate": pem_cert(cert)},
                      http, {"custom": "preserved"})
    # 600 s assertion lifetime, refreshed 60 s early, including at the boundary.
    start = 2_000_000_000
    with patch("msal.oauth2cli.assertion.time") as clock:
        for offset in (0, 539.999, 540, 600):
            clock.time.return_value = start + offset
            assert app.acquire_token_by_refresh_token("refresh", ["scope"])["access_token"]
    assert len(http.post_calls) == 4
    tokens = [c["data"]["client_assertion"] for c in http.post_calls]
    assert tokens[0] == tokens[1]
    assert tokens[2] == tokens[3]
    before, after = [check_call(http.post_calls[i], cert, n, size, "refresh_token",
                                {"refresh_token": "refresh"}) for i in (0, 2)]
    assert before["iat"] == start and before["exp"] == start + 600
    assert after["iat"] == start + 540 and before["jti"] != after["jti"]


@pytest.mark.parametrize("failure", ["mismatch", "capability", "signer"])
def test_failure_precedes_token_post(signer, failure):
    n, _, key, cert = signer
    credential = {"private_key": key, "public_certificate": pem_cert(cert)}
    http = transport()
    if failure == "mismatch":
        from cryptography.hazmat.primitives.asymmetric import mldsa
        credential["private_key"] = getattr(mldsa, "MLDSA{}PrivateKey".format(n)).generate()
        with pytest.raises(ValueError, match="does not match"):
            application(credential, http).acquire_token_for_client(["scope"])
    elif failure == "capability":
        credential["private_key"] = pem_key(key)
        with patch("cryptography.hazmat.primitives.serialization.load_pem_private_key",
                   side_effect=UnsupportedAlgorithm("backend unavailable")):
            with pytest.raises(ValueError, match="capable cryptography/OpenSSL"):
                application(credential, http).acquire_token_for_client(["scope"])
    else:
        denied = Mock(spec=type(key))
        denied.public_key.return_value = key.public_key()
        denied.sign.side_effect = PermissionError("key access denied")
        credential["private_key"] = denied
        with pytest.raises(PermissionError, match="key access denied"):
            application(credential, http).acquire_token_for_client(["scope"])
    assert not http.post_calls
