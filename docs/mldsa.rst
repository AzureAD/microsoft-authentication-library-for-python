ML-DSA certificate credentials
==============================

Pass the same certificate credential dictionary to
``ConfidentialClientApplication`` as for other certificate credentials::

    credential = {"private_key": key, "public_certificate": leaf_pem}
    # Or, for a supported PKCS#12 container:
    credential = {"private_key_pfx_path": pfx_path, "passphrase": passphrase}

``key`` can be a PKCS#8 PEM string, PEM bytes, or a loaded ``cryptography``
ML-DSA private key. Use ``passphrase`` for encrypted PEM. MSAL checks the key
against the leaf's **subject** public key; the CA's signature algorithm does
not determine the assertion algorithm. A private key and the existing SHA-1
``thumbprint`` option alone cannot produce a certificate SHA-256 thumbprint.
PEM ``public_certificate`` includes the supplied chain in ``x5c``; PFX omits
``x5c`` by default (set ``public_certificate=True`` to include the leaf).

An ML-DSA leaf may omit KeyUsage. If present, it must permit digitalSignature,
contentCommitment, keyCertSign or cRLSign, and must not permit keyEncipherment,
dataEncipherment, keyAgreement, encipherOnly or decipherOnly, even alongside
a signing usage. MSAL rejects incompatible usage before sending an assertion.

Native requirements
-------------------

The existing ``cryptography`` installation must expose ML-DSA key classes,
read the certificate and private key, and support signing on its OpenSSL
provider. A known working combination is cryptography 50.0.2 with its OpenSSL
4.0.3 wheel. The system ``openssl version`` may describe a different library.
No new minimum applies to RSA/ECDSA. Native signing signs the complete JWS
input with an empty context (`RFC 9964 <https://www.rfc-editor.org/rfc/rfc9964>`_).
Local signing does not establish that the identity service accepts the credential.

* With the tested wheel, use RFC 9881 **seed-only** PKCS#8. OpenSSL's default
  combined seed-and-expanded-key PEM did not load. An already-loaded key is
  passed to the signer directly; MSAL never requests its private bytes.
* The existing PFX route uses ``pkcs12.load_key_and_certificates``. In the
  tested configuration this loader internally reserializes the key. It works
  when the provider emits seed-only PKCS#8 (for example
  ``ml-dsa.output_formats=seed-only`` in the default provider configuration
  of an isolated process); it can fail even on a seed-only PFX when the
  provider emits combined keys. ``load_pkcs12`` is not interchangeable: the
  tested version rejected ML-DSA even when the tuple loader succeeded.
* MSAL does not change application-wide OpenSSL configuration, convert keys,
  or downgrade to RSA. Do not replace registered keys to work around an
  unsupported encoding. A Windows certificate-store handle alone is not a
  supported PFX or ``cryptography`` key.

Trusted validation
------------------

The pull-request job uses only generated credentials. To test a registered
credential on Server 2022 and 2025, run ``python -m tests.mldsa_live`` **only**
from a reviewed revision on a trusted machine, never from a pull-request job.
Supply the following through the existing protected job/secret references:

* ``MSAL_MLDSA_TRUSTED_LIVE=1``, ``MSAL_MLDSA_ALGORITHM`` (expected parameter
  set, not an MSAL option), ``MSAL_MLDSA_TENANT_ID``, ``MSAL_MLDSA_CLIENT_ID``,
  and ``MSAL_MLDSA_SCOPE`` (public-cloud tenant and an authorized resource).
* ``MSAL_MLDSA_PFX_PATH`` **or** ``MSAL_MLDSA_CERT_PATH`` and
  ``MSAL_MLDSA_KEY_PATH`` for PEM; optionally ``MSAL_MLDSA_PASSPHRASE``.
  Configure the authorized provider before starting Python; do not override
  machine policy or change registrations.
* ``MSAL_MLDSA_TEST_JDK``: trusted local JDK 24+ for independent signature
  verification. This is a validation tool, not a shipping requirement.

Run each available registered algorithm in a separate process. The harness
reports certificate loading, key access, native assertion signing, independent
verification, and an actual token exchange separately. It starts with an empty
cache and checks the second acquisition uses that cache. Do not enable HTTP
tracing, echo secret values, or retain token responses or assertions.
