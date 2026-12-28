"""RustFS storage client tests (mock S3 integration via moto)."""

from __future__ import annotations

import hashlib

import boto3
import pytest
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

from nooshare_data.config import RustFSConfig
from nooshare_data.storage import (
    RustFSClient,
    StorageBucketNotFoundError,
    StorageConfigurationError,
    StorageConnectionError,
    StorageError,
    StorageIntegrityError,
    StorageObjectNotFoundError,
)

pytestmark = pytest.mark.integration_mock

BUCKET = "test-bucket"


def _config(**overrides) -> RustFSConfig:
    values = {
        "endpoint": "http://s3.amazonaws.com",
        "access_key": "test-access-key",
        "secret_key": "test-secret-key-value",
        "bucket": BUCKET,
        "region": "us-east-1",
        "verify_ssl": False,
        "connect_timeout": 2.0,
        "read_timeout": 5.0,
    }
    values.update(overrides)
    return RustFSConfig(**values)


def _raw_client(config: RustFSConfig):
    return boto3.client(
        "s3",
        endpoint_url=config.endpoint,
        aws_access_key_id=config.access_key,
        aws_secret_access_key=config.secret_key,
        region_name=config.region,
        config=BotocoreConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def test_config_validation_and_secret_redaction():
    config = _config()
    text = repr(config)
    assert "test-access-key" not in text
    assert "test-secret-key-value" not in text
    assert config.safe_summary()["secret_key_configured"] is True
    with pytest.raises(StorageConfigurationError):
        RustFSClient(_config(access_key="", secret_key=""))
    with pytest.raises(StorageConfigurationError):
        RustFSClient(_config(endpoint=""))


def test_upload_download_metadata_list_and_health(tmp_path):
    config = _config()
    with mock_aws():
        raw = _raw_client(config)
        raw.create_bucket(Bucket=BUCKET)
        payload = b"\x00binary-payload\xff" * 10
        expected_digest = hashlib.sha256(payload).hexdigest()

        with RustFSClient(config) as client:
            health = client.check_bucket_health()
            assert health.ok is True
            assert health.bucket == BUCKET
            buckets = client.list_buckets()
            assert BUCKET in {item.name for item in buckets}
            assert client.check_bucket_health(BUCKET).ok is True

            uploaded = client.upload_bytes(
                payload,
                "data/sample.bin",
                content_type="application/octet-stream",
                metadata={"origin": "unit-test"},
            )
            assert uploaded.size == len(payload)
            assert uploaded.sha256 == expected_digest
            assert uploaded.etag

            assert client.object_exists("data/sample.bin") is True
            assert client.object_exists("data/missing.bin") is False

            metadata = client.get_object_metadata("data/sample.bin")
            assert metadata.bucket == BUCKET
            assert metadata.key == "data/sample.bin"
            assert metadata.size == len(payload)
            assert metadata.content_type == "application/octet-stream"
            assert metadata.sha256 == expected_digest
            assert metadata.metadata["origin"] == "unit-test"

            downloaded = client.download_bytes("data/sample.bin")
            assert downloaded.data == payload
            assert downloaded.sha256 == expected_digest
            assert downloaded.size == len(payload)
            assert client.verify_object("data/sample.bin") == expected_digest

            source = tmp_path / "source.bin"
            source.write_bytes(payload)
            file_upload = client.upload_file(source, "files/source.bin")
            assert file_upload.sha256 == expected_digest
            target = tmp_path / "downloaded.bin"
            file_download = client.download_file("files/source.bin", target)
            assert target.read_bytes() == payload
            assert file_download.sha256 == expected_digest
            assert file_download.path == target
            with pytest.raises(StorageError):
                client.download_file("files/source.bin", target, overwrite=False)

            listed = client.list_objects("data/")
            assert [item.key for item in listed] == ["data/sample.bin"]
            assert listed[0].size == len(payload)
            assert listed[0].etag == uploaded.etag
            assert {item.key for item in client.list_objects()} == {
                "data/sample.bin",
                "files/source.bin",
            }

            with pytest.raises(StorageObjectNotFoundError):
                client.get_object_metadata("data/missing.bin")
            with pytest.raises(StorageObjectNotFoundError):
                client.download_bytes("data/missing.bin")
            with pytest.raises(StorageBucketNotFoundError):
                client.check_bucket_health("missing-bucket")

        assert client._closed is True
        with pytest.raises(StorageError):
            client.list_buckets()
        client.close()

        # Close idempotent; plain raw client remains usable for tamper checks.
        raw.put_object(
            Bucket=BUCKET,
            Key="tampered.bin",
            Body=b"tampered content",
            Metadata={"sha256": expected_digest},
        )
        with RustFSClient(config) as tamper_client:
            with pytest.raises(StorageIntegrityError):
                tamper_client.download_bytes("tampered.bin")
            target = tmp_path / "tampered-target.bin"
            with pytest.raises(StorageIntegrityError):
                tamper_client.download_file("tampered.bin", target)
            assert not target.exists()

        raw.put_object(Bucket=BUCKET, Key="external.bin", Body=b"external")
        with RustFSClient(config) as external_client:
            assert external_client.download_bytes("external.bin").data == b"external"
            with pytest.raises(StorageIntegrityError):
                external_client.download_bytes("external.bin", expected_sha256="0" * 64)


def test_client_injection_and_close():
    class FakeS3:
        def __init__(self):
            self.closed = False

        def list_buckets(self):
            return {"Buckets": [{"Name": "injected"}]}

        def close(self):
            self.closed = True

    fake = FakeS3()
    client = RustFSClient(_config(), client=fake)
    assert [bucket.name for bucket in client.list_buckets()] == ["injected"]
    client.close()
    assert fake.closed is True


def test_connection_error_is_translated():
    class BrokenS3:
        def head_bucket(self, **kwargs):
            raise EndpointConnectionError(endpoint_url="http://s3.amazonaws.com")

    client = RustFSClient(_config(), client=BrokenS3())
    with pytest.raises(StorageConnectionError):
        client.check_bucket_health()
    client.close()
