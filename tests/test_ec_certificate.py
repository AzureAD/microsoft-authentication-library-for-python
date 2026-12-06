import base64
import datetime
import hashlib
import json
import os
import unittest
import uuid
from unittest.mock import Mock, patch

import jwt
from cryptography import x509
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


def certificate(key, issuer_key=None, signing=True, content_commitment=False,
                issuer_hash=hashes.SHA256()):
    issuer_key = issuer_key or key
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")])
    return (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.timezone.utc)
                              - datetime.timedelta(days=1))
            .not_valid_after(datetime.datetime.now(datetime.timezone.utc)
                             + datetime.timedelta(days=1))
            .add_extension(x509.KeyUsage(
                digital_signature=signing, content_commitment=content_commitment,
                key_encipherment=False, data_encipherment=False,
                key_agreement=not (signing or content_commitment),
                key_cert_sign=False, crl_sign=False, encipher_only=False,
                decipher_only=False), critical=True)
            .sign(issuer_key, issuer_hash))


def pem_key(key, password=None):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password) if password
        else serialization.NoEncryption()).decode()


def pem_cert(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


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

    def verify(self, assertion, key, cert, algorithm, width, x5c=False):
        token = assertion.decode() if isinstance(assertion, bytes) else assertion
        header = jwt.get_unverified_header(token)
        self.assertEqual(algorithm, header["alg"])
        self.assertEqual(
            base64.urlsafe_b64encode(hashlib.sha256(
                cert.public_bytes(serialization.Encoding.DER)).digest()
            ).decode().rstrip("="), header["x5t#S256"])
        self.assertNotIn("x5t", header)
        self.assertEqual(x5c, "x5c" in header)
        if x5c:
            self.assertEqual(base64.b64encode(
                cert.public_bytes(serialization.Encoding.DER)).decode(),
                header["x5c"][0].replace("\n", ""))
        self.assertEqual(width, len(base64.urlsafe_b64decode(
            token.split(".")[2] + "==")))
        payload = jwt.decode(
            token, key.public_key(), algorithms=[algorithm],
            audience=DISCOVERY["token_endpoint"])
        self.assertEqual("client-id", payload["sub"])
        self.assertEqual("client-id", payload["iss"])

    def test_all_named_curves_pem_and_pfx(self, unused_discovery):
        for curve, algorithm, width in (
                (ec.SECP256R1(), "ES256", 64),
                (ec.SECP384R1(), "ES384", 96),
                (ec.SECP521R1(), "ES512", 132)):
            with self.subTest(curve=curve.name):
                key = ec.generate_private_key(curve)
                cert = certificate(key)
                credential = {"private_key": pem_key(key),
                              "public_certificate": pem_cert(cert),
                              "thumbprint": "AABB"}
                app, assertion = self.assertion(credential)
                self.verify(assertion, key, cert, algorithm, width, x5c=True)
                self.assertEqual(
                    assertion, app.client.client_assertion()
                    if callable(app.client.client_assertion) else assertion)
                refresher = app.client.client_assertion
                refresher._buf["expires_at"] = 0
                renewed = refresher()
                self.verify(renewed, key, cert, algorithm, width, x5c=True)
                self.assertNotEqual(
                    jwt.decode(assertion, key.public_key(), algorithms=[algorithm],
                               audience=DISCOVERY["token_endpoint"])["jti"],
                    jwt.decode(renewed, key.public_key(), algorithms=[algorithm],
                               audience=DISCOVERY["token_endpoint"])["jti"])

                path = os.path.join(
                    os.path.dirname(__file__), ".ec-{}.pfx".format(uuid.uuid4().hex))
                password = b"test-password"
                try:
                    with open(path, "wb") as stream:
                        stream.write(pkcs12.serialize_key_and_certificates(
                            b"leaf", key, cert, None,
                            serialization.BestAvailableEncryption(password)))
                    _, assertion = self.assertion({
                        "private_key_pfx_path": path,
                        "passphrase": password.decode()})
                    self.verify(assertion, key, cert, algorithm, width)
                    _, assertion = self.assertion({
                        "private_key_pfx_path": path,
                        "passphrase": password.decode(),
                        "public_certificate": True})
                    self.verify(assertion, key, cert, algorithm, width, x5c=True)
                finally:
                    if os.path.exists(path):
                        os.remove(path)

    def test_encrypted_pem_and_chain(self, unused_discovery):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = certificate(key)
        chain = certificate(rsa.generate_private_key(
            public_exponent=65537, key_size=2048))
        _, assertion = self.assertion({
            "private_key": pem_key(key, b"pass"), "passphrase": "pass",
            "public_certificate": pem_cert(cert) + pem_cert(chain)})
        self.verify(assertion, key, cert, "ES256", 64, x5c=True)
        self.assertEqual(2, len(jwt.get_unverified_header(assertion)["x5c"]))

    def test_content_commitment_only_leaf_is_accepted(self, unused_discovery):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = certificate(key, signing=False, content_commitment=True)
        _, assertion = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert)})
        self.verify(assertion, key, cert, "ES256", 64, x5c=True)

    def test_ec_leaf_signed_by_rsa_issuer_uses_ec_algorithm(self, unused_discovery):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = certificate(key, rsa.generate_private_key(
            public_exponent=65537, key_size=2048))
        _, assertion = self.assertion({
            "private_key": pem_key(key), "public_certificate": pem_cert(cert)})
        self.verify(assertion, key, cert, "ES256", 64, x5c=True)

    def test_public_rsa_issued_leaf_fixtures_select_subject_keys(
            self, unused_discovery):
        for filename, expected_key_type in (
                ("ecdsa-p256-rsa-issued.cer", ec.EllipticCurvePublicKey),
                ("rsa-3072-rsa-issued.cer", rsa.RSAPublicKey)):
            with self.subTest(fixture=filename):
                with open(os.path.join(os.path.dirname(__file__), filename), "rb") as stream:
                    cert = x509.load_der_x509_certificate(stream.read())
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
            cert = x509.load_pem_x509_certificate(stream.read())
        # Some supported backends already reject explicit parameters in
        # cert.public_key(); others normalize this fixture to secp256r1.
        with self.assertRaisesRegex(ValueError, "supported named curve"):
            ConfidentialClientApplication(
                "client-id", client_credential={
                    "private_key": pem_key(ec.generate_private_key(ec.SECP256R1())),
                    "public_certificate": pem_cert(cert)},
                authority="https://login.microsoftonline.com/tenant")

    def test_reject_missing_and_mismatched_ec_credentials(self, unused_discovery):
        key = ec.generate_private_key(ec.SECP256R1())
        other = ec.generate_private_key(ec.SECP256R1())
        for credential, message in (
                ({"private_key": pem_key(key), "thumbprint": "AABB"},
                 "public_certificate"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(other))},
                 "does not match"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(
                      ec.generate_private_key(ec.SECP384R1())))},
                 "different curves"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(
                      rsa.generate_private_key(public_exponent=65537, key_size=2048)))},
                 "EC leaf certificate"),
                ({"private_key": pem_key(key),
                  "public_certificate": pem_cert(certificate(key, signing=False))},
                 "key agreement"),
                ({"private_key": pem_key(ec.generate_private_key(ec.SECP256K1())),
                  "public_certificate": pem_cert(certificate(
                      ec.generate_private_key(ec.SECP256K1())))},
                 "Unsupported EC certificate curve"),
                ({"private_key": "not PEM", "public_certificate": pem_cert(certificate(key))},
                 "PEM|deserialize"),
                ({"public_certificate": pem_cert(certificate(key))},
                 "client_credential needs"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    ConfidentialClientApplication(
                        "client-id", client_credential=credential,
                        authority="https://login.microsoftonline.com/tenant")

    def test_pfx_supplied_leaf_must_match(self, unused_discovery):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = certificate(key)
        path = os.path.join(
            os.path.dirname(__file__), ".ec-{}.pfx".format(uuid.uuid4().hex))
        try:
            with open(path, "wb") as stream:
                stream.write(pkcs12.serialize_key_and_certificates(
                    b"leaf", key, cert, None, serialization.NoEncryption()))
            with self.assertRaisesRegex(ValueError, "does not match PFX leaf"):
                ConfidentialClientApplication(
                    "client-id", client_credential={
                        "private_key_pfx_path": path,
                        "public_certificate": pem_cert(certificate(key))},
                    authority="https://login.microsoftonline.com/tenant")
            _, assertion = self.assertion({
                "private_key_pfx_path": path,
                "public_certificate": pem_cert(cert) + pem_cert(certificate(
                    rsa.generate_private_key(public_exponent=65537, key_size=2048)))})
            self.verify(assertion, key, cert, "ES256", 64, x5c=True)
            self.assertEqual(2, len(jwt.get_unverified_header(assertion)["x5c"]))
        finally:
            if os.path.exists(path):
                os.remove(path)

    def test_loaded_rsa_key_and_pem_sign_valid_assertions(self, unused_discovery):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = certificate(key)
        pem = pem_key(key)
        for label, credential_key in (
                ("loaded", key), ("PEM string", pem), ("PEM bytes", pem.encode())):
            with self.subTest(key_form=label):
                _, assertion = self.assertion({
                    "private_key": credential_key, "public_certificate": pem_cert(cert)})
                claims = jwt.decode(assertion, cert.public_key(), algorithms=["PS256"],
                                    audience=DISCOVERY["token_endpoint"])
                self.assertEqual("client-id", claims["iss"])

    def test_rsa_cert_with_ec_issuer_remains_ps256(self, unused_discovery):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = certificate(key, ec.generate_private_key(ec.SECP256R1()))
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
        path = os.path.join(
            os.path.dirname(__file__), ".rsa-{}.pfx".format(uuid.uuid4().hex))
        try:
            with open(path, "wb") as stream:
                stream.write(pkcs12.serialize_key_and_certificates(
                    b"leaf", key, cert, None, serialization.NoEncryption()))
            _, pfx_assertion = self.assertion({"private_key_pfx_path": path})
            pfx_header = jwt.get_unverified_header(pfx_assertion)
            self.assertEqual("PS256", pfx_header["alg"])
            self.assertNotIn("x5c", pfx_header)
            self.assertIn("x5t#S256", pfx_header)
        finally:
            if os.path.exists(path):
                os.remove(path)

    def test_raw_assertion_bypasses_certificate_parsing(self, unused_discovery):
        _, assertion = self.assertion({
            "client_assertion": lambda: "external",
            "private_key": "invalid"})
        self.assertEqual("external", assertion)


if __name__ == "__main__":
    unittest.main()
