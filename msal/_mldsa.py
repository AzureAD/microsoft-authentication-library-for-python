"""Certificate-bound ML-DSA support; no optional crypto imports at module load."""

_SUBJECT_ALGORITHMS = {
    "2.16.840.1.101.3.4.3.17": "ML-DSA-44",
    "2.16.840.1.101.3.4.3.18": "ML-DSA-65",
    "2.16.840.1.101.3.4.3.19": "ML-DSA-87",
}


def subject_algorithm(cert):
    oid = getattr(cert, "public_key_algorithm_oid", None)
    return _SUBJECT_ALGORITHMS.get(getattr(oid, "dotted_string", None))


def _key_types(required):
    from importlib import import_module
    name = "cryptography.hazmat.primitives.asymmetric.mldsa"
    try:
        mldsa = import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        if not required:
            return {}
        raise ValueError("ML-DSA requires a capable cryptography/OpenSSL provider") from exc
    return {
        "ML-DSA-44": mldsa.MLDSA44PrivateKey,
        "ML-DSA-65": mldsa.MLDSA65PrivateKey,
        "ML-DSA-87": mldsa.MLDSA87PrivateKey,
    }


def _validation_backend():
    from ._symcrypt_loader import backend
    return backend().load_signer


def load_pem(credential, passphrase, cert, native_loader):
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.serialization import Encoding

    algorithm = subject_algorithm(cert)
    try:
        key = native_loader(credential, passphrase)
    except (ValueError, UnsupportedAlgorithm) as exc:
        if not algorithm:
            raise
        if _key_types(required=False):
            try:
                cert.public_key()
            except UnsupportedAlgorithm:
                pass
            else:
                # The native provider recognizes this family. Never retry bad
                # input, decryption or generic native failures with another key loader.
                if isinstance(exc, UnsupportedAlgorithm):
                    raise ValueError("ML-DSA key loading requires a capable cryptography/OpenSSL provider") from exc
                raise ValueError("Could not load ML-DSA private key: check the passphrase "
                                 "and use supported seed-only PKCS#8 encoding") from exc
        pem = credential.encode("utf-8") if isinstance(credential, str) else credential
        if passphrase is not None or not pem.lstrip().startswith(b"-----BEGIN PRIVATE KEY-----"):
            raise ValueError("SymCrypt accepts only unencrypted seed-only PKCS#8")
        validate_usage(cert)
        return _validation_backend()(pem, cert.public_bytes(Encoding.DER), algorithm), algorithm
    return key, assertion_algorithm(key, cert)


def assertion_algorithm(key, cert):
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    algorithm = subject_algorithm(cert)
    if not algorithm and isinstance(key, (ec.EllipticCurvePrivateKey, rsa.RSAPrivateKey)):
        return None
    classes = _key_types(required=bool(algorithm))
    if not algorithm:
        if isinstance(key, tuple(classes.values())):
            raise ValueError(
                "ML-DSA requires a matching ML-DSA leaf in public_certificate or "
                "private_key_pfx_path; a SHA-1 thumbprint alone is insufficient")
        return None
    if (not isinstance(key, classes[algorithm])
            or key.public_key().public_bytes_raw() != cert.public_key().public_bytes_raw()):
        raise ValueError("ML-DSA signing key does not match the leaf certificate")
    validate_usage(cert)
    return algorithm


def validate_usage(cert):
    from cryptography import x509
    try:
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        return
    # encipherOnly and decipherOnly are defined only with keyAgreement.
    # Reject agreement itself rather than reading undefined properties.
    if (usage.key_encipherment or usage.data_encipherment or usage.key_agreement
            or not (usage.digital_signature or usage.content_commitment
                    or usage.key_cert_sign or usage.crl_sign)):
        raise ValueError("ML-DSA certificate KeyUsage must allow signing and forbid encipherment and agreement")
