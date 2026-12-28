"""Hybrid encryption for owner-authenticated Pro PostgreSQL requests and results."""

from __future__ import annotations

import base64
import json
import secrets
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

REQUEST_SCHEMA = "nooshare-core.pg-execute.request.v1"
ISSUE_SCHEMA = "nooshare-core.pg-execute.issue.v1"
REQUEST_ENVELOPE_SCHEMA = "nooshare-core.pg-execute.request-envelope.v1"
RESULT_ENVELOPE_SCHEMA = "nooshare-core.pg-execute.result-envelope.v1"
REQUEST_AAD = b"nooshare-core.pg-execute.request.v1"
RESULT_AAD = b"nooshare-core.pg-execute.result.v1"
MAX_REQUEST_ENVELOPE_CHARS = 60_000
MAX_RESULT_PUBLIC_KEY_CHARS = 12_000
MAX_REQUEST_PLAINTEXT_BYTES = 32_768


class RequestCryptoError(ValueError):
    """A safe encrypted-request envelope error."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _decode_b64(value: str, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise RequestCryptoError(f"{field}_MISSING")
    try:
        return base64.b64decode(value, validate=True)
    except Exception as exc:
        raise RequestCryptoError(f"{field}_INVALID_BASE64") from exc


def load_rsa_public_key(pem: bytes):
    try:
        key = serialization.load_pem_public_key(pem)
    except Exception as exc:
        raise RequestCryptoError("PUBLIC_KEY_INVALID") from exc
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
        raise RequestCryptoError("PUBLIC_KEY_MUST_BE_RSA_2048_OR_STRONGER")
    return key


def load_rsa_private_key(value: str):
    if not isinstance(value, str) or not value.strip():
        raise RequestCryptoError("PRO_PG_REQUEST_PRIVATE_KEY_MISSING")
    normalized = value.lstrip("\ufeff").strip()
    if not normalized.startswith("-----BEGIN "):
        try:
            normalized = _decode_b64(normalized, "PRIVATE_KEY").decode("utf-8")
        except Exception as exc:
            raise RequestCryptoError("PRO_PG_REQUEST_PRIVATE_KEY_INVALID") from exc
    try:
        key = serialization.load_pem_private_key(
            normalized.replace("\r\n", "\n").encode("utf-8"),
            password=None,
        )
    except Exception as exc:
        raise RequestCryptoError("PRO_PG_REQUEST_PRIVATE_KEY_INVALID") from exc
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise RequestCryptoError("PRIVATE_KEY_MUST_BE_RSA_2048_OR_STRONGER")
    return key


def assert_private_key_matches_public_file(private_key_value: str, public_key_path) -> None:
    private_key = load_rsa_private_key(private_key_value)
    try:
        public_key = load_rsa_public_key(public_key_path.read_bytes())
    except OSError as exc:
        raise RequestCryptoError("REPOSITORY_REQUEST_PUBLIC_KEY_MISSING") from exc
    if private_key.public_key().public_numbers() != public_key.public_numbers():
        raise RequestCryptoError("PRO_PG_REQUEST_PRIVATE_KEY_MISMATCH")


def parse_issue_body(body: str) -> tuple[str, str]:
    if not isinstance(body, str) or len(body.encode("utf-8")) > 65_000:
        raise RequestCryptoError("ISSUE_BODY_INVALID_SIZE")
    try:
        payload = json.loads(body)
    except Exception as exc:
        raise RequestCryptoError("ISSUE_BODY_INVALID_JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version",
        "encrypted_request_b64",
        "result_public_key_b64",
    }:
        raise RequestCryptoError("ISSUE_BODY_INVALID_FIELDS")
    if payload["schema_version"] != ISSUE_SCHEMA:
        raise RequestCryptoError("ISSUE_SCHEMA_UNSUPPORTED")
    encrypted_request = payload["encrypted_request_b64"]
    result_public_key_b64 = payload["result_public_key_b64"]
    if not isinstance(encrypted_request, str) or len(encrypted_request) > MAX_REQUEST_ENVELOPE_CHARS:
        raise RequestCryptoError("ENCRYPTED_REQUEST_INVALID_SIZE")
    if not isinstance(result_public_key_b64, str) or len(result_public_key_b64) > MAX_RESULT_PUBLIC_KEY_CHARS:
        raise RequestCryptoError("RESULT_PUBLIC_KEY_INVALID_SIZE")
    _decode_b64(encrypted_request, "ENCRYPTED_REQUEST")
    result_public_key = _decode_b64(result_public_key_b64, "RESULT_PUBLIC_KEY")
    load_rsa_public_key(result_public_key)
    return encrypted_request, result_public_key_b64


def encrypt_request(request: dict[str, Any], request_public_key_pem: bytes) -> str:
    public_key = load_rsa_public_key(request_public_key_pem)
    plaintext = json.dumps(
        request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(plaintext) > MAX_REQUEST_PLAINTEXT_BYTES:
        raise RequestCryptoError("REQUEST_PLAINTEXT_TOO_LARGE")
    data_key = secrets.token_bytes(32)
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, REQUEST_AAD)
    wrapped_key = public_key.encrypt(
        data_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    envelope = {
        "schema_version": REQUEST_ENVELOPE_SCHEMA,
        "algorithm": "RSA-OAEP-SHA256+A256GCM",
        "wrapped_key_b64": base64.b64encode(wrapped_key).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }
    return base64.b64encode(
        json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def decrypt_request(encrypted_request_b64: str, private_key_value: str) -> dict[str, Any]:
    raw = _decode_b64(encrypted_request_b64, "ENCRYPTED_REQUEST")
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or envelope.get("schema_version") != REQUEST_ENVELOPE_SCHEMA:
            raise RequestCryptoError("REQUEST_ENVELOPE_SCHEMA_UNSUPPORTED")
        if envelope.get("algorithm") != "RSA-OAEP-SHA256+A256GCM":
            raise RequestCryptoError("REQUEST_ENVELOPE_ALGORITHM_UNSUPPORTED")
        private_key = load_rsa_private_key(private_key_value)
        wrapped_key = _decode_b64(envelope.get("wrapped_key_b64"), "WRAPPED_KEY")
        nonce = _decode_b64(envelope.get("nonce_b64"), "NONCE")
        ciphertext = _decode_b64(envelope.get("ciphertext_b64"), "CIPHERTEXT")
        data_key = private_key.decrypt(
            wrapped_key,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        plaintext = AESGCM(data_key).decrypt(nonce, ciphertext, REQUEST_AAD)
        if len(plaintext) > MAX_REQUEST_PLAINTEXT_BYTES:
            raise RequestCryptoError("REQUEST_PLAINTEXT_TOO_LARGE")
        request = json.loads(plaintext)
    except RequestCryptoError:
        raise
    except Exception as exc:
        raise RequestCryptoError("REQUEST_DECRYPTION_FAILED") from exc
    if not isinstance(request, dict):
        raise RequestCryptoError("REQUEST_MUST_BE_JSON_OBJECT")
    return request


def encrypt_result(payload: dict[str, Any], result_public_key_b64: str) -> bytes:
    public_key_pem = _decode_b64(result_public_key_b64, "RESULT_PUBLIC_KEY")
    public_key = load_rsa_public_key(public_key_pem)
    plaintext = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    data_key = secrets.token_bytes(32)
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, RESULT_AAD)
    wrapped_key = public_key.encrypt(
        data_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    envelope = {
        "schema_version": RESULT_ENVELOPE_SCHEMA,
        "algorithm": "RSA-OAEP-SHA256+A256GCM",
        "wrapped_key_b64": base64.b64encode(wrapped_key).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }
    return (json.dumps(envelope, sort_keys=True, indent=2) + "\n").encode("utf-8")


def build_issue_body(
    request: dict[str, Any],
    request_public_key_pem: bytes,
    result_public_key_pem: bytes,
) -> str:
    """Build the public Issue JSON wrapper; SQL remains encrypted in the body."""
    result_public_key = load_rsa_public_key(result_public_key_pem)
    if result_public_key.key_size < 2048:
        raise RequestCryptoError("RESULT_PUBLIC_KEY_MUST_BE_RSA_2048_OR_STRONGER")
    return json.dumps(
        {
            "schema_version": ISSUE_SCHEMA,
            "encrypted_request_b64": encrypt_request(request, request_public_key_pem),
            "result_public_key_b64": base64.b64encode(result_public_key_pem).decode("ascii"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def decrypt_result(encrypted_result: bytes, private_key_value: str) -> dict[str, Any]:
    try:
        envelope = json.loads(encrypted_result)
        if envelope.get("schema_version") != RESULT_ENVELOPE_SCHEMA:
            raise RequestCryptoError("RESULT_ENVELOPE_SCHEMA_UNSUPPORTED")
        private_key = load_rsa_private_key(private_key_value)
        data_key = private_key.decrypt(
            _decode_b64(envelope["wrapped_key_b64"], "WRAPPED_KEY"),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        plaintext = AESGCM(data_key).decrypt(
            _decode_b64(envelope["nonce_b64"], "NONCE"),
            _decode_b64(envelope["ciphertext_b64"], "CIPHERTEXT"),
            RESULT_AAD,
        )
        payload = json.loads(plaintext)
    except RequestCryptoError:
        raise
    except Exception as exc:
        raise RequestCryptoError("RESULT_DECRYPTION_FAILED") from exc
    if not isinstance(payload, dict):
        raise RequestCryptoError("RESULT_MUST_BE_JSON_OBJECT")
    return payload
