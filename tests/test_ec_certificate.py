import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from unittest.mock import Mock, patch

import jwt
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from msal.application import (
    ConfidentialClientApplication, _ec_assertion_algorithm,
    _extract_cert_and_thumbprints)
from tests.http_client import MinimalResponse


DISCOVERY = {
    "authorization_endpoint": "https://login.microsoftonline.com/tenant/authorize",
    "token_endpoint": "https://login.microsoftonline.com/tenant/oauth2/v2.0/token",
    "issuer": "https://login.microsoftonline.com/tenant",
}
CURVES = ((ec.SECP256R1(), "ES256", 64),
          (ec.SECP384R1(), "ES384", 96),
          (ec.SECP521R1(), "ES512", 132))


def ec_key(curve):
    return ec.generate_private_key(curve, default_backend())


def rsa_key():
    return rsa.generate_private_key(65537, 2048, default_backend())


def certificate(key, issuer_key=None, signing=True, content_commitment=False,
                issuer_hash=hashes.SHA256(), usage=True):
    issuer_key = issuer_key or key
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")])
    builder = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.timezone.utc)
                              - datetime.timedelta(days=1))
            .not_valid_after(datetime.datetime.now(datetime.timezone.utc)
                             + datetime.timedelta(days=1)))
    if usage is True:
        usage = x509.KeyUsage(
            digital_signature=signing, content_commitment=content_commitment,
            key_encipherment=False, data_encipherment=False,
            key_agreement=not (signing or content_commitment),
            key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False)
    if usage is not None:
        builder = builder.add_extension(usage, critical=True)
    return builder.sign(issuer_key, issuer_hash, default_backend())


def pem_key(key, password=None):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password) if password
        else serialization.NoEncryption()).decode()


def pem_cert(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


@contextmanager
def pfx_file(key, cert, password=None):
    if not hasattr(pkcs12, "serialize_key_and_certificates"):
        # 2.5 can load PFX but cannot generate the fixture. The floor job
        # supplies a test-only OpenSSL executable, never a production signer.
        openssl = os.environ.get("MSAL_TEST_OPENSSL")
        if not openssl:
            raise unittest.SkipTest("Generating PFX fixtures requires cryptography 3.0+ or MSAL_TEST_OPENSSL")
        with tempfile.TemporaryDirectory(dir=os.path.dirname(__file__)) as directory:
            leaf, private, pfx = [Path(directory, name) for name in ("leaf.pem", "key.pem", "test.pfx")]
            private.write_text(pem_key(key), encoding="ascii")
            leaf.write_text(pem_cert(cert), encoding="ascii")
            subprocess.run([openssl, "pkcs12", "-export", "-inkey", str(private),
                            "-in", str(leaf), "-out", str(pfx), "-keypbe", "PBE-SHA1-3DES",
                            "-certpbe", "PBE-SHA1-3DES", "-macalg", "sha1",
                            "-passout", "env:MSAL_TEST_PFX_PASS"],
                           env=dict(os.environ, MSAL_TEST_PFX_PASS=(password or b"").decode()),
                           check=True, capture_output=True)
            yield str(pfx)
        return
    path = os.path.join(os.path.dirname(__file__), ".test-{}.pfx".format(uuid.uuid4().hex))
    try:
        with open(path, "wb") as stream:
            stream.write(pkcs12.serialize_key_and_certificates(
                b"leaf", key, cert, None, serialization.BestAvailableEncryption(password)
                if password else serialization.NoEncryption()))
        yield path
    finally:
        if os.path.exists(path):
            os.remove(path)


@patch("msal.authority.tenant_discovery", return_value=DISCOVERY)
class EcCertificateTests(unittest.TestCase):
    def assertion(self, credential, scope="https://graph.microsoft.com/.default"):
        app = ConfidentialClientApplication(
            "client-id", client_credential=credential,
            authority="https://login.microsoftonline.com/tenant")
        captured = []

        def post(url, headers=None, data=None, **kwargs):
            captured.append(data["client_assertion"])
            return MinimalResponse(status_code=200, text=json.dumps({
                "access_token": "token", "expires_in": 3600}))

        self.assertEqual("token", app.acquire_token_for_client(
            [scope], post=post)["access_token"])
        self.assertEqual("token", app.acquire_token_for_client(
            [scope], post=post)["access_token"])
        self.assertEqual(1, len(captured))  # Token cache bypasses signing.
        return app, captured[0]

    def verify(self, assertion, cert, algorithm, width, x5c=False):
        token = assertion.decode() if isinstance(assertion, bytes) else assertion
        header = jwt.get_unverified_header(token)
        self.assertEqual("JWT", header["typ"])
        self.assertEqual({"typ", "alg", "x5t#S256"} | ({"x5c"} if x5c else set()),
                         set(header))
        self.assertEqual(algorithm, header["alg"])
        self.assertEqual(
            base64.urlsafe_b64encode(hashlib.sha256(
                cert.public_bytes(serialization.Encoding.DER)).digest()
            ).decode().rstrip("="), header["x5t#S256"])
        if x5c:
            self.assertEqual(base64.b64encode(
                cert.public_bytes(serialization.Encoding.DER)).decode(),
                header["x5c"][0].replace("\n", ""))
        self.assertEqual(width, len(base64.urlsafe_b64decode(
            token.split(".")[2] + "==")))
        payload = jwt.decode(
            token, cert.public_key(), algorithms=[algorithm],
            audience=DISCOVERY["token_endpoint"])
        self.assertEqual(DISCOVERY["token_endpoint"], payload["aud"])
        self.assertEqual("client-id", payload["sub"])
        self.assertEqual("client-id", payload["iss"])
        self.assertEqual(600, payload["exp"] - payload["iat"])
        self.assertTrue(payload["jti"])
        return payload

    def test_all_named_curves_pem_and_pfx(self, unused_discovery):
        for curve, algorithm, width in CURVES:
            with self.subTest(curve=curve.name):
                key = ec_key(curve)
                cert = certificate(key)
                credential = {"private_key": pem_key(key),
                              "public_certificate": pem_cert(cert),
                              "thumbprint": "AABB"}
                _, assertion = self.assertion(credential)
                self.verify(assertion, cert, algorithm, width, x5c=True)

                password = b"test-password"
                with self.subTest(format="pfx"), pfx_file(key, cert, password) as path:
                    _, assertion = self.assertion({
                        "private_key_pfx_path": path,
                        "passphrase": password.decode()})
                    self.verify(assertion, cert, algorithm, width)
                    _, assertion = self.assertion({
                        "private_key_pfx_path": path,
                        "passphrase": password.decode(),
                        "public_certificate": True})
                    self.verify(assertion, cert, algorithm, width, x5c=True)

    def test_public_grants_reuse_and_renew_assertion(self, unused_discovery):
        for curve, algorithm, width in CURVES:
            with self.subTest(curve=curve.name):
                key = ec_key(curve)
                cert = certificate(key)
                app = ConfidentialClientApplication(
                    "client-id", client_credential={
                        "private_key": pem_key(key), "public_certificate": pem_cert(cert)},
                    authority="https://login.microsoftonline.com/tenant",
                    client_claims={"custom": "preserved"})
                post = Mock(return_value=MinimalResponse(status_code=200, text=json.dumps({
                    "access_token": "token", "expires_in": 3600})))
                scope = ["api://resource/read"]
                flow = app.initiate_auth_code_flow(
                    scope, redirect_uri="https://app.example/callback", response_mode="form_post")
                grants = [
                    ("client_credentials", {}, lambda: app.acquire_token_for_client(scope, post=post)),
                    ("urn:ietf:params:oauth:grant-type:jwt-bearer",
                     {"assertion": "incoming", "requested_token_use": "on_behalf_of"},
                     lambda: app.acquire_token_on_behalf_of("incoming", scope, post=post)),
                    ("authorization_code", {"code": "code", "redirect_uri": flow["redirect_uri"]},
                     lambda: app.acquire_token_by_auth_code_flow(
                         flow, {"code": "code", "state": flow["state"]}, post=post)),
                    ("refresh_token", {"refresh_token": "refresh"},
                     lambda: app.acquire_token_by_refresh_token("refresh", scope, post=post)),
                ]
                assertions = []
                for count, (grant, fields, acquire) in enumerate(grants, 1):
                    with self.subTest(grant=grant):
                        self.assertEqual("token", acquire()["access_token"])
                        self.assertEqual(count, post.call_count)
                        args, kwargs = post.call_args
                        self.assertEqual(DISCOVERY["token_endpoint"], args[0])
                        data = kwargs["data"]
                        self.assertEqual(grant, data["grant_type"])
                        for name, value in fields.items():
                            self.assertEqual(value, data[name])
                        self.assertEqual("urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                                         data["client_assertion_type"])
                        assertions.append(data["client_assertion"])
                        claims = self.verify(assertions[-1], cert, algorithm, width, x5c=True)
                        self.assertEqual("preserved", claims["custom"])
                self.assertEqual(1, len(set(assertions)))
                # Advance only the assertion clock, not the token cache or JWT verifier.
                with patch("msal.oauth2cli.assertion.time") as clock:
                    clock.time.return_value = time.time() + 601
                    self.assertEqual("token", app.acquire_token_by_refresh_token(
                        "refresh", scope, post=post)["access_token"])
                self.assertEqual(len(grants) + 1, post.call_count)
                renewed = post.call_args[1]["data"]["client_assertion"]
                renewed_claims = jwt.decode(
                    renewed, cert.public_key(), algorithms=[algorithm],
                    audience=DISCOVERY["token_endpoint"], options={"verify_iat": False})
                self.assertNotEqual(claims["jti"], renewed_claims["jti"])

    def test_pem_and_pfx_supplied_leaf_require_backend(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        cert = certificate(key)
        pem = pem_cert(cert)
        load = x509.load_pem_x509_certificate

        def load_with_backend(data, backend):
            self.assertIs(default_backend(), backend)
            return load(data, backend)

        for credential in ({"private_key": pem_key(key)}, {"private_key_pfx_path": "pfx"}):
            with self.subTest(route=next(iter(credential))), patch(
                    "msal.application._parse_pfx",
                    return_value=(key,) + _extract_cert_and_thumbprints(cert) + (cert,)):
                with patch.object(x509, "load_pem_x509_certificate", side_effect=load_with_backend) as loader:
                    _, assertion = self.assertion(dict(credential, public_certificate=pem))
                    loader.assert_called_once()
                self.verify(assertion, cert, "ES256", 64, x5c=True)

    def test_encrypted_pem_and_chain(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        cert = certificate(key)
        chain = certificate(rsa_key())
        _, assertion = self.assertion({
            "private_key": pem_key(key, b"pass"), "passphrase": "pass",
            "public_certificate": pem_cert(cert) + pem_cert(chain)})
        self.verify(assertion, cert, "ES256", 64, x5c=True)
        self.assertEqual(2, len(jwt.get_unverified_header(assertion)["x5c"]))

    def test_content_commitment_only_leaf_is_accepted(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        cert = certificate(key, signing=False, content_commitment=True)
        _, assertion = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert)})
        self.verify(assertion, cert, "ES256", 64, x5c=True)

    def test_ec_leaf_signed_by_rsa_issuer_uses_ec_algorithm(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        cert = certificate(key, rsa_key())
        _, assertion = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert)})
        self.verify(assertion, cert, "ES256", 64, x5c=True)

    def test_public_rsa_issued_leaf_fixtures_select_subject_keys(
            self, unused_discovery):
        for filename, expected_key_type in (
                ("ecdsa-p256-rsa-issued.cer", ec.EllipticCurvePublicKey),
                ("rsa-3072-rsa-issued.cer", rsa.RSAPublicKey)):
            with self.subTest(fixture=filename):
                with open(os.path.join(os.path.dirname(__file__), filename), "rb") as stream:
                    cert = x509.load_der_x509_certificate(stream.read(), default_backend())
                self.assertNotEqual(cert.subject, cert.issuer)
                self.assertIsInstance(cert.public_key(), expected_key_type)
                sha256, _, x5c = _extract_cert_and_thumbprints(cert)
                leaf_der = cert.public_bytes(serialization.Encoding.DER)
                self.assertEqual(hashlib.sha256(leaf_der).hexdigest(), sha256)
                self.assertEqual(leaf_der, base64.b64decode(x5c[0]))

                public_key = cert.public_key()
                ec_key = Mock(curve=ec.SECP256R1())
                ec_key.public_key.return_value = public_key
                if filename.startswith("ecdsa"):
                    self.assertEqual("ES256", _ec_assertion_algorithm(ec_key, cert))
                else:
                    with self.assertRaisesRegex(ValueError, "EC leaf certificate"):
                        _ec_assertion_algorithm(ec_key, cert)

    def test_explicit_parameters_are_rejected_even_if_curve_is_recognized(
            self, unused_discovery):
        with open(os.path.join(
                os.path.dirname(__file__), "ec-explicit-parameters.pem"), "rb") as stream:
            explicit_pem = stream.read().decode()
        with self.assertRaisesRegex(ValueError, "supported named curve"):
            ConfidentialClientApplication(
                "client-id", client_credential={
                    "private_key": pem_key(ec_key(ec.SECP256R1())),
                    "public_certificate": explicit_pem},
                authority="https://login.microsoftonline.com/tenant")

    def test_reject_missing_and_mismatched_ec_credentials(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        other = ec_key(ec.SECP256R1())
        for credential, message in (
                ({"private_key": pem_key(key), "thumbprint": "AABB"},
                 "public_certificate"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(other))},
                 "does not match"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(
                      ec_key(ec.SECP384R1())))},
                 "different curves"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(
                      rsa_key()))},
                 "EC leaf certificate"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(key, signing=False))},
                 "key agreement"),
                ({"private_key": pem_key(ec_key(ec.SECP256K1())),
                  "public_certificate": pem_cert(certificate(
                      ec_key(ec.SECP256K1())))},
                 "Unsupported EC certificate curve"),
                ({"private_key": "not PEM", "public_certificate": pem_cert(certificate(key))},
                 "PEM|deserialize"),
                ({"private_key": pem_key(key), "public_certificate": "not a certificate"},
                 "PEM|load certificate"),
                ({"public_certificate": pem_cert(certificate(key))},
                 "client_credential needs"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    ConfidentialClientApplication(
                        "client-id", client_credential=credential,
                        authority="https://login.microsoftonline.com/tenant")

    def test_pfx_supplied_leaf_must_match(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        cert = certificate(key)
        with pfx_file(key, cert) as path:
            with self.assertRaisesRegex(ValueError, "does not match PFX leaf"):
                ConfidentialClientApplication(
                    "client-id", client_credential={
                        "private_key_pfx_path": path,
                        "public_certificate": pem_cert(certificate(key))},
                    authority="https://login.microsoftonline.com/tenant")
            _, assertion = self.assertion({
                "private_key_pfx_path": path,
                "public_certificate": pem_cert(cert) + pem_cert(certificate(rsa_key()))})
            self.verify(assertion, cert, "ES256", 64, x5c=True)
            self.assertEqual(2, len(jwt.get_unverified_header(assertion)["x5c"]))

    def test_loaded_rsa_key_and_pem_sign_valid_assertions(self, unused_discovery):
        key = rsa_key()
        cert = certificate(key)
        pem = pem_key(key)
        opaque = Mock(spec=key, wraps=key, key_size=key.key_size)
        opaque.private_bytes.side_effect = AssertionError("opaque key cannot be exported")
        for label, credential_key, password in (
                ("loaded", key, None), ("opaque signer", opaque, None),
                ("PEM string", pem, None), ("PEM bytes", pem.encode(), None),
                ("encrypted PEM", pem_key(key, b"secret"), "secret")):
            with self.subTest(key_form=label), patch(
                    "jwt.algorithms.load_pem_private_key",
                    side_effect=AssertionError("signing should reuse the validated RSA key")):
                _, assertion = self.assertion({
                    "private_key": credential_key, "passphrase": password,
                    "public_certificate": pem_cert(cert)})
                claims = jwt.decode(assertion, cert.public_key(), algorithms=["PS256"],
                                    audience=DISCOVERY["token_endpoint"])
                self.assertEqual("client-id", claims["iss"])
        opaque.sign.assert_called_once()

    def test_rsa_cert_with_ec_issuer_remains_ps256(self, unused_discovery):
        key = rsa_key()
        cert = certificate(key, ec_key(ec.SECP256R1()))
        _, assertion = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert)})
        header = jwt.get_unverified_header(assertion)
        self.assertEqual("PS256", header["alg"])
        self.assertIn("x5t#S256", header)
        _, manual = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert),
            "thumbprint": "AABB"})
        manual_header = jwt.get_unverified_header(manual)
        self.assertEqual("RS256", manual_header["alg"])
        self.assertEqual("qrs=", manual_header["x5t"])
        self.assertNotIn("x5t#S256", manual_header)
        self.assertEqual("client-id", jwt.decode(
            manual, cert.public_key(), algorithms=["RS256"], audience=DISCOVERY["token_endpoint"])["sub"])
        with self.subTest(format="pfx"), pfx_file(key, cert) as path:
            _, pfx_assertion = self.assertion({"private_key_pfx_path": path})
            pfx_header = jwt.get_unverified_header(pfx_assertion)
            self.assertEqual("PS256", pfx_header["alg"])
            self.assertNotIn("x5c", pfx_header)
            self.assertIn("x5t#S256", pfx_header)

    def test_raw_assertion_bypasses_certificate_parsing(self, unused_discovery):
        for supplied in (b"caller.assertion.bytes", "caller.assertion.text",
                         lambda: "caller.assertion.text"):
            with self.subTest(supplied=supplied):
                _, assertion = self.assertion({
                    "client_assertion": supplied, "private_key": "invalid"})
                self.assertEqual(supplied() if callable(supplied) else supplied, assertion)

    def test_signing_failure_does_not_fall_back_or_post(self, unused_discovery):
        key = ec_key(ec.SECP256R1())
        signer = Mock(spec=key, wraps=key, curve=key.curve, key_size=key.key_size)
        app = ConfidentialClientApplication(
            "client-id", client_credential={
                "private_key": signer, "public_certificate": pem_cert(certificate(key))},
            authority="https://login.microsoftonline.com/tenant")
        for failure in (RuntimeError("signing failed"), b"not a DER signature"):
            with self.subTest(failure=failure), patch("jwt.encode", wraps=jwt.encode) as encode:
                signer.sign.side_effect = [failure]
                post = Mock()
                with self.assertRaises(RuntimeError if isinstance(failure, RuntimeError) else ValueError):
                    app.acquire_token_for_client(["scope"], post=post)
                encode.assert_called_once()
                self.assertEqual("ES256", encode.call_args[1]["algorithm"])
                post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
