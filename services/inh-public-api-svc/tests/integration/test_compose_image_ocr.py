"""Live OCR E2E for the image formats added in #120 (JPEG, WebP, TIFF, BMP).

Upload a real image carrying known text, wait for ingestion, and search for the
text: this proves the Compose ingestion image's Tesseract + Pillow stack decodes
each format, not just that intake accepts the signature (that is
``test_image_formats_accepted_at_intake`` in ``test_compose_lifecycle.py``, which
also covers both BigTIFF byte orders; Pillow cannot write BigTIFF, so BigTIFF has
no decodable fixture and is intake-only).

Fixtures are the ``e2e-ocr*`` files in ``docs/examples/sample-documents/``,
rendered with Pillow (grayscale, 72px text) and committed as bytes because the
public-api test env does not install Pillow. Run against a live stack::

    uv run pytest tests/integration/test_compose_image_ocr.py -v --no-cov
"""

from __future__ import annotations

import httpx
import pytest

from .test_compose_lifecycle import (
    API_URL,
    HEADERS,
    _await_searchable,
    _upload_file,
    client,  # noqa: F401  (module-scoped fixture, reused)
)

pytestmark = [pytest.mark.compose, pytest.mark.integration, pytest.mark.slow]


@pytest.mark.parametrize(
    ("filename", "content_type", "sentinel", "query"),
    [
        pytest.param(
            "e2e-ocr.jpg",
            "image/jpeg",
            "ZZIMGJPEG",
            "ZZIMGJPEG QUOKKA HARBOUR",
            marks=pytest.mark.smoke,
        ),
        pytest.param("e2e-ocr.webp", "image/webp", "ZZIMGWEBP", "ZZIMGWEBP NARWHAL HYDROPHONE"),
        pytest.param("e2e-ocr.tiff", "image/tiff", "ZZIMGTIFF", "ZZIMGTIFF PANGOLIN LEDGER"),
        pytest.param("e2e-ocr.bmp", "image/bmp", "ZZIMGBMP", "ZZIMGBMP WOMBAT TELEMETRY"),
    ],
    ids=["jpeg", "webp", "tiff", "bmp"],
)
def test_image_text_becomes_searchable(
    client: httpx.Client,  # noqa: F811
    filename: str,
    content_type: str,
    sentinel: str,
    query: str,
) -> None:
    """OCR'd text from each image format is retrievable in the chunk CONTENT."""
    document_id = _upload_file(client, filename, content_type)
    body = _await_searchable(client, document_id, query, filename)
    contents = " ".join(r.get("content") or "" for r in body["results"])
    assert sentinel in contents, (
        f"{filename} {document_id} is retrievable but its OCR text is not -- "
        f"{sentinel} is absent from every returned chunk: {body}"
    )


def test_multipage_tiff_page_two_searchable(client: httpx.Client) -> None:  # noqa: F811
    """Page 2 of a multi-page TIFF is OCR'd, not just the first frame."""
    document_id = _upload_file(client, "e2e-ocr-multipage.tiff", "image/tiff")
    body = _await_searchable(client, document_id, "ZZIMGPAGETWO MARMOT SEXTANT", "multi-page TIFF")
    contents = " ".join(r.get("content") or "" for r in body["results"])
    assert "ZZIMGPAGETWO" in contents, f"page-2 text missing from chunks: {body}"


def test_riff_wav_declared_as_webp_rejected(client: httpx.Client) -> None:  # noqa: F811
    """RIFF is shared by WebP and WAV; the sniff must check the WEBP tag."""
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
    resp = client.post(
        f"{API_URL}/v1/documents",
        headers=HEADERS,
        files={"file": ("e2e-not-webp.webp", wav, "image/webp")},
    )
    assert resp.status_code == 400, f"expected 400, got {resp.status_code}: {resp.text}"
