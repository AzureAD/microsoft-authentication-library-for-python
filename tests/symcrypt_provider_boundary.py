"""Installed native-capable consumer: isolate the certificate provider's decision."""
from contextlib import ExitStack
import os
from unittest.mock import Mock, patch

import pytest
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa
from msal import _mldsa

from tests.mldsa_verifier import verify_with_jdk
from tests.symcrypt_consumer import backend, inputs, installed
from tests.test_mldsa_certificate import application, transport


@pytest.mark.parametrize("error_type", [UnsupportedAlgorithm, ValueError])
def test_certificate_provider_boundary(inputs, error_type):
    n, _, read = inputs
    pem, leaf = read("key").encode(), read("leaf")
    cert = x509.load_pem_x509_certificate(leaf.encode())
    assert isinstance(serialization.load_pem_private_key(pem, None), getattr(mldsa, f"MLDSA{n}PrivateKey"))
    error = error_type("Certificate provider probe")
    probe = Mock(wraps=cert, public_key_algorithm_oid=cert.public_key_algorithm_oid, extensions=cert.extensions)
    probe.public_key.side_effect = error
    http = transport()
    credential = {"private_key": pem, "public_certificate": leaf}
    # Keep the initial key-loader failure identical. Only the leaf probe changes.
    with ExitStack() as patches:
        native = patches.enter_context(patch("msal.application._load_private_key_from_pem_str",
                                             side_effect=UnsupportedAlgorithm("Provider cannot load this key")))
        patches.enter_context(patch("msal.application._load_pem_leaf", return_value=probe))
        lookup = patches.enter_context(patch.object(_mldsa, "_validation_backend", wraps=_mldsa._validation_backend))
        load = patches.enter_context(patch.object(backend, "load_signer", wraps=backend.load_signer))
        if error_type is ValueError:
            with pytest.raises(ValueError) as raised:
                application(credential, http)
            assert raised.value is error
            lookup.assert_not_called()
            load.assert_not_called()
            assert not http.post_calls
        else:
            assert application(credential, http).acquire_token_for_client(["scope"])["access_token"]
            lookup.assert_called_once_with()
            load.assert_called_once()
            assert len(http.post_calls) == 1
            token = http.post_calls[0]["data"]["client_assertion"]
            verify_with_jdk(os.environ["MSAL_MLDSA_TEST_JDK"], f"ML-DSA-{n}", cert, token)
    native.assert_called_once()
    probe.public_key.assert_called_once_with()
