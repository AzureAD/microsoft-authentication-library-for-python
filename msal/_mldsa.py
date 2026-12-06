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
    try:
        from cryptography.hazmat.primitives.asymmetric import mldsa
    except ImportError as exc:
        if not required:
            return {}
        raise ValueError("ML-DSA requires a capable cryptography/OpenSSL provider") from exc
    return {
        "ML-DSA-44": mldsa.MLDSA44PrivateKey,
        "ML-DSA-65": mldsa.MLDSA65PrivateKey,
        "ML-DSA-87": mldsa.MLDSA87PrivateKey,
    }


def check_loader_capability(cert):
    from cryptography.exceptions import UnsupportedAlgorithm
    _key_types(required=True)
    try:
        cert.public_key()
    except UnsupportedAlgorithm as exc:
        raise ValueError("ML-DSA requires a capable cryptography/OpenSSL provider") from exc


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
    from cryptography import x509
    try:
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        return algorithm
    # encipherOnly and decipherOnly are defined only with keyAgreement.
    # Reject agreement itself rather than reading undefined properties.
    if (usage.key_encipherment or usage.data_encipherment or usage.key_agreement
            or not (usage.digital_signature or usage.content_commitment
                    or usage.key_cert_sign or usage.crl_sign)):
        raise ValueError("ML-DSA certificate KeyUsage must allow signing and forbid encipherment and agreement")
    return algorithm
