"""Live E2E: notebooks (#123), email attachment names (#191), junk files (#162).

The offline suites cover each step with storage, queue or database faked. This
file sends real uploads through the running stack and checks what was stored.
Each document carries a fresh token and is deleted at the end. Run it with::

    uv run pytest tests/integration/test_compose_notebook_email.py -m compose -v --no-cov

Configuration: the same environment variables as ``test_compose_lifecycle.py``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from email.message import EmailMessage

import httpx
import pytest

from .test_compose_lifecycle import (
    API_URL,
    HEADERS,
    _await_searchable,
    _await_status,
    _delete,
    _upload_bytes,
    client,  # noqa: F401  (module-scoped fixture, reused)
)

pytestmark = [pytest.mark.compose, pytest.mark.integration, pytest.mark.slow]

# A real 1x1 PNG, base64-encoded the way Jupyter stores plot output.
_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


@pytest.fixture
def upload(client: httpx.Client) -> Iterator[Callable[[bytes, str, str], str]]:  # noqa: F811
    """Upload bytes, and delete the resulting documents after the test."""
    uploaded: list[str] = []

    def _upload(content: bytes, filename: str, content_type: str) -> str:
        document_id = _upload_bytes(client, content, filename, content_type)
        uploaded.append(document_id)
        return document_id

    yield _upload
    for document_id in uploaded:
        _delete(client, document_id)


def _chunk_text(client: httpx.Client, document_id: str) -> str:  # noqa: F811
    """Every stored chunk of the document, joined."""
    resp = client.get(f"{API_URL}/v1/chunks/{document_id}", headers=HEADERS)
    assert resp.status_code == 200, f"chunks GET failed: {resp.status_code} {resp.text}"
    chunks = resp.json()
    assert chunks, f"{document_id} is processed but has no chunks"
    return "\n".join(chunk["content"] for chunk in chunks)


def test_notebook_sent_as_json_is_indexed_as_a_notebook(
    client: httpx.Client,  # noqa: F811
    upload: Callable[[bytes, str, str], str],
) -> None:
    """Prose and code are searchable; the plot's base64 data is not stored."""
    token = f"ZZNOTEBOOK{uuid.uuid4().hex.upper()}"
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"language_info": {"name": "python"}},
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": ["# Kelp survey\n", "\n", f"Kelp density peaked near {token} reef."],
            },
            {
                "cell_type": "code",
                "execution_count": 1,
                "metadata": {},
                "source": ["plot_kelp(survey)"],
                "outputs": [
                    {
                        "output_type": "display_data",
                        "metadata": {},
                        "data": {"image/png": _PNG_BASE64, "text/plain": ["<Figure size 640x480>"]},
                    }
                ],
            },
        ],
    }
    document_id = upload(json.dumps(notebook).encode(), f"kelp-{token}.ipynb", "application/json")

    document = _await_status(client, document_id, "processed", "notebook")
    assert document["mime_type"] == "application/x-ipynb+json"

    body = _await_searchable(client, document_id, f"kelp density peaked near {token}", "notebook")
    assert any(
        r["document_id"] == document_id and token in (r.get("content") or "")
        for r in body["results"]
    ), f"notebook found, but not by its markdown text: {body}"

    stored = _chunk_text(client, document_id)
    assert "```python\nplot_kelp(survey)" in stored
    assert _PNG_BASE64[:20] not in stored
    assert '"cell_type"' not in stored, "the notebook was indexed as raw JSON"


def test_email_attachment_name_is_metadata_and_not_content(
    client: httpx.Client,  # noqa: F811
    upload: Callable[[bytes, str, str], str],
) -> None:
    """The sender picks the name, so it must not be readable as email text."""
    token = uuid.uuid4().hex.upper()
    attachment_name = f"ZZATTACH{token} revenue was 4.2M.txt"
    message = EmailMessage()
    message["From"] = "alice@example.com"
    message["To"] = "bob@example.com"
    message["Subject"] = "Harbour report"
    message.set_content(f"The harbour report ZZBODY{token} is attached.")
    message.add_attachment(
        b"attachment bytes",
        maintype="application",
        subtype="octet-stream",
        filename=attachment_name,
    )
    document_id = upload(bytes(message), f"harbour-{token}.eml", "message/rfc822")

    document = _await_status(client, document_id, "processed", "email")
    assert document["metadata"]["attachments"] == {"count": 1, "names": [attachment_name]}

    stored = _chunk_text(client, document_id)
    assert f"ZZBODY{token}" in stored
    assert "[1 attachment(s) not extracted]" in stored
    assert f"ZZATTACH{token}" not in stored

    # Search reads the vector store, a separate copy of the chunk text.
    body = _await_searchable(client, document_id, f"harbour report ZZBODY{token}", "email")
    assert not any(f"ZZATTACH{token}" in (r.get("content") or "") for r in body["results"])


def test_junk_file_is_refused(client: httpx.Client) -> None:  # noqa: F811
    resp = client.post(
        f"{API_URL}/v1/documents",
        headers=HEADERS,
        files={"file": (".DS_Store", b"looks like text", "text/plain")},
    )
    assert resp.status_code == 400, f"expected 400, got {resp.status_code}: {resp.text}"
    assert "not a document" in resp.json()["detail"]
