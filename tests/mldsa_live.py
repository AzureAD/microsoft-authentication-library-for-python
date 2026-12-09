"""Trusted-machine test only: python -m tests.mldsa_live (see docs/mldsa.rst)."""
import logging
import os
from pathlib import Path
import sys
import uuid

import jwt
import requests
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12

from msal import ConfidentialClientApplication, TokenCache
from tests.mldsa_verifier import verify_with_jdk


def main():
    env = os.environ
    if env.get("MSAL_MLDSA_TRUSTED_LIVE") != "1":
        raise ValueError("Explicit trusted-machine opt-in required")
    algorithm = env["MSAL_MLDSA_ALGORITHM"]
    oid = {"ML-DSA-44": 17, "ML-DSA-65": 18, "ML-DSA-87": 19}[algorithm]
    tenant, client = [str(uuid.UUID(env["MSAL_MLDSA_" + name]))
                      for name in ("TENANT_ID", "CLIENT_ID")]
    password = env.get("MSAL_MLDSA_PASSPHRASE")
    passbytes = password.encode() if password else None
    pfx = env.get("MSAL_MLDSA_PFX_PATH")
    if pfx:
        if env.get("MSAL_MLDSA_KEY_PATH") or env.get("MSAL_MLDSA_CERT_PATH"):
            raise ValueError("Choose exactly one credential route")
        key, cert, _ = pkcs12.load_key_and_certificates(Path(pfx).read_bytes(), passbytes, default_backend())
        credential = {"private_key_pfx_path": pfx}
    else:
        pem = Path(env["MSAL_MLDSA_CERT_PATH"]).read_text(encoding="ascii")
        cert = x509.load_pem_x509_certificate(pem.encode(), default_backend())
        key_pem = Path(env["MSAL_MLDSA_KEY_PATH"]).read_bytes()
        credential = {"private_key": key_pem, "public_certificate": pem}
    if not cert or cert.public_key_algorithm_oid.dotted_string != "2.16.840.1.101.3.4.3.{}".format(oid):
        raise ValueError("Unexpected registered leaf")
    print("PASS certificate loading", flush=True)
    if not pfx:
        key = serialization.load_pem_private_key(key_pem, passbytes, default_backend())
    if not key or key.public_key().public_bytes_raw() != cert.public_key().public_bytes_raw():
        raise ValueError("Private key missing or mismatched")
    print("PASS private-key access", flush=True)
    if password:
        credential["passphrase"] = password
    authority = "https://login.microsoftonline.com/" + tenant
    app = ConfidentialClientApplication(client, authority=authority, client_credential=credential,
                                       token_cache=TokenCache(), instance_discovery=False)
    endpoint = authority + "/oauth2/v2.0/token"
    calls = []

    def post(url, **kwargs):
        if url != endpoint or calls:
            raise ValueError("Unexpected token endpoint or repeated request")
        assertion = kwargs["data"]["client_assertion"]
        if jwt.get_unverified_header(assertion)["alg"] != algorithm:
            raise ValueError("Unexpected assertion algorithm")
        message, signature = assertion.rsplit(b".", 1)
        cert.public_key().verify(jwt.utils.base64url_decode(signature), message)
        print("PASS native assertion signing", flush=True)
        verify_with_jdk(env["MSAL_MLDSA_TEST_JDK"], algorithm, cert, assertion)
        print("PASS independent JDK verification", flush=True)
        calls.append(True)
        return requests.post(url, **kwargs, timeout=30, allow_redirects=False)

    scopes = [env["MSAL_MLDSA_SCOPE"]]
    result = app.acquire_token_for_client(scopes, post=post)
    if not calls or not result.get("access_token"):
        raise ValueError("Token endpoint exchange unsuccessful")
    print("PASS live ESTS token acquisition", flush=True)
    if not app.acquire_token_for_client(scopes, post=post).get("access_token"):
        raise ValueError("Token cache lookup failed")
    print("PASS fresh-cache exchange followed by cache hit")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        # Never include the response, credentials, assertion, or token in output.
        print("FAIL or BLOCKED at next stage ({})".format(type(exc).__name__), file=sys.stderr)
        sys.exit(1)
