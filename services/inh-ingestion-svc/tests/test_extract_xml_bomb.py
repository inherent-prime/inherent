"""Entity-bomb / malformed XML in uploaded archives is rejected cleanly (#247)."""

import io
import zipfile

import pytest
from temporalio.exceptions import ApplicationError

from src.temporal.activities import extract

BOMB = (
    b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
    b"<l>&b;</l>"
)


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


def test_defused_parser_rejects_entity_bomb():
    from defusedxml.common import DefusedXmlException

    with pytest.raises(DefusedXmlException):
        extract.defusedxml.ElementTree.fromstring(BOMB)


def test_epub_with_entity_bomb_container_is_non_retryable_failure():
    data = _zip({"mimetype": b"application/epub+zip", "META-INF/container.xml": BOMB})
    with pytest.raises(ApplicationError) as ei:
        extract._extract_epub_text(data, "b.epub")
    assert ei.value.non_retryable
