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
- Bounded OCR (#432) -> a per-page tesseract timeout (a multi-page TIFF keeps
  the other pages and marks the skipped one), a per-document OCR time budget,
  a pixel cap checked before decoding, and a process-wide concurrency limit.
"""

from __future__ import annotations

import io
import sys
import threading
import time
import types

import pytest
from temporalio.exceptions import ApplicationError

from src.temporal.activities import extract as extract_module
from src.temporal.activities.extract import (
    _MAX_IMAGE_OCR_PAGES,
    _extract_image_text,
    _OcrLimits,
)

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


# Defaults mirror Settings (OCR_PAGE_TIMEOUT_SECONDS etc.); tests override.
DEFAULT_LIMITS = _OcrLimits(
    page_timeout_seconds=60,
    document_timeout_seconds=240,
    max_image_pixels=50_000_000,
    max_concurrency=2,
)


@pytest.fixture(autouse=True)
def ocr_limits(monkeypatch):
    """Pin OCR limits without building Settings (needs DATABASE_URL etc.).

    Tests that need other limits call ``_set_limits``.
    """
    monkeypatch.setattr(extract_module, "_ocr_limits", lambda: DEFAULT_LIMITS)
    yield


def _set_limits(monkeypatch: pytest.MonkeyPatch, **overrides) -> None:
    limits = DEFAULT_LIMITS._replace(**overrides)
    monkeypatch.setattr(extract_module, "_ocr_limits", lambda: limits)


# What pytesseract raises when its `timeout=` expires (pytesseract.timeout_manager).
TESSERACT_TIMEOUT = RuntimeError("Tesseract process timeout")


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
    page_excs: list[BaseException | None] | None = None,
    size: tuple[int, int] = (100, 100),
    page_sizes: list[tuple[int, int]] | None = None,
    calls: list[dict] | None = None,
    on_call=None,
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
        page_excs: Per-call exception (or None) raised by ``image_to_string``.
        size: Simulated ``Image.size`` (width, height) of the opened image.
        page_sizes: Per-frame sizes for multi-page TIFF (default: ``size``).
        calls: If given, each ``image_to_string`` call appends its kwargs.
        on_call: Optional callable run inside each ``image_to_string`` call.
    """

    fake_pytesseract = types.ModuleType("pytesseract")
    fake_pytesseract.TesseractNotFoundError = TesseractNotFoundError

    texts = page_texts if page_texts is not None else [return_text] * max(n_frames, 1)
    call_count = {"n": 0}

    def _image_to_string(_image, **kwargs):
        if calls is not None:
            calls.append(kwargs)
        if on_call is not None:
            on_call()
        if image_to_string_exc is not None:
            raise image_to_string_exc("simulated tesseract failure")
        idx = min(call_count["n"], len(texts) - 1)
        call_count["n"] += 1
        if page_excs is not None and page_excs[idx] is not None:
            raise page_excs[idx]
        return texts[idx]

    fake_pytesseract.image_to_string = _image_to_string

    resolved_format = (
        image_format if image_format is not None else ("TIFF" if n_frames > 1 else "PNG")
    )

    class _FakeImage:
        def __init__(self):
            self.n_frames = n_frames
            self.format = resolved_format
            self.size = size

    class _FakePage:
        def __init__(self, page_size):
            self.size = page_size

    fake_pil = types.ModuleType("PIL")
    fake_pil_image = types.ModuleType("PIL.Image")
    fake_pil_sequence = types.ModuleType("PIL.ImageSequence")

    def _open(_fp):
        return _FakeImage()

    def _iterator(image):
        for i in range(getattr(image, "n_frames", 1)):
            yield _FakePage(page_sizes[i] if page_sizes else size)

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
        monkeypatch.setattr(
            pytesseract, "image_to_string", lambda _image, **_kw: "Decoded fixture text"
        )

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

    @pytest.mark.parametrize(
        "variant",
        [
            "rotated-jpeg",
            "rotated-tiff",
            "mpo",
            "multipage-tiff",
            "32-bit-tiff",
            "multipage-32-bit-tiff",
        ],
    )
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
        elif variant.endswith("32-bit-tiff"):
            # Scientific scanners write these; Pillow loads them as mode "I".
            deep = image.convert("L").point(lambda value: value * 257, "I")
            first = image.convert("L") if variant.startswith("multipage") else deep
            pages = [deep] if variant.startswith("multipage") else []
            first.save(buffer, format="TIFF", save_all=True, append_images=pages)
        else:
            image_format = "MPO" if variant == "mpo" else "TIFF"
            image.save(buffer, format=image_format, save_all=True, append_images=[image])

        text = _extract_image_text(buffer.getvalue(), "scan")
        assert "inherent" in text.lower()
        if variant.startswith("multipage"):
            assert "inherent" in text.lower().split("## page 2")[1]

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


# ---------------------------------------------------------------------------
# #432: bounded OCR time, memory, and concurrency
# ---------------------------------------------------------------------------


class TestBoundedOCR:
    def test_page_timeout_is_passed_to_tesseract(self, monkeypatch):
        calls: list[dict] = []
        _install_fake_ocr(monkeypatch, return_text="text", calls=calls)
        _extract_image_text(PNG_BYTES, FILENAME)
        assert calls == [{"timeout": 60}]

    def test_multipage_timeout_keeps_other_pages_and_marks_skipped(self, monkeypatch):
        _install_fake_ocr(
            monkeypatch,
            n_frames=3,
            page_texts=["Page one text", "never returned", "Page three text"],
            page_excs=[None, TESSERACT_TIMEOUT, None],
        )
        text = _extract_image_text(TIFF_LE_BYTES, "multi.tiff")
        assert "## Page 1\nPage one text" in text
        assert "## Page 2\n[page 2 skipped: OCR timed out after 60s]" in text
        assert "## Page 3\nPage three text" in text

    def test_single_page_timeout_fails_document(self, monkeypatch):
        """No text was extracted, so per #428 the document must fail."""
        _install_fake_ocr(monkeypatch, page_texts=["x"], page_excs=[TESSERACT_TIMEOUT])
        with pytest.raises(ApplicationError, match="OCR_PAGE_TIMEOUT_SECONDS") as exc_info:
            _extract_image_text(PNG_BYTES, FILENAME)
        assert exc_info.value.type == "ImageOcrTimeout"
        assert exc_info.value.non_retryable is True

    def test_multipage_every_page_timing_out_fails_document(self, monkeypatch):
        _install_fake_ocr(
            monkeypatch,
            n_frames=2,
            page_texts=["a", "b"],
            page_excs=[TESSERACT_TIMEOUT, TESSERACT_TIMEOUT],
        )
        with pytest.raises(ApplicationError) as exc_info:
            _extract_image_text(TIFF_LE_BYTES, "slow.tiff")
        assert exc_info.value.type == "ImageOcrTimeout"

    def test_non_timeout_runtime_error_still_fails_as_ocr_error(self, monkeypatch):
        """Only pytesseract's timeout message counts as a timeout."""
        _install_fake_ocr(
            monkeypatch, page_texts=["x"], page_excs=[RuntimeError("tesseract crashed")]
        )
        with pytest.raises(ApplicationError) as exc_info:
            _extract_image_text(PNG_BYTES, FILENAME)
        assert exc_info.value.type == "ImageOcrFailed"

    def test_oversized_image_rejected_before_decode(self, monkeypatch):
        calls: list[dict] = []
        _install_fake_ocr(monkeypatch, return_text="text", size=(10_000, 10_000), calls=calls)
        with pytest.raises(ApplicationError, match="OCR_MAX_IMAGE_PIXELS") as exc_info:
            _extract_image_text(PNG_BYTES, FILENAME)
        assert exc_info.value.type == "ImageTooLarge"
        assert exc_info.value.non_retryable is True
        assert calls == []

    def test_oversized_tiff_page_is_skipped_not_decoded(self, monkeypatch):
        calls: list[dict] = []
        _install_fake_ocr(
            monkeypatch,
            n_frames=2,
            page_texts=["Page one text", "Page two text"],
            page_sizes=[(100, 100), (10_000, 10_000)],
            calls=calls,
        )
        text = _extract_image_text(TIFF_LE_BYTES, "mixed.tiff")
        assert "## Page 1\nPage one text" in text
        assert "[page 2 skipped: 100000000 pixels exceeds OCR_MAX_IMAGE_PIXELS" in text
        assert len(calls) == 1

    def test_document_budget_stops_remaining_pages(self, monkeypatch):
        """Pages after the per-document budget runs out are not OCR'd."""
        _set_limits(monkeypatch, page_timeout_seconds=60, document_timeout_seconds=100)
        clock = {"now": 0.0}
        monkeypatch.setattr(extract_module, "_ocr_clock", lambda: clock["now"])

        def _advance():
            clock["now"] += 60.0  # each page "takes" 60s of OCR time

        calls: list[dict] = []
        _install_fake_ocr(
            monkeypatch,
            n_frames=4,
            page_texts=["p1", "p2", "p3", "p4"],
            calls=calls,
            on_call=_advance,
        )
        text = _extract_image_text(TIFF_LE_BYTES, "long.tiff")
        # Page 1 gets the full page timeout; page 2 only the 40s left.
        assert calls == [{"timeout": 60}, {"timeout": 40}]
        assert "## Page 2\np2" in text
        assert "## Page 3" not in text
        assert text.endswith(
            "[truncated: OCR time budget of 100s reached; pages 3-4 of 4 were not OCR'd]"
        )

    def test_concurrent_ocr_is_bounded(self, monkeypatch):
        _set_limits(monkeypatch, max_concurrency=2)
        lock = threading.Lock()
        state = {"running": 0, "peak": 0}

        def _track():
            with lock:
                state["running"] += 1
                state["peak"] = max(state["peak"], state["running"])
            time.sleep(0.05)
            with lock:
                state["running"] -= 1

        _install_fake_ocr(monkeypatch, return_text="text", on_call=_track)
        threads = [
            threading.Thread(target=_extract_image_text, args=(PNG_BYTES, FILENAME))
            for _ in range(6)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert state["peak"] == 2
