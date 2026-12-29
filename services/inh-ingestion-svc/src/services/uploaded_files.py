"""The original files of one workspace in object storage, for the purge (#464).

public-api stores every upload as ``<workspace_id>/<uuid>/<file name>``
(``StorageService.generate_key``) in the bucket both services are configured
with. Deleting them cannot be undone, so this module only ever touches that
bucket, and deletes only keys that public-api could have written. A key alone
cannot prove who wrote it: another system's file with such a key is deleted too.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import structlog
from botocore.exceptions import ClientError
from temporalio.exceptions import ApplicationError

logger = structlog.get_logger(__name__)

_UUID = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# What follows `<workspace_id>/`. The name is what public-api's
# `_sanitize_filename` leaves; tests/upload_key_vectors.py pins both sides.
# Also valid as a PostgreSQL regular expression.
UPLOAD_KEY_REST = rf"{_UUID}/[a-zA-Z0-9._-]{{1,255}}"

# Most keys that one DeleteObjects request accepts.
_DELETE_LIMIT = 1000


def upload_prefix(workspace_id: str) -> str:
    """The key prefix of this workspace's uploads, or an error for an unsafe id.

    public-api puts the id into the key as it is. An id that could make the
    prefix cover anything but one top-level folder is refused. So is
    `workspaces`: `workspaces/<id>/...` holds files of the workspace <id>
    (`require_storage_path_workspace_prefix`).
    """
    if (
        not workspace_id
        or workspace_id != workspace_id.strip()
        or "/" in workspace_id
        or ".." in workspace_id
        or workspace_id in (".", "workspaces")
        or not workspace_id.isprintable()
    ):
        raise ApplicationError(
            f"Workspace id {workspace_id!r} is not safe to use as a storage prefix",
            type="UnsafeWorkspaceId",
            non_retryable=True,
        )
    return f"{workspace_id}/"


class UploadedFiles:
    """Lists and deletes one workspace's uploads. Every storage error is raised."""

    def __init__(self, client: Any, bucket: str, workspace_id: str) -> None:
        if not bucket:
            raise RuntimeError("No storage bucket is configured")
        self._client = client
        self.bucket = bucket
        self._prefix = upload_prefix(workspace_id)
        self._upload_key = re.compile(re.escape(self._prefix) + UPLOAD_KEY_REST)

    def pages(self) -> Iterator[list[dict[str, str]]]:
        """Everything under the prefix, as `Key` and, if versioned, `VersionId`.

        In a versioned bucket that includes old versions and delete markers.
        """
        kinds: tuple[str, ...]
        if self._has_versions():
            operation, kinds = "list_object_versions", ("Versions", "DeleteMarkers")
        else:
            # Not list_objects_v2: s3rver, the local default, fails on its second page.
            operation, kinds = "list_objects", ("Contents",)
        paginator = self._client.get_paginator(operation)
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self._prefix):
            objects = [
                {name: item[name] for name in ("Key", "VersionId") if name in item}
                for kind in kinds
                for item in page.get(kind, [])
            ]
            if any(not o["Key"].startswith(self._prefix) for o in objects):
                raise RuntimeError("Storage listed keys outside the requested prefix")
            yield objects

    def delete(self, objects: list[dict[str, str]]) -> int:
        """Delete the uploads among these objects; return how many.

        Other keys under the prefix were not written by public-api, so they
        stay. The count after the purge includes them.
        """
        uploads = [o for o in objects if self._upload_key.fullmatch(o["Key"])]
        for start in range(0, len(uploads), _DELETE_LIMIT):
            response = self._client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": uploads[start : start + _DELETE_LIMIT], "Quiet": True},
            )
            # The request succeeds even when some or all of its keys fail.
            if errors := response.get("Errors"):
                raise RuntimeError(
                    f"Storage did not delete {len(errors)} uploaded files: {errors[0].get('Code')}"
                )
        if len(uploads) < len(objects):
            logger.warning(
                "Files under the workspace's prefix are not uploads of the engine; not deleted",
                prefix=self._prefix,
                count=len(objects) - len(uploads),
            )
        return len(uploads)

    def _has_versions(self) -> bool:
        try:
            versioning = self._client.get_bucket_versioning(Bucket=self.bucket)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NotImplemented":
                return False
            raise
        # "Suspended" keeps the versions written before.
        return bool(versioning.get("Status"))
