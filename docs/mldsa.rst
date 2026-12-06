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

* For PEM, use RFC 9881 **seed-only** PKCS#8. A PEM generated externally
  by the tested OpenSSL CLI with its default combined seed-and-expanded-key
  encoding did not load. In contrast, the pinned Python fixture producer
  (cryptography 50.0.2 with OpenSSL 4.0.3) serialized ML-DSA-44, -65 and -87
  as seed-only without an OpenSSL configuration override: each unencrypted
  PKCS#8 was 54 DER bytes with a 32-byte seed tagged ``[0]``. This describes
  that serializer, not a default shared by all producers. An already-loaded
  key is passed to the signer directly; MSAL never requests its private bytes.
* PFX is a separate route: ``pkcs12.load_key_and_certificates`` internally
  reserializes the key in the tested configuration. It works
  when the provider emits seed-only PKCS#8 (for example
  ``ml-dsa.output_formats=seed-only`` in the default provider configuration
  of an isolated process); it can fail even on a seed-only PFX when the
  provider emits combined keys. ``load_pkcs12`` is not interchangeable: the
  tested version rejected ML-DSA even when the tuple loader succeeded.
* MSAL does not change application-wide OpenSSL configuration, convert keys,
  or downgrade to RSA. Do not replace registered keys to work around an
  unsupported encoding. A Windows certificate-store handle alone is not a
  supported PFX or ``cryptography`` key.

Optional SymCrypt validation wheels (not released)
---------------------------------------------------

The private prototype uses the same credential dictionary. Native signing is
preferred, even with the companion installed. The fallback handles ML-DSA-44,
65 and 87 on **x86-64 Windows and generic Linux**. Its test pair is Python 3.9
with cryptography 45.0.7 (without native ML-DSA) and Python 3.13 with 50.0.2
(native preferred). The normal MSAL wheel does not add a dependency or change
the Python, cryptography or PyJWT floor.

* Accepted fallback input: one unencrypted ``PRIVATE KEY`` PEM string/bytes
  with canonical DER PKCS#8 version 0, no attributes, absent algorithm
  parameters, and a 32-byte RFC 9881 implicitly tagged seed. Supply the leaf
  and optional chain as the existing ``public_certificate`` PEM **string**.
  The leaf must have the matching subject OID, absent parameters, the exact
  derived public key, and the same signing KeyUsage allowed above.
* No fallback for encrypted PEM, PFX, raw/expanded/combined keys, DER input,
  certificate-store handles, loaded objects, SHA-1 thumbprint alone, ARM,
  32-bit Windows or macOS. Those credential formats already supported by a
  native provider continue to use it. There is no conversion or private-key
  export. Signer, permission, password, usage and mismatch errors do not
  trigger a second signing attempt. No system DLL/so, compiler, configuration
  change or runtime download is used.
* This is **not** a published ``msal[symcrypt]`` dependency. Only an explicit
  validation build (``MSAL_BUILD_SYMCRYPT_VALIDATION=1``) exposes the extra.
  Both validation distributions have private local versions. After provisioning
  the normal MSAL dependencies plus binary wheels of cffi and pyasn1-modules,
  install from an independently trusted, complete local wheelhouse::

      python -m pip install --no-index --only-binary=:all: --find-links WHEELHOUSE "msal[symcrypt]==1.39.0+symcrypt.validation"

  Do not remove ``--no-index`` or install a similarly named public package.
  For an application deployment, add ``--target APP_DIR`` to that same
  installation and put ``APP_DIR`` on the application's Python path. MSAL
  verifies both distributions' installed metadata and recorded Python files
  in the directory containing the loaded MSAL package; it does not search
  unrelated site-packages. Do not separately import the private companion.
  A same-named earlier module or a preloaded entry is rejected, not executed.
  As with other Python software, the installed application directory,
  interpreter and third-party dependencies must be trusted and protected
  against modification; wheel RECORD is an integrity check, not a signature.
  CI tests both installation layouts on x64 Ubuntu 24.04 and Windows Server
  2022 and 2025 using generated keys, not live tenant credentials.
  The branch workflow assembles and tests both wheels in-job; it publishes no
  companion or generated credential. The maintainer build command is
  ``python validation/symcrypt/build_wheel.py ARCHIVE WHEELHOUSE PLATFORM``
  (``win_amd64`` or ``linux_x86_64``). No SymCrypt source build is needed.

**Provenance and servicing.** Both binaries and their MIT license and third-party
notices come from the `microsoft/SymCrypt v103.13.0 release
<https://github.com/microsoft/SymCrypt/releases/tag/v103.13.0>`_,
commit ``286762b7730e2b780678f5ab11fef2b1bad639e0``. The wheel assembler
checks the release archive SHA-256 before reading named members. CFFI checks
the private binary digest, required exports and the nonfatal 103.13 ABI
initializer before importing a seed. MSAL Python maintainers own updating
these pins, reviewing the matching upstream ``inc/symcrypt.h`` and notices,
and rerunning both installed-wheel lanes. Upstream availability is **not**
product redistribution or compliance approval. Production release requires
owner/security/legal review, name reservation, supported platform and
servicing commitments and trusted package signing/publishing. No FIPS or
live service compatibility claim is made by this prototype.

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
