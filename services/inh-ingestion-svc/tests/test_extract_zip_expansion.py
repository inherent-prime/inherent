"""A small ZIP-container upload cannot expand without a limit."""

import io
import zipfile

import pytest
from temporalio.exceptions import ApplicationError

from src.temporal.activities import extract

ODT_HEAD = (
    b'<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
    b' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
    b"<office:body><office:text><text:p>"
)
ODT_TAIL = b"</text:p></office:text></office:body></office:document-content>"
CONTAINER = (
    b'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    b'<rootfile full-path="c.opf"/></rootfiles></container>'
)


def _zip(files: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _odt(body: bytes, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    return _zip({"content.xml": ODT_HEAD + body + ODT_TAIL}, compression)


def _epub(chapter: bytes, spine_count: int = 1) -> bytes:
    opf = (
        b'<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
        b'<item id="a" href="a.xhtml" media-type="application/xhtml+xml"/></manifest><spine>'
        + b'<itemref idref="a"/>' * spine_count
        + b"</spine></package>"
    )
    html = b"<html><body><p>" + chapter + b"</p></body></html>"
    return _zip({"META-INF/container.xml": CONTAINER, "c.opf": opf, "a.xhtml": html})


def _assert_refused(call, error_type: str) -> None:
    with pytest.raises(ApplicationError) as ei:
        call()
    assert ei.value.type == error_type
    assert ei.value.non_retryable


OVER_BYTES = b"a" * (extract._MAX_ZIP_MARKUP_BYTES + 1)
OVER_TAGS = b"<b/>" * (extract._MAX_ZIP_MARKUP_TAGS + 1)


@pytest.mark.parametrize("body", [OVER_BYTES, OVER_TAGS], ids=["bytes", "tags"])
def test_odt_over_budget_is_refused(body: bytes) -> None:
    data = _odt(body)
    assert len(data) < 100_000  # the upload itself is tiny
    _assert_refused(lambda: extract._extract_odt_text(data, "b.odt"), "OdtExpandedTooLarge")


@pytest.mark.parametrize("body", [OVER_BYTES, OVER_TAGS], ids=["bytes", "tags"])
def test_epub_over_budget_is_refused(body: bytes) -> None:
    data = _epub(body)
    assert len(data) < 100_000
    _assert_refused(lambda: extract._extract_epub_text(data, "b.epub"), "EpubExpandedTooLarge")


def test_epub_budget_covers_a_chapter_listed_many_times(monkeypatch) -> None:
    monkeypatch.setattr(extract, "_MAX_ZIP_MARKUP_BYTES", 10_000)
    chapter = b"a" * 1_000

    assert extract._extract_epub_text(_epub(chapter, spine_count=3), "ok.epub")
    _assert_refused(
        lambda: extract._extract_epub_text(_epub(chapter, spine_count=20), "b.epub"),
        "EpubExpandedTooLarge",
    )


def test_compression_the_budget_cannot_bound_is_refused() -> None:
    data = _odt(b"hello", zipfile.ZIP_BZIP2)
    _assert_refused(lambda: extract._extract_odt_text(data, "b.odt"), "OdtUnsupportedCompression")


def test_odt_space_count_is_capped() -> None:
    data = _odt(b'one<text:s text:c="300000000"/>two <text:s text:c="3"/>three')
    text = extract._extract_odt_text(data, "s.odt")

    assert len(text) < 200
    assert text.startswith("one ")
    assert text.endswith("two    three")
