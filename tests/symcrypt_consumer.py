"""Run against installed validation wheels, never against the source tree."""
import base64
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sys
import sysconfig
import types
from unittest.mock import Mock, patch

import jwt
import msal
from msal import _symcrypt_loader
import pytest
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from tests.mldsa_verifier import verify_with_jdk
from tests.mldsa_wheel_consumer import exercise_grant
from tests.test_ec_certificate import DISCOVERY
from tests.test_mldsa_certificate import PARAMETERS, application, transport

backend = _symcrypt_loader.backend()


@pytest.fixture(scope="module", autouse=True)
def installed():
    for module, site in ((msal, "purelib"), (backend, "platlib")):
        root = Path(os.environ.get("MSAL_TEST_TARGET", sysconfig.get_path(site))).resolve()
        assert Path(module.__file__).resolve().parent.parent == root
    source = Path(os.environ["MSAL_SOURCE_ROOT"]).resolve()
    assert not any(Path(p).resolve().is_relative_to(source) for p in sys.path)


@pytest.fixture(params=PARAMETERS, ids=["44", "65", "87"])
def inputs(request):
    n, _, size = request.param
    return n, size, lambda suffix: (Path(os.environ["MSAL_SYMCRYPT_FIXTURES"])
                                    / f"{n}.{suffix}").read_text(encoding="ascii")


@pytest.mark.parametrize("flow", ["client_credentials", "authorization_code", "refresh_token", "obo"])
def test_real_provider(inputs, flow):
    n, size, read = inputs
    key, leaf = read("key"), read("absent" if flow == "obo" else "leaf")
    cert = x509.load_pem_x509_certificate(leaf.encode())
    capable = os.environ["MSAL_SYMCRYPT_MODE"] == "native"
    if not capable:
        with pytest.raises((UnsupportedAlgorithm, ValueError)):
            serialization.load_pem_private_key(key.encode(), None)
        with pytest.raises((UnsupportedAlgorithm, ValueError)):
            cert.public_key()
    # Native lane has the companion installed but must not even open the library.
    native_guard = (patch("msal._mldsa._validation_backend", side_effect=AssertionError("unexpected fallback"))
                    if capable else nullcontext())
    with native_guard, patch.object(backend, "_library", wraps=backend._library) as opened:
        http = transport()
        app = application({"private_key": key.encode() if flow == "obo" else key,
                           "public_certificate": leaf}, http, {"custom": "preserved"})
        grant, fields = exercise_grant(app, flow)
        assert opened.call_count == (0 if capable else 1)
    assert len(http.post_calls) == 1
    body = http.post_calls[0]["data"]
    assert body["grant_type"] == grant and all(body[k] == v for k, v in fields.items())
    assert body["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
    token = body["client_assertion"]
    der = cert.public_bytes(serialization.Encoding.DER)
    header = jwt.get_unverified_header(token)
    assert [base64.b64decode(value) for value in header.pop("x5c")] == [der]
    assert header == {
        "alg": f"ML-DSA-{n}", "typ": "JWT",
        "x5t#S256": base64.urlsafe_b64encode(hashlib.sha256(der).digest()).rstrip(b"=").decode()}
    _, payload, signature = token.split(b".")
    assert len(jwt.utils.base64url_decode(signature)) == size
    claims = json.loads(jwt.utils.base64url_decode(payload))
    assert claims["aud"] == DISCOVERY["token_endpoint"]
    assert claims["iss"] == claims["sub"] == "client-id"
    assert claims["exp"] - claims["iat"] == 600 and claims["custom"] == "preserved"
    verify_with_jdk(os.environ["MSAL_MLDSA_TEST_JDK"], f"ML-DSA-{n}", cert, token)


@pytest.mark.parametrize("case", ["mismatch", "forbidden", "malformed", "bad_password"])
def test_rejection_before_post(inputs, case):
    _, _, read = inputs
    credential = {"private_key": read("other" if case == "mismatch" else "key"),
                  "public_certificate": read("forbidden" if case == "forbidden" else "leaf")}
    if case == "malformed":
        credential["private_key"] = "not a private key"
    if case == "bad_password":
        credential.update(private_key=read("encrypted"), passphrase="wrong")
    http = transport()
    with pytest.raises(ValueError):
        application(credential, http).acquire_token_for_client(["scope"])
    assert not http.post_calls


@pytest.mark.parametrize("contents", [None, b"not the pinned SymCrypt library"])
def test_no_library_search(tmp_path, monkeypatch, contents):
    backend._library.cache_clear()
    package = tmp_path / "package"
    package.mkdir()
    name = backend._BINARIES[sys.platform][0]
    monkeypatch.setattr(backend, "__file__", str(package / "__init__.py"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_bytes(b"never load from CWD")
    if contents:
        (package / name).write_bytes(contents)
    with patch("cffi.FFI.dlopen", side_effect=AssertionError("unexpected loading")):
        with pytest.raises(ValueError, match="compatible private SymCrypt"):
            backend._library()
        if os.environ["MSAL_SYMCRYPT_MODE"] == "fallback":
            fixtures = Path(os.environ["MSAL_SYMCRYPT_FIXTURES"])
            http = transport()
            with pytest.raises(ValueError, match="compatible private SymCrypt"):
                application({"private_key": (fixtures / "44.key").read_bytes(),
                             "public_certificate": (fixtures / "44.leaf").read_text()}, http)
            assert not http.post_calls


@pytest.mark.parametrize("case", ["trailing", "expanded", "combined", "oid", "parameters", "version"])
def test_strict_key_encoding(inputs, case):
    from pyasn1.codec.der import decoder, encoder
    from pyasn1.type import univ
    from pyasn1_modules import rfc5208

    n, _, read = inputs
    leaf = x509.load_pem_x509_certificate(read("leaf").encode()).public_bytes(serialization.Encoding.DER)
    lines = read("key").splitlines()
    obj, _ = decoder.decode(base64.b64decode("".join(lines[1:-1])), asn1Spec=rfc5208.PrivateKeyInfo())
    if case == "expanded":
        obj["privateKey"] = encoder.encode(univ.OctetString(bytes(2560)))
    elif case == "combined":
        both = univ.SequenceOf(componentType=univ.OctetString())
        both.extend((bytes(32), bytes(2560)))
        obj["privateKey"] = encoder.encode(both)
    elif case == "oid":
        obj["privateKeyAlgorithm"]["algorithm"] = univ.ObjectIdentifier("1.2.3")
    elif case == "parameters":
        obj["privateKeyAlgorithm"]["parameters"] = encoder.encode(univ.Null(""))
    elif case == "version":
        obj["version"] = 1
    der = encoder.encode(obj) + (b"\x00" if case == "trailing" else b"")
    pem = b"\n".join((lines[0].encode(), base64.b64encode(der), lines[-1].encode()))
    with patch.object(backend, "_library", side_effect=AssertionError("unexpected import")):
        with pytest.raises(ValueError, match="seed-only"):
            backend.load_signer(pem, leaf, f"ML-DSA-{n}")


@pytest.mark.parametrize("case", ["oid", "parameters", "short_bits", "long_bits",
                                  "trailing", "noncanonical_length", "valid"])
def test_strict_leaf_encoding(inputs, case):
    from pyasn1.codec.der import decoder, encoder
    from pyasn1.type import univ
    from pyasn1_modules import rfc5280

    n, size, read = inputs
    key = read("key").encode()
    leaf = x509.load_pem_x509_certificate(read("leaf").encode()).public_bytes(serialization.Encoding.DER)
    if case == "valid":
        with patch.object(backend, "_library", wraps=backend._library) as opened:
            signer = backend.load_signer(key, leaf, f"ML-DSA-{n}")
            opened.assert_called_once_with()
        assert len(signer.sign(b"valid leaf control", context=b"")) == size
        return

    if case == "trailing":
        leaf += b"\x00"
    elif case == "noncanonical_length":
        # Same certificate content, but its outer length has a redundant leading zero.
        assert 0x80 < leaf[1] < 0xff
        leaf = leaf[:1] + bytes([leaf[1] + 1, 0]) + leaf[2:]
    else:
        cert, rest = decoder.decode(leaf, asn1Spec=rfc5280.Certificate())
        assert not rest
        spki = cert["tbsCertificate"]["subjectPublicKeyInfo"]
        if case == "oid":
            spki["algorithm"]["algorithm"] = univ.ObjectIdentifier("1.2.3")
        elif case == "parameters":
            spki["algorithm"]["parameters"] = encoder.encode(univ.Null(""))
        else:
            bits = spki["subjectPublicKey"].asBinary()
            spki["subjectPublicKey"] = univ.BitString(binValue=bits[:-1] if case == "short_bits" else bits + "0")
        leaf = encoder.encode(cert)

    with patch.object(backend, "_library", side_effect=AssertionError("unexpected native load")) as opened:
        with pytest.raises(ValueError, match="Expected matching ML-DSA certificate"):
            backend.load_signer(key, leaf, f"ML-DSA-{n}")
        opened.assert_not_called()


def test_native_error_no_export_or_fallback(inputs):
    _, _, read = inputs
    key = Mock()
    with patch("msal._mldsa._validation_backend", side_effect=AssertionError("unexpected fallback")):
        with pytest.raises(ValueError):
            application({"private_key": key, "public_certificate": read("leaf")}, transport())
    key.private_bytes.assert_not_called()
    if os.environ["MSAL_SYMCRYPT_MODE"] == "native":
        http = transport()
        with patch("msal._mldsa._validation_backend", side_effect=AssertionError("unexpected fallback")):
            with pytest.raises(ValueError):
                application({"private_key": "bad", "public_certificate": read("leaf")}, http)
        assert not http.post_calls


def test_cache_refresh(inputs):
    n, _, read = inputs
    http = transport()
    leaf = read("leaf")
    cert = x509.load_pem_x509_certificate(leaf.encode())
    app = application({"private_key": read("key"), "public_certificate": leaf}, http)
    with patch("msal.oauth2cli.assertion.time") as clock:
        for offset in (0, 539.999, 540):
            clock.time.return_value = 2_000_000_000 + offset
            assert app.acquire_token_by_refresh_token("refresh", ["scope"])["access_token"]
    before, reused, after = [call["data"]["client_assertion"] for call in http.post_calls]
    assert before == reused and before != after
    for token in (before, after):
        verify_with_jdk(os.environ["MSAL_MLDSA_TEST_JDK"], f"ML-DSA-{n}", cert, token)


@pytest.mark.parametrize("shadow", ["cwd", "earlier_path", "sys_modules"])
def test_refuse_shadow_without_loading(tmp_path, monkeypatch, shadow):
    name = "msal_symcrypt_validation"
    if shadow == "sys_modules":
        entry = types.ModuleType(name)
        entry.__file__ = backend.__file__
        entry.__spec__ = backend.__spec__
        monkeypatch.setitem(sys.modules, name, entry)
    else:
        (tmp_path / (name + ".py")).write_text("", encoding="utf-8")
        if shadow == "cwd":
            monkeypatch.chdir(tmp_path)
            monkeypatch.syspath_prepend("")
        else:
            monkeypatch.syspath_prepend(str(tmp_path))
    with patch.object(_symcrypt_loader, "_load_verified") as load:
        with pytest.raises(ValueError, match="private SymCrypt validation wheel"):
            _symcrypt_loader.backend()
        if os.environ["MSAL_SYMCRYPT_MODE"] == "fallback":
            fixtures = Path(os.environ["MSAL_SYMCRYPT_FIXTURES"])
            http = transport()
            with pytest.raises(ValueError, match="private SymCrypt validation wheel"):
                application({"private_key": (fixtures / "44.key").read_bytes(),
                             "public_certificate": (fixtures / "44.leaf").read_text()}, http)
            assert not http.post_calls
        load.assert_not_called()
    if shadow != "sys_modules":
        assert name not in sys.modules


@pytest.mark.parametrize("case", ["missing_msal_metadata", "missing_companion_metadata",
                                  "invalid_identity", "invalid_record", "modified_source"])
def test_refuse_invalid_installed_metadata(case):
    root = Path(msal.__file__).resolve().parents[1]
    msal_info, = root.glob("msal-*.dist-info")
    companion_info, = root.glob("msal_symcrypt_validation-*.dist-info")
    edited = {"missing_msal_metadata": msal_info / "METADATA",
              "missing_companion_metadata": companion_info / "METADATA",
              "invalid_identity": companion_info / "METADATA",
              "invalid_record": companion_info / "RECORD",
              "modified_source": Path(backend.__file__)}[case]
    original = edited.read_bytes()
    try:
        if case.startswith("missing"):
            edited.unlink()
        elif case == "invalid_record":
            edited.write_bytes(b"")
        elif case == "invalid_identity":
            edited.write_bytes(b"Name: other\nVersion: 0.0.0+validation.103.13.0\n")
        else:
            edited.write_bytes(original + b"\n")
        with patch.object(_symcrypt_loader, "_load_verified") as load:
            with pytest.raises(ValueError, match="private SymCrypt validation wheel"):
                _symcrypt_loader.backend()
            load.assert_not_called()
    finally:
        edited.write_bytes(original)


def test_import_failure_frees_native_handle(inputs):
    n, _, read = inputs
    leaf = x509.load_pem_x509_certificate(read("leaf").encode()).public_bytes(serialization.Encoding.DER)
    ffi, lib = backend._library()
    fault = Mock(wraps=lib)
    fault.SymCryptMlDsakeySetValue.return_value = 1
    with patch.object(backend, "_library", return_value=(ffi, fault)):
        with pytest.raises(ValueError, match="import SymCrypt"):
            backend.load_signer(read("key").encode(), leaf, f"ML-DSA-{n}")
    fault.SymCryptMlDsakeyFree.assert_called_once()


def test_sign_failure_no_token_post(inputs):
    n, _, read = inputs
    ffi, lib = backend._library()
    fault = Mock(wraps=lib)
    fault.SymCryptMlDsaSign.return_value = 1
    leaf = x509.load_pem_x509_certificate(read("leaf").encode()).public_bytes(serialization.Encoding.DER)
    with patch.object(backend, "_library", return_value=(ffi, fault)):
        signer = backend.load_signer(read("key").encode(), leaf, f"ML-DSA-{n}")
    http = transport()
    if os.environ["MSAL_SYMCRYPT_MODE"] == "fallback":
        with patch.object(backend, "load_signer", return_value=signer):
            with pytest.raises(ValueError, match="signing failed"):
                application({"private_key": read("key"), "public_certificate": read("leaf")},
                            http).acquire_token_for_client(["scope"])
    else:
        with pytest.raises(ValueError, match="signing failed"):
            signer.sign(b"validation", context=b"")
    assert not http.post_calls
