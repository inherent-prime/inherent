"""The purge's object storage step (#464), against a fake S3 client.

The same rules run against a real S3 API in test_purge_uploaded_files_compose.py.
"""

# boto3 names its arguments `Bucket`, `Prefix` and `Delete`.
# ruff: noqa: N803

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import ClientError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from src.api.ownership import require_storage_path_workspace_prefix
from src.services.uploaded_files import UploadedFiles, upload_prefix
from src.temporal import shared_services
from src.temporal.activities.purge import count_uploaded_files, purge_uploaded_files
from src.temporal.models import PurgeWorkspaceInput, UploadedFilesCheck


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """No database here."""
    yield


def _upload(workspace_id: str, name: str = "f.txt") -> str:
    return f"{workspace_id}/{uuid.uuid4()}/{name}"


class _FakeS3:
    """One bucket. `versions` maps a key to its version ids (None: not versioned)."""

    page_size = 1000

    def __init__(self, *keys: str, versioning: str | None = None) -> None:
        self.objects = {(key, None) for key in keys}
        self.versioning = versioning
        self.refuse: set[str] = set()
        self.buckets: set[str] = set()

    def get_bucket_versioning(self, Bucket: str) -> dict:
        self.buckets.add(Bucket)
        return {"Status": self.versioning} if self.versioning else {}

    def get_paginator(self, operation: str):
        versions = {"list_objects": False, "list_object_versions": True}[operation]

        def paginate(Bucket: str, Prefix: str):
            self.buckets.add(Bucket)
            found = sorted(o for o in self.objects if o[0].startswith(Prefix))
            for start in range(0, len(found) or 1, self.page_size):
                page = found[start : start + self.page_size]
                if not versions:
                    yield {"Contents": [{"Key": k, "Size": 1} for k, _ in page]}
                    continue
                items = [{"Key": k, "VersionId": v} for k, v in page]
                yield {
                    "Versions": [i for i in items if not i["VersionId"].startswith("marker")],
                    "DeleteMarkers": [i for i in items if i["VersionId"].startswith("marker")],
                }

        return SimpleNamespace(paginate=paginate)

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:
        self.buckets.add(Bucket)
        assert 0 < len(Delete["Objects"]) <= 1000
        errors = []
        for item in Delete["Objects"]:
            if item["Key"] in self.refuse:
                errors.append({"Key": item["Key"], "Code": "AccessDenied"})
            else:
                self.objects.discard((item["Key"], item.get("VersionId")))
        return {"Errors": errors} if errors else {}

    def keys(self) -> set[str]:
        return {key for key, _ in self.objects}


@pytest.fixture
def purge(monkeypatch):
    """Run both activities the way the workflow does; return (deleted, counts)."""

    async def run(
        s3, workspace_id: str = "ws_1", *, backend: str = "s3", elsewhere: int = 0
    ) -> tuple[int, UploadedFilesCheck]:
        db = MagicMock(count_uploads_outside_bucket=AsyncMock(return_value=elsewhere))
        storage = MagicMock()
        storage.get_backend.return_value = SimpleNamespace(client=s3)
        monkeypatch.setattr(shared_services, "get_db_service", lambda: db)
        monkeypatch.setattr(shared_services, "get_storage_service", lambda: storage)
        monkeypatch.setattr(
            "src.config.settings.get_settings",
            lambda: SimpleNamespace(storage_backend=backend, storage_bucket="uploads"),
        )
        input = PurgeWorkspaceInput(workspace_id, "op@example.com")
        env = ActivityEnvironment()
        deleted = await env.run(purge_uploaded_files, input)
        return deleted, await env.run(count_uploaded_files, input)

    return run


async def test_deletes_every_page_of_this_workspace_only(purge):
    theirs = [_upload("ws_10"), _upload("ws_2"), _upload("ws_"), "ws_1", _upload("x/ws_1")]
    s3 = _FakeS3(*(_upload("ws_1") for _ in range(2500)), *theirs)

    assert await purge(s3) == (2500, UploadedFilesCheck("uploads", 0))
    assert s3.keys() == set(theirs)
    assert s3.buckets == {"uploads"}


@pytest.mark.parametrize("status", ["Enabled", "Suspended"])
async def test_deletes_old_versions_and_delete_markers(purge, status):
    s3 = _FakeS3(versioning=status)
    mine, theirs = _upload("ws_1"), _upload("ws_10")
    s3.objects = {(mine, "v1"), (mine, "v2"), (mine, "marker1"), (theirs, "v1")}

    assert await purge(s3) == (3, UploadedFilesCheck("uploads", 0))
    assert s3.objects == {(theirs, "v1")}


async def test_a_refused_key_fails_the_purge(purge):
    """S3 answers 200 for the request and names the refused keys inside."""
    kept = _upload("ws_1")
    s3 = _FakeS3(kept, _upload("ws_1"))
    s3.refuse = {kept}

    with pytest.raises(RuntimeError, match="did not delete 1 uploaded files: AccessDenied"):
        await purge(s3)


async def test_files_the_engine_did_not_write_stay_and_are_counted(purge):
    """`ws_1/2/...` could belong to a workspace called `ws_1/2`."""
    foreign = ["ws_1/report.pdf", _upload("ws_1/2"), f"ws_1/{uuid.uuid4()}/a/b.txt"]
    s3 = _FakeS3(_upload("ws_1"), *foreign)

    assert await purge(s3) == (1, UploadedFilesCheck("uploads", 3))
    assert s3.keys() == set(foreign)


async def test_keys_outside_the_prefix_are_never_deleted(purge):
    """A server that ignores the prefix must not empty the bucket."""
    s3 = _FakeS3(_upload("ws_1"), _upload("ws_2"))
    list_all = s3.get_paginator
    s3.get_paginator = lambda operation: SimpleNamespace(
        paginate=lambda Bucket, Prefix: list_all(operation).paginate(Bucket, "")
    )

    with pytest.raises(RuntimeError, match="outside the requested prefix"):
        await purge(s3)
    assert len(s3.objects) == 2


async def test_uploads_in_another_bucket_fail_the_purge_before_any_delete(purge):
    s3 = _FakeS3(_upload("ws_1"))

    with pytest.raises(RuntimeError, match="STORAGE_BUCKET"):
        await purge(s3, elsewhere=2)
    assert len(s3.objects) == 1


async def test_other_backends_are_not_reported_as_checked(purge):
    s3 = _FakeS3(_upload("ws_1"))

    assert await purge(s3, backend="local") == (0, UploadedFilesCheck())
    assert len(s3.objects) == 1


@pytest.mark.parametrize("code", ["AccessDenied", "NoSuchBucket"])
async def test_missing_permission_or_bucket_is_an_error(purge, code):
    s3 = _FakeS3()
    s3.get_bucket_versioning = MagicMock(
        side_effect=ClientError({"Error": {"Code": code}}, "GetBucketVersioning")
    )

    with pytest.raises(ClientError, match=code):
        await purge(s3)


async def test_server_without_versioning_support_is_purged(purge):
    s3 = _FakeS3(_upload("ws_1"))
    s3.get_bucket_versioning = MagicMock(
        side_effect=ClientError({"Error": {"Code": "NotImplemented"}}, "GetBucketVersioning")
    )

    assert await purge(s3) == (1, UploadedFilesCheck("uploads", 0))


@pytest.mark.parametrize(
    "workspace_id", ["", " ", "/", ".", "..", "a/b", "ws_1/", "../ws_2", "a..b", " ws_1", "ws_1\n"]
)
async def test_unsafe_workspace_id_is_refused(purge, workspace_id):
    s3 = _FakeS3(_upload("ws_1"))

    with pytest.raises(ApplicationError) as refused:
        await purge(s3, workspace_id)
    assert refused.value.non_retryable
    assert len(s3.objects) == 1


def test_workspace_id_is_not_read_as_a_pattern():
    s3 = _FakeS3()
    files = UploadedFiles(s3, "uploads", "a.b")

    assert upload_prefix("a.b") == "a.b/"
    assert files.delete([{"Key": _upload("axb")}]) == 0


def _load_vectors():
    path = Path(__file__).resolve().parents[3] / "tests" / "upload_key_vectors.py"
    spec = importlib.util.spec_from_file_location("upload_key_vectors", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_only_keys_that_public_api_writes_are_deleted(purge):
    """public-api checks the same table in its test_storage_service.py."""
    vectors = _load_vectors()
    foreign = {f"ws_1/{rest}" for rest in vectors.FOREIGN_KEYS}
    ours = {f"ws_1/{vectors.UUID}/{name}" for _, name in vectors.FILE_NAMES}
    s3 = _FakeS3(*ours, *foreign)

    assert await purge(s3) == (len(ours), UploadedFilesCheck("uploads", len(foreign)))
    assert s3.keys() == foreign


async def test_workspace_called_workspaces_cannot_be_purged(purge):
    """The ingestion API accepts this key as a file of the workspace `other`."""
    other = str(uuid.uuid4())
    key = f"workspaces/{other}/report.pdf"
    assert require_storage_path_workspace_prefix(key, other) == other
    s3 = _FakeS3(key)

    with pytest.raises(ApplicationError, match="not safe"):
        await purge(s3, "workspaces")
    assert s3.keys() == {key}
