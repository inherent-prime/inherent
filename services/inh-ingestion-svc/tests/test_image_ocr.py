"""Tests for image OCR extraction with graceful fallback (#61, #120).

Covers the Temporal activity helper (``_extract_image_text`` in
``extract.py``) -- the live ingestion path's OCR extraction. This file used
to also cover the equivalent method on the legacy ``DocumentProcessor``
(``processor.py``); that class was removed (#185) once its OCR behaviour was
confirmed fully duplicated here. OCR is mocked so these run WITHOUT the real
tesseract system binary installed:

- OCR available  -> ``pytesseract.image_to_string`` returns text, which is
  returned verbatim (single-frame) or joined with ``## Page N`` markers
  (multi-frame TIFF).
- OCR not installed -> ImportError of the OCR libs or a missing tesseract
  binary (``TesseractNotFoundError``) fall back to a placeholder string.
  Empty OCR output (an image with no text) also returns the placeholder.
- OCR installed but failing (#428) -> a decode or tesseract error raises a
  non-retryable ``ApplicationError`` so the document is marked ``failed``
  instead of being indexed as ``processed`` with only the placeholder.
"""

from __future__ import annotations

import io
import sys
import types

import pytest
from temporalio.exceptions import ApplicationError

from src.temporal.activities.extract import _MAX_IMAGE_OCR_PAGES, _extract_image_text

PNG_BYTES = b"\x89PNG\r\n\x1a\n fake png bytes"
JPEG_BYTES = b"\xff\xd8\xff fake jpeg bytes"
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP fake webp bytes"
TIFF_LE_BYTES = b"II*\x00 fake tiff bytes"
BMP_BYTES = b"BM fake bmp bytes"
FILENAME = "scan.png"
PLACEHOLDER = f"[image: {FILENAME}, no text extracted]"


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """Override the DB-backed root autouse fixture so these stay offline.

    These OCR tests need neither PostgreSQL nor any live service; shadowing
    the root ``cleanup_test_data`` (which skips when PostgreSQL is down) lets
    them run unconditionally, including in local dev without Docker.
    """
    yield


class TesseractNotFoundError(Exception):
    """Fake ``pytesseract.TesseractNotFoundError``.

    Module-level so every ``_install_fake_ocr`` call exposes the SAME class:
    a test that raises it must hit extract.py's dedicated except clause, not
    the generic one (which fails the document since #428).
    """


def _install_fake_ocr(
    monkeypatch: pytest.MonkeyPatch,
    *,
    return_text: str = "",
    image_to_string_exc: type[BaseException] | None = None,
    n_frames: int = 1,
    page_texts: list[str] | None = None,
    image_format: str | None = None,
) -> None:
    """Install fake ``pytesseract`` and ``PIL`` modules into sys.modules.

    Args:
        return_text: Text the fake ``image_to_string`` returns for single-frame.
        image_to_string_exc: If set, ``image_to_string`` raises this instead.
        n_frames: Simulated ``Image.n_frames`` (``>1`` exercises multi-page TIFF).
        page_texts: Per-page OCR strings when ``n_frames > 1``. Defaults to
            repeating ``return_text`` for each frame.
        image_format: Simulated ``Image.format``. Defaults to ``"TIFF"`` when
            ``n_frames > 1`` (so the multipage TIFF gate in extract.py opens),
            otherwise ``"PNG"``.
    """

    fake_pytesseract = types.ModuleType("pytesseract")
    fake_pytesseract.TesseractNotFoundError = TesseractNotFoundError

    texts = page_texts if page_texts is not None else [return_text] * max(n_frames, 1)
    call_count = {"n": 0}

    def _image_to_string(_image):
        if image_to_string_exc is not None:
            raise image_to_string_exc("simulated tesseract failure")
        idx = min(call_count["n"], len(texts) - 1)
        call_count["n"] += 1
        return texts[idx]

    fake_pytesseract.image_to_string = _image_to_string

    resolved_format = (
        image_format if image_format is not None else ("TIFF" if n_frames > 1 else "PNG")
    )

    class _FakeImage:
        def __init__(self):
            self.n_frames = n_frames
            self.format = resolved_format

    fake_pil = types.ModuleType("PIL")
    fake_pil_image = types.ModuleType("PIL.Image")
    fake_pil_sequence = types.ModuleType("PIL.ImageSequence")

    def _open(_fp):
        return _FakeImage()

    def _iterator(image):
        for _ in range(getattr(image, "n_frames", 1)):
            yield object()

    fake_pil_image.open = _open
    fake_pil_sequence.Iterator = _iterator
    fake_pil_ops = types.ModuleType("PIL.ImageOps")
    fake_pil_ops.exif_transpose = lambda image: image
    fake_pil.ImageOps = fake_pil_ops
    fake_pil.Image = fake_pil_image
    fake_pil.ImageSequence = fake_pil_sequence

    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_pil_image)
    monkeypatch.setitem(sys.modules, "PIL.ImageSequence", fake_pil_sequence)
    monkeypatch.setitem(sys.modules, "PIL.ImageOps", fake_pil_ops)


def _block_ocr_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force ImportError for the OCR libraries to simulate them not installed."""
    import builtins

    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name in ("pytesseract", "PIL") or name.startswith("PIL."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)


def _render_text_fixture_bytes(image_format: str, text: str = "INHERENT OCR") -> bytes:
    """Render real image bytes in the requested format for decode/OCR tests."""
    image_module = pytest.importorskip("PIL.Image")
    image_draw = pytest.importorskip("PIL.ImageDraw")
    image_font = pytest.importorskip("PIL.ImageFont")

    image = image_module.new("RGB", (600, 200), "white")
    draw = image_draw.Draw(image)
    draw.text((40, 80), text, fill="black", font=image_font.load_default())

    buffer = io.BytesIO()
    image.save(buffer, format=image_format)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Activity helper: extract.py::_extract_image_text
# ---------------------------------------------------------------------------


class TestActivityImageOCR:
    def test_ocr_available_returns_text(self, monkeypatch):
        _install_fake_ocr(monkeypatch, return_text="Inherent OCR sample")
        text = _extract_image_text(PNG_BYTES, FILENAME)
        assert text == "Inherent OCR sample"

    def test_ocr_libs_missing_returns_placeholder(self, monkeypatch):
        _block_ocr_imports(monkeypatch)
        text = _extract_image_text(PNG_BYTES, FILENAME)
        assert text == PLACEHOLDER

    def test_tesseract_binary_missing_returns_placeholder(self, monkeypatch):
        _install_fake_ocr(monkeypatch, image_to_string_exc=TesseractNotFoundError)
        text = _extract_image_text(PNG_BYTES, FILENAME)
        assert text == PLACEHOLDER

    def test_empty_ocr_output_returns_placeholder(self, monkeypatch):
        _install_fake_ocr(monkeypatch, return_text="   \n  ")
        text = _extract_image_text(PNG_BYTES, FILENAME)
        assert text == PLACEHOLDER

    def test_unexpected_ocr_error_fails_document(self, monkeypatch):
        """#428: with OCR installed, a failure must fail the document, not
        index the placeholder as if extraction succeeded."""
        _install_fake_ocr(monkeypatch, image_to_string_exc=ValueError)
        with pytest.raises(ApplicationError, match="extraction failed") as exc_info:
            _extract_image_text(PNG_BYTES, FILENAME)
        assert exc_info.value.type == "ImageOcrFailed"
        assert exc_info.value.non_retryable is True
        assert FILENAME in str(exc_info.value)

    def test_corrupt_image_fails_document(self, monkeypatch):
        """#428: an undecodable image (Pillow raises on open) fails the document."""
        _install_fake_ocr(monkeypatch)
        import PIL.Image  # the fake one

        def _raise(_fp):
            raise OSError("cannot identify image file")

        monkeypatch.setattr(PIL.Image, "open", _raise)
        with pytest.raises(ApplicationError) as exc_info:
            _extract_image_text(PNG_BYTES, FILENAME)
        assert exc_info.value.type == "ImageOcrFailed"
        assert "cannot identify image file" in str(exc_info.value)

    def test_ocr_memory_error_propagates(self, monkeypatch):
        """OOM stays a retryable, visible MemoryError (#206), not ImageOcrFailed."""
        _install_fake_ocr(monkeypatch, image_to_string_exc=MemoryError)
        with pytest.raises(MemoryError):
            _extract_image_text(PNG_BYTES, FILENAME)

    @pytest.mark.parametrize(
        ("content", "filename"),
        [
            (JPEG_BYTES, "scan.jpg"),
            (WEBP_BYTES, "scan.webp"),
            (TIFF_LE_BYTES, "scan.tiff"),
            (BMP_BYTES, "scan.bmp"),
        ],
        ids=["jpeg", "webp", "tiff", "bmp"],
    )
    def test_sibling_formats_ocr_and_placeholder(self, monkeypatch, content, filename):
        """#120: JPEG/WebP/TIFF/BMP share PNG's OCR success + placeholder paths."""
        _install_fake_ocr(monkeypatch, return_text="Sibling OCR text")
        assert _extract_image_text(content, filename) == "Sibling OCR text"

        _block_ocr_imports(monkeypatch)
        assert _extract_image_text(content, filename) == (f"[image: {filename}, no text extracted]")

    @pytest.mark.parametrize(
        ("image_format", "filename"),
        [
            ("JPEG", "scan.jpg"),
            ("WEBP", "scan.webp"),
            ("TIFF", "scan.tiff"),
            ("BMP", "scan.bmp"),
        ],
        ids=["jpeg", "webp", "tiff", "bmp"],
    )
    def test_sibling_formats_decode_real_fixtures(self, monkeypatch, image_format, filename):
        """#120: real format bytes must decode through Pillow before OCR runs."""
        pytesseract = pytest.importorskip("pytesseract")
        monkeypatch.setattr(pytesseract, "image_to_string", lambda _image: "Decoded fixture text")

        content = _render_text_fixture_bytes(image_format)
        assert _extract_image_text(content, filename) == "Decoded fixture text"

    @pytest.mark.parametrize(
        ("image_format", "filename"),
        [
            ("JPEG", "scan.jpg"),
            ("WEBP", "scan.webp"),
            ("TIFF", "scan.tiff"),
            ("BMP", "scan.bmp"),
        ],
        ids=["jpeg", "webp", "tiff", "bmp"],
    )
    def test_sibling_formats_optional_integration_ocr(self, image_format, filename):
        """#120: optional integration check with rendered text fixtures."""
        pytesseract = pytest.importorskip("pytesseract")
        try:
            pytesseract.get_tesseract_version()
        except pytesseract.TesseractNotFoundError:
            pytest.skip("tesseract binary not available")

        content = _render_text_fixture_bytes(image_format)
        text = _extract_image_text(content, filename)
        assert "inherent" in text.lower()

    def test_multipage_tiff_joins_pages_with_markers(self, monkeypatch):
        """#120: multi-frame TIFF yields per-page text with ``## Page N`` markers."""
        _install_fake_ocr(
            monkeypatch,
            n_frames=3,
            page_texts=["Page one text", "Page two text", "Page three text"],
        )
        text = _extract_image_text(TIFF_LE_BYTES, "multi.tiff")
        assert "## Page 1\nPage one text" in text
        assert "## Page 2\nPage two text" in text
        assert "## Page 3\nPage three text" in text

    def test_multipage_tiff_all_empty_returns_placeholder(self, monkeypatch):
        _install_fake_ocr(monkeypatch, n_frames=2, page_texts=["", "  "])
        text = _extract_image_text(TIFF_LE_BYTES, "empty.tiff")
        assert text == "[image: empty.tiff, no text extracted]"

    def test_multipage_tiff_respects_page_cap(self, monkeypatch):
        """#120: OCR stops after ``_MAX_IMAGE_OCR_PAGES`` frames."""
        n_frames = _MAX_IMAGE_OCR_PAGES + 5
        page_texts = [f"text-{i}" for i in range(1, n_frames + 1)]
        _install_fake_ocr(monkeypatch, n_frames=n_frames, page_texts=page_texts)
        text = _extract_image_text(TIFF_LE_BYTES, "huge.tiff")
        assert f"## Page {_MAX_IMAGE_OCR_PAGES}\ntext-{_MAX_IMAGE_OCR_PAGES}" in text
        assert f"## Page {_MAX_IMAGE_OCR_PAGES + 1}" not in text
        assert text.endswith(
            f"[truncated: only the first {_MAX_IMAGE_OCR_PAGES} of {n_frames} pages were OCR'd]"
        )

    @pytest.mark.parametrize("variant", ["rotated-jpeg", "rotated-tiff", "mpo", "multipage-tiff"])
    def test_real_ocr_camera_and_scanner_variants(self, variant):
        """#120: EXIF-rotated, MPO and multi-page inputs OCR through real tesseract."""
        pytesseract = pytest.importorskip("pytesseract")
        try:
            pytesseract.get_tesseract_version()
        except pytesseract.TesseractNotFoundError:
            pytest.skip("tesseract binary not available")
        from PIL import Image, ImageDraw, ImageFont

        image = Image.new("RGB", (600, 200), "white")
        # `size=` needs Pillow >= 10.1; the `ocr` extra allows 10.0. The
        # default bitmap font is too small to OCR reliably, so skip there.
        try:
            font = ImageFont.load_default(size=48)
        except TypeError:
            pytest.skip("Pillow < 10.1: load_default(size=) unavailable")
        ImageDraw.Draw(image).text((40, 70), "INHERENT OCR", fill="black", font=font)

        buffer = io.BytesIO()
        if variant.startswith("rotated"):
            exif = Image.Exif()
            exif[0x0112] = 6  # Orientation: viewer must rotate 90 degrees clockwise
            image.transpose(Image.Transpose.ROTATE_90).save(
                buffer, format=variant.split("-")[1].upper(), exif=exif
            )
        else:
            image_format = "MPO" if variant == "mpo" else "TIFF"
            image.save(buffer, format=image_format, save_all=True, append_images=[image])

        text = _extract_image_text(buffer.getvalue(), "scan")
        assert "inherent" in text.lower()
        if variant == "multipage-tiff":
            assert "## Page 2" in text

    def test_animated_webp_stays_on_single_frame_path(self, monkeypatch):
        """#120: n_frames > 1 on non-TIFF must not emit ``## Page N`` markers."""
        _install_fake_ocr(
            monkeypatch,
            return_text="First frame only",
            n_frames=3,
            image_format="WEBP",
        )
        text = _extract_image_text(WEBP_BYTES, "anim.webp")
        assert text == "First frame only"
        assert "## Page" not in text
