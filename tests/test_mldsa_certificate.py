import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import cryptography
import jwt
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from msal import ConfidentialClientApplication
from tests.http_client import MinimalResponse, RecordingHttpClient
from tests.mldsa_verifier import verify_with_jdk
from tests.test_ec_certificate import DISCOVERY, certificate, pem_cert, pem_key


PARAMETERS = ((44, 17, 2420), (65, 18, 3309), (87, 19, 4627))
REQUIRED = os.environ.get("MSAL_REQUIRE_MLDSA") == "1"


def transport():
    http = RecordingHttpClient()
    http.add_post_route(lambda call: call["url"] == DISCOVERY["token_endpoint"],
                        lambda _: MinimalResponse(status_code=200, text=json.dumps({
                            "access_token": "synthetic", "expires_in": 3600})))
    return http


def application(credential, http, claims=None):
    with patch("msal.authority.tenant_discovery", return_value=DISCOVERY):
        return ConfidentialClientApplication(
            "client-id", client_credential=credential, instance_discovery=False,
            http_client=http, client_claims=claims,
            authority="https://login.microsoftonline.com/tenant")


def verified_claims(token, cert, n, size, x5c):
    der = cert.public_bytes(serialization.Encoding.DER)
    expected = {"typ": "JWT", "alg": "ML-DSA-{}".format(n),
                "x5t#S256": base64.urlsafe_b64encode(
                    hashlib.sha256(der).digest()).rstrip(b"=").decode()}
    header = jwt.get_unverified_header(token)
    if x5c:
        assert der == base64.b64decode(header.pop("x5c")[0])
    assert expected == header
    message, signature = token.rsplit(b".", 1)
    assert b"=" not in token
    sig = jwt.utils.base64url_decode(signature)
    assert len(sig) == size
    cert.public_key().verify(sig, message, context=b"")
    claims = json.loads(jwt.utils.base64url_decode(message.split(b".")[1]))
    assert claims["iss"] == claims["sub"] == "client-id"
    assert claims["aud"] == DISCOVERY["token_endpoint"]
    return claims


class MlDsaCertificateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Older releases can consume external certificates without supporting
        # the X.509 builder used for these generated, RSA-issued certificates.
        try:
            from cryptography.hazmat.primitives.asymmetric import mldsa
            if int(cryptography.__version__.split(".")[0]) < 50:
                raise UnsupportedAlgorithm("Test certificate generation requires cryptography 50+")
            mldsa.MLDSA44PrivateKey.generate()
        except (ImportError, UnsupportedAlgorithm) as exc:
            if REQUIRED:
                raise
            raise unittest.SkipTest(str(exc))
        cls.mldsa = mldsa
        cls.issuer = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def acquire(self, credential):
        issued = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
        http = transport()
        app = application(credential, http, {"iat": issued, "custom": ["é", 2]})
        for _ in range(2):
            self.assertIn("access_token", app.acquire_token_for_client(["scope/.default"]))
        self.assertEqual(1, len(http.post_calls))
        token = http.post_calls[0]["data"]["client_assertion"]
        self.assertIsInstance(token, bytes)
        self.assertTrue(token == app.client.client_assertion())
        return app, token

    def verify(self, token, cert, n, size, x5c):
        claims = verified_claims(token, cert, n, size, x5c)
        message, signature = token.rsplit(b".", 1)
        sig = jwt.utils.base64url_decode(signature)
        public = cert.public_key()
        for bad_sig, bad_message in ((sig, message + b"0"),
                                     (bytes([sig[0] ^ 1]) + sig[1:], message)):
            with self.assertRaises(InvalidSignature):
                public.verify(bad_sig, bad_message)
        self.assertEqual(1735689600, claims["iat"])
        self.assertEqual(["é", 2], claims["custom"])
        self.assertIn("exp", claims)
        return claims["jti"]

    def test_key_usage(self):
        allowed = ("digital_signature", "content_commitment", "key_cert_sign", "crl_sign")
        forbidden = (("key_encipherment",), ("data_encipherment",), ("key_agreement",),
                     ("key_agreement", "encipher_only"), ("key_agreement", "decipher_only"))
        keys = allowed + ("key_encipherment", "data_encipherment", "key_agreement",
                          "encipher_only", "decipher_only")
        cases = [(None, True), ((), False), (allowed, True)] + [((bit,), True) for bit in allowed]
        cases += [(deny, False) for deny in forbidden]
        cases += [((bit,) + deny, False) for bit in allowed for deny in forbidden]
        for n, _, size in PARAMETERS:
            key = getattr(self.mldsa, "MLDSA{}PrivateKey".format(n)).generate()
            for bits, valid in cases:
                with self.subTest(n=n, bits=bits):
                    usage = None if bits is None else x509.KeyUsage(**{k: k in bits for k in keys})
                    cert = certificate(key, self.issuer, usage=usage)
                    cred = {"private_key": key, "public_certificate": pem_cert(cert)}
                    http = transport()
                    if valid:
                        app = application(cred, http)
                        self.assertIn("access_token", app.acquire_token_for_client(["scope/.default"]))
                        verified_claims(http.post_calls[0]["data"]["client_assertion"], cert, n, size, True)
                    else:
                        with self.assertRaisesRegex(ValueError, "KeyUsage"):
                            application(cred, http).acquire_token_for_client(["scope/.default"])
                        self.assertEqual(0, len(http.post_calls))
            # Invalid DER usage combinations that the public KeyUsage constructor disallows:
            # digitalSignature + encipherOnly/decipherOnly without keyAgreement.
            for der in ("03020081", "0303078080"):
                with self.subTest(n=n, malformed=der):
                    ext = x509.UnrecognizedExtension(x509.ExtensionOID.KEY_USAGE, bytes.fromhex(der))
                    cert = certificate(key, self.issuer, usage=ext)
                    http = transport()
                    with self.assertRaises(ValueError):
                        application({"private_key": key, "public_certificate": pem_cert(cert)},
                                    http).acquire_token_for_client(["scope/.default"])
                    self.assertEqual(0, len(http.post_calls))

    def test_pem_loaded_and_renewed_assertions(self):
        for n, oid, size in PARAMETERS:
            with self.subTest(parameter_set=n):
                key = getattr(self.mldsa, "MLDSA{}PrivateKey".format(n)).generate()
                cert = certificate(key, self.issuer)
                self.assertEqual("2.16.840.1.101.3.4.3.{}".format(oid),
                                 cert.public_key_algorithm_oid.dotted_string)
                password = secrets.token_bytes(16).hex()
                # A loaded provider key need not allow private material export.
                handle = Mock(spec=type(key))
                handle.sign.side_effect = key.sign
                handle.public_key.return_value = key.public_key()
                for supplied, extra in (
                        (pem_key(key), {}), (pem_key(key).encode(), {}),
                        (handle, {}), (pem_key(key, password.encode()), {"passphrase": password})):
                    app, token = self.acquire(dict(extra, private_key=supplied,
                        public_certificate=pem_cert(cert), thumbprint="AABB"))
                    jti = self.verify(token, cert, n, size, True)
                    app.client.client_assertion._buf["expires_at"] = 0
                    self.assertNotEqual(jti, self.verify(
                        app.client.client_assertion(), cert, n, size, True))
                handle.private_bytes.assert_not_called()
                handle.private_bytes_raw.assert_not_called()

    def test_ml_issuer_does_not_change_rsa_or_ec_subject_algorithm(self):
        issuer = self.mldsa.MLDSA65PrivateKey.generate()
        for key, expected in ((self.issuer, "PS256"),
                              (ec.generate_private_key(ec.SECP256R1()), "ES256")):
            cert = certificate(key, issuer, issuer_hash=None)
            self.assertEqual("2.16.840.1.101.3.4.3.18",
                             cert.signature_algorithm_oid.dotted_string)
            _, assertion = self.acquire({"private_key": key, "public_certificate": pem_cert(cert)})
            self.assertEqual(expected, jwt.get_unverified_header(assertion)["alg"])
            jwt.decode(assertion, cert.public_key(), algorithms=[expected],
                       audience=DISCOVERY["token_endpoint"])

    def test_mismatch_missing_malformed_and_unsupported(self):
        from cryptography.hazmat.primitives.serialization import pkcs12
        key = self.mldsa.MLDSA44PrivateKey.generate()
        leaf = certificate(key, self.issuer)
        cert = pem_cert(leaf)
        other = self.mldsa.MLDSA44PrivateKey.generate()
        for credential, message in (
                ({"private_key": other, "public_certificate": cert}, "does not match"),
                ({"private_key": self.issuer, "public_certificate": cert,
                  "thumbprint": "AB"}, "does not match"),
                ({"private_key": key, "public_certificate": pem_cert(
                    certificate(self.issuer))}, "matching ML-DSA leaf"),
                ({"private_key": key, "thumbprint": "AA"}, "SHA-1"),
                ({"public_certificate": cert}, "client_credential needs"),
                ({"private_key": "bad encoding", "public_certificate": cert}, "encoding")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.acquire(credential)
        with patch("msal.application._load_private_key_from_pem_str",
                   side_effect=UnsupportedAlgorithm("unsupported backend")):
            with self.assertRaisesRegex(ValueError, "capable cryptography/OpenSSL"):
                self.acquire({"private_key": pem_key(key), "public_certificate": cert})
        denied = Mock(spec=type(key))
        denied.public_key.return_value = key.public_key()
        denied.sign.side_effect = PermissionError("key access denied")
        with self.assertRaisesRegex(PermissionError, "key access denied"):
            self.acquire({"private_key": denied, "public_certificate": cert})
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory, "cert-only.p12")
            path.write_bytes(pkcs12.serialize_key_and_certificates(
                None, None, None, [leaf], serialization.NoEncryption()))
            with self.assertRaisesRegex(ValueError, "both private key and cert"):
                self.acquire({"private_key_pfx_path": str(path)})

    def test_provider_configured_pfx(self):
        from cryptography.hazmat.primitives.serialization import pkcs12
        java_home = os.environ.get("MSAL_MLDSA_TEST_JDK")
        if not java_home:
            if REQUIRED:
                self.fail("MSAL_MLDSA_TEST_JDK must point to a JDK 24+")
            self.skipTest("JDK 24+ credential generator not configured")
        keytool = str(Path(java_home, "bin", "keytool"))
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            for n, _, size in PARAMETERS:
                with self.subTest(parameter_set=n):
                    path = Path(directory, "{}.p12".format(n))
                    password = secrets.token_hex(16)
                    subprocess.run([keytool, "-genkeypair", "-alias", "leaf", "-dname",
                        "CN=ephemeral", "-keyalg", "ML-DSA-{}".format(n), "-storetype",
                        "PKCS12", "-keystore", str(path), "-storepass:env", "P12_PASSWORD"],
                        env=dict(os.environ, P12_PASSWORD=password), check=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    _, cert, _ = pkcs12.load_key_and_certificates(
                        path.read_bytes(), password.encode(), default_backend())
                    credential = {"private_key_pfx_path": str(path), "passphrase": password}
                    with self.assertRaisesRegex(ValueError, "passphrase"):
                        self.acquire(dict(credential, passphrase=password + "wrong"))
                    for send in (False, True):
                        _, token = self.acquire(dict(credential, public_certificate=send))
                        self.verify(token, cert, n, size, send)
                        if not send:
                            verify_with_jdk(java_home, "ML-DSA-{}".format(n), cert, token)
                    with self.assertRaisesRegex(ValueError, "does not match PFX leaf"):
                        self.acquire(dict(credential, public_certificate=pem_cert(
                            certificate(self.issuer))))
                    if n == 44:
                        rsa_path = Path(directory, "rsa.p12")
                        rsa_path.write_bytes(pkcs12.serialize_key_and_certificates(
                            None, self.issuer, certificate(self.issuer), None,
                            serialization.NoEncryption()))
                        with self.assertRaisesRegex(ValueError, "does not match PFX leaf"):
                            self.acquire({"private_key_pfx_path": str(rsa_path),
                                          "public_certificate": pem_cert(cert)})
