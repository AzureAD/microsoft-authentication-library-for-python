"""Private validation companion. No compiler, provider search or network at runtime."""
import base64
import hashlib
import hmac
import sys
from functools import lru_cache
from pathlib import Path

from cffi import FFI
from pyasn1.codec.der import decoder, encoder
from pyasn1.error import PyAsn1Error
from pyasn1.type import tag, univ
from pyasn1_modules import rfc5208, rfc5280


_PARAMETERS = {
    "ML-DSA-44": ("2.16.840.1.101.3.4.3.17", 1, 1312, 2420),
    "ML-DSA-65": ("2.16.840.1.101.3.4.3.18", 2, 1952, 3309),
    "ML-DSA-87": ("2.16.840.1.101.3.4.3.19", 3, 2592, 4627),
}
_BINARIES = {
    "linux": ("libsymcrypt.so.103.13.0", "3e5f7d6ad1d7740fbce03ba884b6a3b51fc0a815f69715bf946c162619d7b849"),
    "win32": ("symcrypt.dll", "55532eb177f309cc68e23e44b58b68f86e0b06cd72405cdb497b53bba09a222a"),
}
_ABI = """
int SymCryptModuleInitEx(unsigned int, unsigned int);
void *SymCryptMlDsakeyAllocate(int);
void SymCryptMlDsakeyFree(void *);
int SymCryptMlDsakeySetValue(const unsigned char *, size_t, int, unsigned int, void *);
int SymCryptMlDsakeyGetValue(const void *, unsigned char *, size_t, int, unsigned int);
int SymCryptMlDsaSign(const void *, const unsigned char *, size_t, const unsigned char *,
                      size_t, unsigned int, unsigned char *, size_t);
"""


@lru_cache(maxsize=1)
def _library():
    try:
        name, digest = _BINARIES[sys.platform]
        path = Path(__file__).resolve().with_name(name)
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Unexpected SymCrypt library digest")
        ffi = FFI()
        ffi.cdef(_ABI)
        lib = ffi.dlopen(str(path))
        for symbol in ("SymCryptMlDsakeyAllocate", "SymCryptMlDsakeyFree",
                       "SymCryptMlDsakeySetValue", "SymCryptMlDsakeyGetValue", "SymCryptMlDsaSign"):
            getattr(lib, symbol)
        if lib.SymCryptModuleInitEx(103, 13):
            raise ValueError("Incompatible SymCrypt ABI")
        return ffi, lib
    except (AttributeError, KeyError, OSError, ValueError):
        raise ValueError("A compatible private SymCrypt validation wheel is required") from None


def _der(data, schema):
    value, rest = decoder.decode(data, asn1Spec=schema)
    if rest or encoder.encode(value) != data:
        raise ValueError()
    return value


def _algorithm(identifier, oid):
    if str(identifier["algorithm"]) != oid or identifier["parameters"].hasValue():
        raise ValueError()


def _decode(pem, leaf, oid, public_size):
    try:
        if len(pem) > 1024:
            raise ValueError()
        lines = pem.strip().splitlines()
        if (lines[0] != b"-----BEGIN PRIVATE KEY-----" or lines[-1] != b"-----END PRIVATE KEY-----"):
            raise ValueError()
        key = _der(base64.b64decode(b"".join(lines[1:-1]), validate=True), rfc5208.PrivateKeyInfo())
        if int(key["version"]) != 0 or key["attributes"].hasValue():
            raise ValueError()
        _algorithm(key["privateKeyAlgorithm"], oid)
        seed_type = univ.OctetString().subtype(implicitTag=tag.Tag(tag.tagClassContext, tag.tagFormatSimple, 0))
        seed = _der(key["privateKey"].asOctets(), seed_type).asOctets()
        spki = _der(leaf, rfc5280.Certificate())["tbsCertificate"]["subjectPublicKeyInfo"]
        _algorithm(spki["algorithm"], oid)
        if len(seed) != 32 or len(spki["subjectPublicKey"]) != public_size * 8:
            raise ValueError()
        return seed, spki["subjectPublicKey"].asOctets()
    except (PyAsn1Error, IndexError, ValueError, TypeError):
        raise ValueError("Expected matching ML-DSA certificate and unencrypted RFC 9881 seed-only PKCS#8") from None


class _Signer:
    def __init__(self, ffi, lib, handle, size):
        self._ffi, self._lib, self._handle, self._size = ffi, lib, handle, size

    def sign(self, message, *, context):
        if context != b"":
            raise ValueError("Expected empty ML-DSA context")
        signature = self._ffi.new("unsigned char[]", self._size)
        if self._lib.SymCryptMlDsaSign(self._handle, message, len(message), self._ffi.NULL, 0,
                                       0, signature, self._size):
            raise ValueError("SymCrypt ML-DSA signing failed")
        return self._ffi.buffer(signature)[:]


def load_signer(pem, leaf_der, algorithm):
    oid, params, public_size, size = _PARAMETERS[algorithm]
    seed, expected = _decode(pem, leaf_der, oid, public_size)
    ffi, lib = _library()
    handle = lib.SymCryptMlDsakeyAllocate(params)
    if handle == ffi.NULL:
        raise ValueError("Could not allocate SymCrypt ML-DSA key")
    try:
        if lib.SymCryptMlDsakeySetValue(seed, len(seed), 1, 0, handle):
            raise ValueError("Could not import SymCrypt ML-DSA seed")
        public = ffi.new("unsigned char[]", public_size)
        if lib.SymCryptMlDsakeyGetValue(handle, public, public_size, 3, 0):
            raise ValueError("Could not derive SymCrypt ML-DSA public key")
        if not hmac.compare_digest(ffi.buffer(public)[:], expected):
            raise ValueError("ML-DSA signing key does not match the leaf certificate")
        managed = ffi.gc(handle, lib.SymCryptMlDsakeyFree)
    except BaseException:
        lib.SymCryptMlDsakeyFree(handle)
        raise
    return _Signer(ffi, lib, managed, size)
