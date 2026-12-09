"""Generate ephemeral synthetic consumer inputs with a separate capable interpreter."""
import base64
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import mldsa
from pyasn1.codec.der import decoder
from pyasn1.error import PyAsn1Error
from pyasn1.type import tag, univ
from pyasn1_modules import rfc5208
from tests.test_ec_certificate import certificate, pem_cert, pem_key, rsa_key


def seed_only_pem(key, n):
    pem = pem_key(key)
    seed_type = univ.OctetString().subtype(implicitTag=tag.Tag(tag.tagClassContext, tag.tagFormatSimple, 0))
    try:
        der = base64.b64decode("".join(pem.splitlines()[1:-1]), validate=True)
        info, rest = decoder.decode(der, asn1Spec=rfc5208.PrivateKeyInfo())
        seed, tail = decoder.decode(info["privateKey"].asOctets(), asn1Spec=seed_type)
        if len(der) == 54 and not rest and not tail and len(seed) == 32:
            return pem
    except (ValueError, PyAsn1Error):
        pass  # ASN.1 exceptions may include input bytes; report only the parameter set.
    raise ValueError(f"Fixture producer did not emit seed-only PKCS#8 for ML-DSA-{n}")


def generate(root):
    root.mkdir(exist_ok=True)
    issuer = rsa_key()
    for n in (44, 65, 87):
        create = getattr(mldsa, f"MLDSA{n}PrivateKey").generate
        key = create()
        for suffix, data in (
                ("key", seed_only_pem(key, n)), ("encrypted", pem_key(key, b"synthetic")),
                ("other", seed_only_pem(create(), n)), ("leaf", pem_cert(certificate(key, issuer))),
                ("absent", pem_cert(certificate(key, issuer, usage=None))),
                ("forbidden", pem_cert(certificate(key, issuer, usage=x509.KeyUsage(
                    True, False, True, False, False, False, False, False, False))))):
            (root / f"{n}.{suffix}").write_text(data, encoding="ascii")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
