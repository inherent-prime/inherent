"""The purge's object storage step (#464) against a real S3 API.

Uses only buckets it creates itself. `TEST_S3_ENDPOINT` defaults to the Compose
stack's s3rver, which has no versioning, so the versioned test skips there.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from temporalio.testing import ActivityEnvironment

from src.config.settings import Settings
from src.services.storage import StorageService
from src.temporal import shared_services
from src.temporal.activities.purge import count_uploaded_files, purge_uploaded_files
from src.temporal.models import PurgeWorkspaceInput, UploadedFilesCheck

pytestmark = [pytest.mark.compose, pytest.mark.asyncio]

ENDPOINT = os.getenv("TEST_S3_ENDPOINT", "http://localhost:19000")


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here."""
    yield


def _settings(bucket: str, endpoint: str = ENDPOINT) -> Settings:
    return Settings(
        DATABASE_URL="postgresql://unused",
        WEAVIATE_URL="http://unused",
        STORAGE_BACKEND="s3",
        STORAGE_BUCKET=bucket,
        AWS_S3_ENDPOINT=endpoint,
        AWS_ACCESS_KEY_ID=os.getenv("AWS_ACCESS_KEY_ID", "S3RVER"),
        AWS_SECRET_ACCESS_KEY=os.getenv("AWS_SECRET_ACCESS_KEY", "S3RVER"),
        AWS_REGION="us-east-1",
    )


@pytest.fixture
def s3(monkeypatch):
    bucket = f"purge-test-{uuid.uuid4().hex[:12]}"
    storage = StorageService(_settings(bucket))
    storage.connect()
    client = storage.get_backend("s3").client
    client.create_bucket(Bucket=bucket)
    db = MagicMock(count_uploads_outside_bucket=AsyncMock(return_value=0))
    monkeypatch.setattr(shared_services, "get_db_service", lambda: db)

    def use(settings: Settings) -> None:
        service = StorageService(settings)
        service.connect()
        monkeypatch.setattr(shared_services, "get_storage_service", lambda: service)
        monkeypatch.setattr("src.config.settings.get_settings", lambda: settings)

    def put(workspace_id: str, name: str = "f.txt") -> str:
        key = f"{workspace_id}/{uuid.uuid4()}/{name}"
        client.put_object(Bucket=bucket, Key=key, Body=b"x")
        return key

    def left(prefix: str) -> int:
        pages = client.get_paginator("list_objects").paginate(Bucket=bucket, Prefix=prefix)
        return sum(len(page.get("Contents", [])) for page in pages)

    use(_settings(bucket))
    yield SimpleNamespace(client=client, bucket=bucket, use=use, put=put, left=left)

    versions = client.get_bucket_versioning(Bucket=bucket).get("Status")
    operation = "list_object_versions" if versions else "list_objects"
    for page in client.get_paginator(operation).paginate(Bucket=bucket):
        for kind in ("Contents", "Versions", "DeleteMarkers"):
            for item in page.get(kind, []):
                extra = {"VersionId": item["VersionId"]} if versions else {}
                client.delete_object(Bucket=bucket, Key=item["Key"], **extra)
    client.delete_bucket(Bucket=bucket)


async def _run(step, workspace_id: str = "ws_1"):
    return await ActivityEnvironment().run(step, PurgeWorkspaceInput(workspace_id, "op"))


async def test_two_pages_are_deleted_and_the_neighbour_stays(s3):
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda _: s3.put("ws_1"), range(1005)))
    for workspace_id in ("ws_10", "ws_2"):
        s3.put(workspace_id)
    assert await _run(count_uploaded_files) == UploadedFilesCheck(s3.bucket, 1005)

    assert await _run(purge_uploaded_files) == 1005

    assert await _run(count_uploaded_files) == UploadedFilesCheck(s3.bucket, 0)
    assert (s3.left("ws_1/"), s3.left("ws_10/"), s3.left("ws_2/")) == (0, 1, 1)
    assert await _run(purge_uploaded_files) == 0, "running it again is harmless"


async def test_old_versions_and_delete_markers_are_deleted(s3):
    try:
        s3.client.put_bucket_versioning(
            Bucket=s3.bucket, VersioningConfiguration={"Status": "Enabled"}
        )
    except ClientError:
        pytest.skip("this S3 server has no bucket versioning")
    key = s3.put("ws_1")
    s3.client.put_object(Bucket=s3.bucket, Key=key, Body=b"second version")
    s3.client.delete_object(Bucket=s3.bucket, Key=key)
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda _: s3.put("ws_1"), range(1000)))
    s3.put("ws_10")
    assert await _run(count_uploaded_files) == UploadedFilesCheck(s3.bucket, 1003)

    assert await _run(purge_uploaded_files) == 1003

    assert await _run(count_uploaded_files) == UploadedFilesCheck(s3.bucket, 0)
    assert await _run(count_uploaded_files, "ws_10") == UploadedFilesCheck(s3.bucket, 1)


@pytest.mark.parametrize("step", [purge_uploaded_files, count_uploaded_files])
async def test_unreachable_storage_or_missing_bucket_is_an_error(s3, step):
    s3.put("ws_1")

    s3.use(_settings(s3.bucket, endpoint="http://127.0.0.1:1"))
    with pytest.raises(EndpointConnectionError):
        await _run(step)

    s3.use(_settings(f"{s3.bucket}-missing"))
    with pytest.raises(ClientError, match="NoSuchBucket"):
        await _run(step)

    assert s3.left("ws_1/") == 1
