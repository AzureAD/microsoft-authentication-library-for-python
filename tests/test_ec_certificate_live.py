"""Opt-in registered P-256 application certificate test; no credentials in source."""
import os
import unittest

import jwt
import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12

from msal import ConfidentialClientApplication


class RegisteredEcCertificateTests(unittest.TestCase):
    def test_p256_pfx_real_token_and_cache(self):
        names = ("MSAL_EC_CLIENT_ID", "MSAL_EC_TENANT_ID", "MSAL_EC_PFX_PATH")
        values = {name: os.environ.get(name) for name in names}
        if not any(values.values()) and not any(os.environ.get(name) for name in (
                "MSAL_EC_PFX_PASSPHRASE", "MSAL_EC_SCOPE")):
            self.skipTest("Registered EC app configuration absent")
        for name in names:
            self.assertTrue(values[name], "{} is required for live test".format(name))
        passphrase = os.environ.get("MSAL_EC_PFX_PASSPHRASE")
        with open(values["MSAL_EC_PFX_PATH"], "rb") as stream:
            key, cert, _ = pkcs12.load_key_and_certificates(
                stream.read(), passphrase.encode() if passphrase else None, backend=default_backend())
        self.assertIsInstance(key, ec.EllipticCurvePrivateKey)
        self.assertEqual("secp256r1", key.curve.name)
        self.assertIsNotNone(cert)
        credential = {"private_key_pfx_path": values["MSAL_EC_PFX_PATH"]}
        if passphrase:
            credential["passphrase"] = passphrase
        app = ConfidentialClientApplication(
            values["MSAL_EC_CLIENT_ID"], client_credential=credential,
            authority="https://login.microsoftonline.com/{}".format(
                values["MSAL_EC_TENANT_ID"]))
        calls = []

        def post(url, **kwargs):
            assertion = kwargs["data"]["client_assertion"]
            header = jwt.get_unverified_header(assertion)
            self.assertEqual("ES256", header["alg"])
            self.assertIn("x5t#S256", header)
            self.assertNotIn("x5c", header)
            jwt.decode(assertion, cert.public_key(), algorithms=["ES256"],
                       audience=app.authority.token_endpoint)
            calls.append(url)
            return requests.post(url, **kwargs)

        scopes = [os.environ.get(
            "MSAL_EC_SCOPE", "https://graph.microsoft.com/.default")]
        first = app.acquire_token_for_client(scopes, post=post)
        self.assertIn("access_token", first, first.get("error_description"))
        second = app.acquire_token_for_client(scopes, post=post)
        self.assertEqual(first["access_token"], second.get("access_token"))
        self.assertEqual(1, len(calls))


if __name__ == "__main__":
    unittest.main()
