import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from nooshare_core.warehouse.executor.request_crypto import (
    ISSUE_SCHEMA,
    RequestCryptoError,
    build_issue_body,
    decrypt_request,
    decrypt_result,
    encrypt_request,
    encrypt_result,
    parse_issue_body,
)


def make_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def test_request_round_trip():
    private_pem, public_pem = make_keypair()
    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "6a5a9fca-5ea5-4e75-8dd5-f1b6b478be9a",
        "mode": "read",
        "sql": "SELECT current_database()",
        "commit": False,
    }
    encrypted = encrypt_request(request, public_pem)
    assert decrypt_request(encrypted, private_pem) == request


def test_result_round_trip():
    private_pem, public_pem = make_keypair()
    payload = {
        "schema_version": "nooshare-core.pg-execute.result.v1",
        "status": "success",
        "rows": [{"symbol": "600000", "value": 1.25}],
    }
    public_b64 = base64.b64encode(public_pem).decode("ascii")
    encrypted = encrypt_result(payload, public_b64)
    assert decrypt_result(encrypted, private_pem) == payload


def test_issue_body_requires_exact_envelope_fields():
    private_pem, public_pem = make_keypair()
    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "6a5a9fca-5ea5-4e75-8dd5-f1b6b478be9a",
        "mode": "read",
        "sql": "SELECT 1",
        "commit": False,
    }
    encrypted = encrypt_request(request, public_pem)
    body = json.dumps({
        "schema_version": ISSUE_SCHEMA,
        "encrypted_request_b64": encrypted,
        "result_public_key_b64": base64.b64encode(public_pem).decode("ascii"),
    })
    payload, result_key = parse_issue_body(body)
    assert payload == encrypted
    assert result_key == base64.b64encode(public_pem).decode("ascii")

    built_body = build_issue_body(request, public_pem, public_pem)
    built_payload, built_result_key = parse_issue_body(built_body)
    assert decrypt_request(built_payload, private_pem) == request
    assert built_result_key == result_key


def test_tampered_request_is_rejected():
    private_pem, public_pem = make_keypair()
    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "6a5a9fca-5ea5-4e75-8dd5-f1b6b478be9a",
        "mode": "read",
        "sql": "SELECT 1",
        "commit": False,
    }
    encrypted = encrypt_request(request, public_pem)
    raw = bytearray(base64.b64decode(encrypted))
    raw[-3] ^= 0x01
    tampered = base64.b64encode(raw).decode("ascii")
    with pytest.raises(RequestCryptoError):
        decrypt_request(tampered, private_pem)
