"""File-type support registry -- the single contract for validation, sniffing,
extraction dispatch, and docs (#117).

Problem this replaces
----------------------
Before this module, "what file types does Inherent accept" was answered
independently in five places that had to be edited in lockstep, with nothing
enforcing agreement between them:

- ``services/inh-public-api-svc/src/config/constants.py`` -- ``ALLOWED_MIME_TYPES``
- ``services/inh-public-api-svc/src/mcp_server/server.py`` -- ``SUPPORTED_TEXT_MIME_TYPES``,
  derived from ``ALLOWED_MIME_TYPES`` by a ``.startswith("text/")`` string guess
- ``services/inh-ingestion-svc/src/temporal/activities/extract.py`` -- the
  ``_extract_text_inner`` content-type if/elif dispatch
- ``docs/index.md``, ``docs/reference/mcp-tools.md``,
  ``docs/reference/configuration.md``, ``docs/examples/README.md``
- ``tests/test_extraction_by_type.py``, ``tests/unit/test_upload_document.py``

Same drift class as #9 (README/validation/extraction disagreement) and the
same registry lesson as #100 (the MCP ``_TOOLS`` registry).

Both services now import ``FILE_TYPE_REGISTRY`` (or the derived helpers
below) instead of hardcoding their own list. Docs are generated from /
verified against it (``scripts/generate_supported_formats.py`` +
``services/inh-public-api-svc/tests/unit/test_docs_sync.py``). A content
type reaching ingestion with no matching entry hard-fails the document
instead of silently ``decode(errors="ignore")``-ing it.

Two contract holes this closes (see the #117 issue body):

1. MIME type is entirely client-supplied and was never checked against the
   actual bytes -- a mislabeled binary (PNG uploaded as ``text/plain``)
   passed validation and was garbled downstream. See ``sniff_content_type``.
2. A type accepted at upload but missing from the extraction dispatch fell
   through to a lossy default decode instead of a hard failure. There is no
   default branch anymore: a content type with no registry entry (or a
   registry entry with no wired extractor) is itself the signal to fail the
   document with an actionable ``error_message``.

This module is intentionally dependency-light (stdlib only): both services
depend on it, and it must never force either one to install extraction
libraries (pypdf, python-docx, pytesseract, ...) it doesn't otherwise need.
The ``extractor`` field is therefore a string dispatch KEY, not an import --
the actual function lives in ``inh-ingestion-svc``'s extraction module and is
looked up by that key (see ``EXTRACTORS`` there, and
``services/inh-ingestion-svc/tests/test_temporal_activities.py::
TestFileTypeRegistryDispatch::test_every_registry_extractor_key_is_wired``,
which pins that every key here is wired).
"""

from __future__ import annotations

import codecs
import json
from dataclasses import dataclass
from typing import Literal

# ---------------------------------------------------------------------------
# Controlled vocabularies
# ---------------------------------------------------------------------------

# Strategy family #129's format-aware chunker will branch on. A closed Literal
# (not a free string) so a typo can't silently mint a new, unhandled hint --
# it fails at the FileTypeSpec call site instead of at chunk time.
# "code" added by #122: source files are neither prose nor tabular/structured
# data -- a future chunker wants to split on function/class boundaries, not
# sentence boundaries, so it needs its own hint rather than overloading
# "structured" (configs/JSON) or "prose" (docs). Deliberate, matching the
# Literal's own purpose (a typo mints a *rejected* value, not a silently new
# one) -- not consumed by any chunker yet (#129 is still pending), so adding
# it now cannot change current behavior.
ChunkingHint = Literal["prose", "tabular", "structured", "media", "code"]

# Which upload surface(s) accept a type. "mcp" additionally exposes it through
# the MCP `upload_document` tool, which only transports inline UTF-8 TEXT (#87
# Task 3 -- MCP tool arguments are JSON strings, so binary bytes cannot cross
# that boundary at all). Binary formats are REST-only by construction, not by
# policy choice.
Surface = Literal["rest", "mcp"]

# What happens when `optional_extra` is required but not installed.
# - "hard_fail": extraction raises; the document is marked failed.
# - "placeholder": extraction returns a placeholder string so the document
#   still flows through the pipeline (0 useful chunks, but not a hard
#   failure) -- mirrors image/png's existing OCR-unavailable fallback.
# Only meaningful when `optional_extra` is set: with no optional dependency,
# a missing REQUIRED library is always a hard failure regardless of this
# field's value.
Degradation = Literal["hard_fail", "placeholder"]


@dataclass(frozen=True)
class FileTypeSpec:
    """Everything one file type needs to fully describe itself (#117).

    Every field answers a question some now-deleted piece of scattered code
    used to answer independently:

    ============================ ===========================================
    Field                        Replaces
    ============================ ===========================================
    ``mime_types``                ``ALLOWED_MIME_TYPES`` membership check
    ``surfaces``                  ``SUPPORTED_TEXT_MIME_TYPES`` string guess
    ``extractor``                 the ``extract.py`` if/elif dispatch
    ``magic``                     nothing -- the verification hole #117 closes
    ``chunking_hint``              input to #129's format-aware chunker
    ``optional_extra``/``degradation``  the ad hoc OCR-availability try/except
    ``max_size_bytes``            per-format override of the global cap
    ============================ ===========================================
    """

    # Short, stable identifier. Used as the extraction dispatch key and in
    # error messages/logs -- an internal name, never shown as the "type" to
    # an end user (that's `mime_types[0]`).
    key: str

    # Canonical MIME type first, any accepted aliases after. All are valid
    # values for the upload's declared Content-Type.
    mime_types: tuple[str, ...]

    # Filename extensions (with leading dot), e.g. (".md", ".markdown").
    # Consulted as a fallback classifier for a generic/absent content-type
    # (e.g. "application/octet-stream" or no Content-Type at all) by
    # `get_spec_for_upload` (#122) -- completing the design this field was
    # originally reserved for (see the #117 PR). A SPECIFIC-but-unregistered
    # declared MIME type is deliberately NOT widened by this: the fallback
    # only fires when the content type itself carries no real information,
    # so an over-broad extension list cannot turn every unknown text file
    # into an accepted upload (see `get_spec_for_upload`'s docstring). Also
    # the substrate for a future extension-based consumer (e.g. #130's ZIP
    # member classification) to share instead of re-deriving its own list.
    extensions: tuple[str, ...]

    # Magic-byte signature checked at intake (see `sniff_content_type`).
    # None for every current text format -- there is no binary signature to
    # check for free-form text, so the sniff for those relies entirely on the
    # cross-check against OTHER specs' signatures (a text/plain upload whose
    # bytes match a known binary signature is still caught).
    magic: bytes | None

    # Which upload surface(s) accept this type.
    surfaces: frozenset[Surface]

    # Dispatch key into inh-ingestion-svc's EXTRACTORS map
    # (src/temporal/activities/extract.py). A string, not a callable/import,
    # so this package stays free of extraction-library dependencies.
    extractor: str

    # Strategy family #129's format-aware chunker will branch on.
    chunking_hint: ChunkingHint

    # pyproject optional-dependency group gating a heavy/optional extractor
    # library (existing pattern: "ocr" for pytesseract+pillow). None means
    # the extractor's dependencies are part of the service's core install.
    optional_extra: str | None = None

    # Behavior when `optional_extra` is required but missing. See the
    # `Degradation` docstring above.
    degradation: Degradation = "hard_fail"

    # Per-format upload size cap override, in bytes. None means "use the
    # service's global MAX_UPLOAD_SIZE_BYTES default".
    max_size_bytes: int | None = None

    # Overrides the default `_SNIFF_WINDOW` (1024 bytes) tolerance for THIS
    # spec's OWN `magic` signature only. None (the default) means "use the
    # standard tolerant window" -- correct for a real binary container
    # format like PDF, which legitimately has leading junk (BOM, blank
    # lines) before its signature in real-world files (see
    # `sniff_content_type`'s docstring). Set this to a SMALL value only for
    # a format whose real files NEVER have anything before the signature --
    # otherwise a substring match anywhere in a large window can
    # false-positive on ordinary PROSE that happens to mention the magic
    # bytes (#126 review item 5: RTF's `{\rtf` is exactly this -- unlike
    # `%PDF-`, it is plausible English prose, e.g. a sentence explaining
    # RTF's own file format, so a 1024-byte substring search rejects
    # legitimate text/markdown/html/eml uploads that merely discuss RTF).
    magic_anchor_window: int | None = None

    # Additional magic-byte signatures accepted as equivalent to `magic`
    # for THIS spec (#120). Used when one MIME type has two legitimate
    # on-disk layouts that cannot share a single signature -- TIFF is the
    # concrete case (little-endian `II*\x00` vs big-endian `MM\x00*`).
    # Empty (the default) for every format with one signature. Sniffing
    # treats `magic` plus these alternates as an OR: content matches the
    # declared type when ANY of them appears in the anchor window.
    magic_alternates: tuple[bytes, ...] = ()

    # `(offset, signature)` pairs that must ALL match at those EXACT offsets
    # for content to be this type. Where `magic`/`magic_alternates` are an OR
    # of "appears somewhere in the window", this is an AND of "is exactly
    # here" -- the shape a container format needs when its identity is split
    # across fixed positions rather than carried by one leading signature.
    #
    # WebP is the concrete case: it is a RIFF container, so `RIFF` occupies
    # bytes 0-3, bytes 4-7 are a file-size field that varies per file (so no
    # single contiguous signature spans the header), and `WEBP` sits at bytes
    # 8-11. A window search for `WEBP` alone accepts prose that merely
    # mentions the string, and accepts a RIFF-less file; requiring both
    # segments rejects both while still accepting every real WebP.
    #
    # When set, this REPLACES the `magic`/`magic_alternates` window search
    # for matching -- `magic` stays populated as the format's identifying
    # signature (it is what the shared-magic-family logic and the docs
    # compare against), but it is not what the sniff tests. Keep the pairs
    # sorted by offset: consumers that synthesize a minimal file of this
    # type write them in order.
    magic_segments: tuple[tuple[int, bytes], ...] = ()

    # Whether the extension-mismatch check (`check_extension_consistency`)
    # should be SKIPPED for this format, even though it has a `magic`
    # signature (used for sniffing above). Set for a format whose bytes are
    # genuinely ASCII/text -- RTF is a control-word TEXT format, not a
    # binary container, so it is plausibly declared under a generic text/*
    # Content-Type by a real client, exactly the same "text/plain is a
    # truthful, IANA-valid Content-Type for X" argument
    # `check_extension_consistency`'s own docstring already makes for
    # .txt/.md/.csv/.html (#126 review item 6). False (the default) for
    # every genuinely BINARY container format (docx/epub/odt/png/pdf/...),
    # where a mismatched extension IS still a real, actionable
    # contradiction that must stay caught.
    extension_check_exempt: bool = False

    # Per-extension override resolving to a SPECIFIC canonical MIME type,
    # needed only by a spec whose `mime_types` pools MULTIPLE distinct
    # sub-formats under one registry entry (#197; currently only "code" --
    # #122's 21 extensions sharing one extractor). `mime_types[0]` is a fine
    # stand-in for "the" MIME type when a spec describes exactly ONE format
    # (every other current entry) -- it is NOT a stand-in for a SPECIFIC
    # extension when `mime_types` is actually a pool of aliases spanning many
    # distinct languages: before this field existed, every code file
    # uploaded over MCP with `content_type` omitted resolved to
    # `mime_types[0]` == "text/x-python" regardless of whether it was a .go,
    # .java, or .sql file (verified in #197: app.js, lib.go, Main.java,
    # q.sql, s.sh, x.rs all mislabelled identically). None (the default,
    # every spec but "code") means "mime_types[0] IS the answer for every
    # extension this spec declares" -- see `mime_type_for_extension` below,
    # the one place this field is consulted.
    #
    # A tuple of (extension, mime) pairs -- NOT a `dict` (review follow-up:
    # a plain `dict` field breaks this `@dataclass(frozen=True)`'s own
    # contract two ways at once: `hash(spec)` / `set(FILE_TYPE_REGISTRY)`
    # raise `TypeError: unhashable type: 'dict'` the moment anything hashes
    # a spec, and `spec.mime_type_by_extension['.py'] = 'x'` mutates the
    # process-global registry despite `frozen=True`, since freezing a
    # dataclass only blocks reassigning its OWN attributes, not mutating a
    # mutable object one of them points to. `MappingProxyType` fixes the
    # second problem but not the first -- a proxy of a dict is itself
    # unhashable. A tuple of pairs is both immutable and hashable, matching
    # every other field on this class -- see `mime_type_for_extension`'s
    # linear scan, the only place this is read). Keys are lowercased
    # extensions WITH the leading dot (e.g. ".go"), matching `extensions`
    # above.
    mime_type_by_extension: tuple[tuple[str, str], ...] | None = None

    # Broader MIME types that are also a true label for this format but say
    # less than its extension does (#123): a notebook IS JSON, so clients send
    # `application/json` for `.ipynb`. When one of these is declared and the
    # filename has this spec's extension, the extension wins.
    broader_mime_types: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------
# One entry per currently-supported format. The FIRST EIGHT entries match
# the pre-#117 constants.py ALLOWED_MIME_TYPES ordering exactly (plain text,
# Markdown, CSV, HTML, PDF, JSON, DOCX, PNG), so the 400 error text for those
# eight is byte-for-byte unchanged by this migration -- entries after PNG are
# formats #117 itself did not cover (#118+), appended in whatever order their
# own issues landed; nothing beyond "the first eight" was ever a promise.
# (docs/index.md's prose list happened to state JSON before PDF -- a
# pre-existing, harmless inconsistency between two human-readable listings
# that predates #117; this registry follows the CODE's order, the one that
# actually appears in a response body.)
#
# Adding a NEW format (the whole point of #117) is:
#   1. One FileTypeSpec entry below.
#   2. One function + EXTRACTORS[key] entry in inh-ingestion-svc's extract.py.
#   3. `uv run python scripts/generate_supported_formats.py` to refresh docs.
# REST validation, MCP exposure (if `surfaces` includes "mcp"), extraction
# dispatch, and the docs table all pick it up with no other edits.
# Per-format upload cap for audio (mp3/wav/m4a), in bytes (#431).
#
# Before #431 audio left `max_size_bytes=None` and inherited the public API's
# global MAX_UPLOAD_SIZE_BYTES. That coupled two unrelated decisions: raising
# the global cap for large PDFs would silently admit longer recordings, whose
# cost (CPU minutes of Whisper) scales with duration, not bytes. Pinning audio
# to its own value decouples them.
#
# 50 MiB equals today's global cap on purpose -- the upload body is buffered in
# memory, so audio must never exceed it. What 50 MiB holds depends on encoding:
#   wav 16-bit 44.1 kHz stereo (CD)   ~5 min
#   wav 16-bit 16 kHz mono (speech)   ~27 min
#   mp3/m4a 128 kbps                  ~55 min
#   mp3/m4a 64 kbps                   ~1 h 49 min
#   mp3/m4a 32 kbps                   ~3 h 38 min
# Recordings over ASR_MAX_DURATION_SECONDS (default 2 h) still pass this byte
# check and fail later in ingestion's duration guard; bytes cannot bound
# duration for compressed formats without rejecting ordinary files.
# Documented in docs/reference/file-types.md ("Size limits").
AUDIO_MAX_SIZE_BYTES = 50 * 1024 * 1024


FILE_TYPE_REGISTRY: tuple[FileTypeSpec, ...] = (
    FileTypeSpec(
        key="txt",
        mime_types=("text/plain",),
        extensions=(".txt",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="markdown",
        mime_types=("text/markdown",),
        extensions=(".md", ".markdown"),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="csv",
        mime_types=("text/csv",),
        extensions=(".csv",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="tabular",
    ),
    FileTypeSpec(
        key="html",
        mime_types=("text/html",),
        extensions=(".html", ".htm"),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="html",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="pdf",
        mime_types=("application/pdf",),
        extensions=(".pdf",),
        magic=b"%PDF-",
        surfaces=frozenset({"rest"}),
        extractor="pdf",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="json",
        mime_types=("application/json",),
        extensions=(".json",),
        magic=None,
        # REST-only: MCP upload_document is text/*-only by design (#87 Task
        # 3), and JSON is a distinct content family even though it's
        # transported as text.
        surfaces=frozenset({"rest"}),
        extractor="json_pretty",
        chunking_hint="structured",
    ),
    FileTypeSpec(
        key="docx",
        mime_types=("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
        extensions=(".docx",),
        # DOCX is a ZIP container (OOXML); PK\x03\x04 is the local-file-header
        # signature every ZIP starts with. NOTE: this signature is shared by
        # every OOXML sibling format (xlsx below, pptx below, and ZIP itself
        # #130) -- a 4-byte prefix cannot distinguish "this zip is a .docx"
        # from "this zip is a .xlsx" or "this zip is a .pptx". It DOES still
        # catch a non-zip file (text, PNG, ...) mislabeled as docx, which is
        # what #117 requires. Disambiguating between OOXML siblings needs
        # inspecting the zip's internal `[Content_Types].xml`, which this
        # lightweight sniff deliberately does not do -- see
        # `check_extension_consistency` (filename) and the extraction stage
        # (fails loudly on a structurally wrong OOXML part set) for the two
        # layers that catch a genuinely mislabeled upload instead.
        magic=b"PK\x03\x04",
        surfaces=frozenset({"rest"}),
        extractor="docx",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="xlsx",
        mime_types=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",),
        extensions=(".xlsx",),
        # Same ZIP local-file-header signature as docx/pptx -- see the docx
        # entry's comment and `_magic_families_overlap` for why this is
        # correct (allow, not reject) rather than a bug. Legacy `.xls` is a
        # completely different binary format (OLE2/CFBF, magic
        # D0 CF 11 E0 A1 B1 1A E1) with NO registry entry -- it is not this
        # spec's `extensions`, so a declared `.xls` upload 400s via the
        # standard `UnknownContentTypeError` (never accept-then-garble). That
        # message names every supported type, including this xlsx entry, AND
        # (#192) appends the #118 issue body's suggested bespoke "convert to
        # .xlsx" sentence -- see `_LEGACY_FORMAT_HINTS` next to
        # `UnknownContentTypeError` above. Dispatch itself is unchanged:
        # `.xls` still has no registry entry and still hard-fails here.
        magic=b"PK\x03\x04",
        surfaces=frozenset({"rest"}),
        extractor="xlsx",
        chunking_hint="tabular",
    ),
    FileTypeSpec(
        key="pptx",
        mime_types=("application/vnd.openxmlformats-officedocument.presentationml.presentation",),
        extensions=(".pptx",),
        # Same ZIP family as docx/xlsx -- see the docx entry's comment.
        # Legacy `.ppt` (OLE2/CFBF) has no registry entry, same reasoning as
        # xlsx/.xls above -- including the #192 bespoke-message treatment.
        magic=b"PK\x03\x04",
        surfaces=frozenset({"rest"}),
        extractor="pptx",
        # ChunkingHint has no "sections" member (the #119 issue's proposed
        # name for slide-boundary chunking) -- "structured" is the closest
        # existing value: like JSON, a PPTX is a sequence of discrete,
        # addressable units (slides) rather than continuous prose, which is
        # exactly what #129's format-aware chunker needs to know to chunk on
        # slide boundaries instead of sentence/paragraph breaks.
        chunking_hint="structured",
    ),
    FileTypeSpec(
        key="png",
        mime_types=("image/png",),
        extensions=(".png",),
        magic=b"\x89PNG\r\n\x1a\n",
        surfaces=frozenset({"rest"}),
        extractor="image_ocr",
        chunking_hint="media",
        optional_extra="ocr",
        degradation="placeholder",
    ),
    # -- Image OCR siblings (#120) -- same extractor/extra/degradation as
    # png. Pillow already decodes these; the previous allowlist was the only
    # gate keeping JPEG/WebP/TIFF/BMP out. GIF is deliberately excluded in
    # v1 (animation / multi-frame ambiguity). Magic sniffing is mandatory
    # here: images are the canonical mislabeled-binary case (#117).
    FileTypeSpec(
        key="jpeg",
        mime_types=("image/jpeg",),
        extensions=(".jpg", ".jpeg"),
        # SOI marker; real JPEGs always start with these three bytes.
        magic=b"\xff\xd8\xff",
        surfaces=frozenset({"rest"}),
        extractor="image_ocr",
        chunking_hint="media",
        optional_extra="ocr",
        degradation="placeholder",
        magic_anchor_window=3,
    ),
    FileTypeSpec(
        key="webp",
        mime_types=("image/webp",),
        extensions=(".webp",),
        # WebP is a RIFF container: bytes 0-3 are "RIFF", bytes 4-7 are a
        # per-file size field, and bytes 8-11 are "WEBP". `magic` names the
        # signature that identifies the format ("WEBP", not the "RIFF"
        # prefix WAV/AVI also carry), but identity needs BOTH fixed
        # positions, which is what magic_segments expresses -- see that
        # field's comment for why a window search for "WEBP" alone is not
        # enough (it accepts prose mentioning the string, and RIFF-less
        # files). No magic_anchor_window: the segments pin exact offsets,
        # so there is no window to widen or narrow.
        magic=b"WEBP",
        magic_segments=((0, b"RIFF"), (8, b"WEBP")),
        surfaces=frozenset({"rest"}),
        extractor="image_ocr",
        chunking_hint="media",
        optional_extra="ocr",
        degradation="placeholder",
    ),
    FileTypeSpec(
        key="tiff",
        mime_types=("image/tiff",),
        extensions=(".tif", ".tiff"),
        # A TIFF header is a 2-byte order mark ("II" little-endian / "MM"
        # big-endian) followed by a 2-byte version: 42 for classic TIFF,
        # 43 for BigTIFF (the 64-bit-offset variant). That is four legal
        # signatures, and all four are real files a client can declare as
        # image/tiff -- sniffing only the classic pair rejected valid
        # BigTIFF uploads at intake. Primary stays classic little-endian
        # (overwhelmingly the common case); the other three are alternates,
        # which sniffing ORs together via _spec_magics.
        magic=b"II*\x00",
        surfaces=frozenset({"rest"}),
        extractor="image_ocr",
        chunking_hint="media",
        optional_extra="ocr",
        degradation="placeholder",
        # Every TIFF signature is exactly 4 bytes at offset 0, so a 4-byte
        # window means "must start with one of them" -- no prose can match.
        magic_anchor_window=4,
        magic_alternates=(b"MM\x00*", b"II+\x00", b"MM\x00+"),
    ),
    FileTypeSpec(
        key="bmp",
        mime_types=("image/bmp",),
        extensions=(".bmp",),
        # "BM" is two ASCII letters -- plausible in ordinary prose -- so
        # the signature is anchored to the first 2 bytes (same RTF lesson,
        # #126 review item 5 / magic_anchor_window).
        magic=b"BM",
        surfaces=frozenset({"rest"}),
        extractor="image_ocr",
        chunking_hint="media",
        optional_extra="ocr",
        degradation="placeholder",
        magic_anchor_window=2,
    ),
    # -- Long-tail formats (#124/#125/#126) -- the low-dependency group: EML
    # needs only the stdlib `email` package, EPUB needs stdlib `zipfile` plus
    # the bs4 already a core dep, RTF needs one tiny pure-Python dep
    # (striprtf), and ODT is a zip of XML read through the same tag-strip
    # path as HTML/EPUB. All REST-only: EML transports raw, possibly
    # non-UTF-8-encoded bytes and the other three are binary containers, none
    # of which can cross the MCP upload_document tool's inline-UTF-8-text-only
    # boundary (#87 Task 3).
    FileTypeSpec(
        key="eml",
        mime_types=("message/rfc822",),
        extensions=(".eml",),
        # RFC 822 messages have no binary file signature -- like every other
        # text/* entry above, this relies entirely on sniff_content_type's
        # cross-check against OTHER specs' signatures (e.g. real PNG bytes
        # declared message/rfc822 are still caught).
        magic=None,
        surfaces=frozenset({"rest"}),
        extractor="eml",
        chunking_hint="prose",
        # An email is text, so clients (and the MCP fallback) label it
        # text/plain. Read that way, its raw MIME source would be indexed,
        # attachment names and encoded attachments included (#191).
        broader_mime_types=("text/plain",),
    ),
    FileTypeSpec(
        key="epub",
        mime_types=("application/epub+zip",),
        extensions=(".epub",),
        # EPUB is a ZIP container (OCF) -- shares the identical PK\x03\x04
        # signature with docx/xlsx/pptx/odt/zip. See the `docx` entry's
        # comment and `_magic_families_overlap`: this is a "same family,
        # cannot disambiguate at this level" case, not a conflict -- both
        # docx and epub still validate correctly (pinned by
        # test_docx_still_validates_with_epub_and_odt_registered in
        # inh-contracts' test suite).
        magic=b"PK\x03\x04",
        surfaces=frozenset({"rest"}),
        extractor="epub",
        # The closed ChunkingHint vocabulary (#129) has no dedicated
        # "chapter-segmented" value yet; "prose" is the closest existing fit
        # for long-form chapter text. The extractor's own "## Chapter N"
        # markers (spine order) are what give a future format-aware chunker
        # the actual chapter boundaries to split on.
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="rtf",
        # application/rtf is the canonical/registered IANA type; text/rtf is
        # the alias many real-world clients (older Word exports, macOS
        # TextEdit) send instead -- both must be accepted (#126).
        mime_types=("application/rtf", "text/rtf"),
        extensions=(".rtf",),
        # Real RTF files begin with the literal control word "{\rtf1..." --
        # a distinct signature from every other family registered here (not
        # the shared ZIP PK\x03\x04 prefix), so this one gets a real,
        # disambiguating magic check rather than a same-family pass-through.
        magic=b"{\\rtf",
        # ANCHORED to the first 8 bytes (5-byte magic + 3 bytes of slack for
        # a stray UTF-8 BOM) rather than the default 1024-byte window: a
        # real RTF file's signature is always at byte 0, and unlike PDF's
        # `%PDF-`, the string "{\rtf" is plausible ordinary prose (e.g. a
        # sentence about RTF itself) that a full-window substring search
        # would wrongly reject when it appears anywhere in an unrelated
        # text/markdown/html/eml upload (#126 review item 5).
        magic_anchor_window=8,
        # RTF is a control-word TEXT format, not a binary container --
        # exempted from the binary-extension mismatch check the same way
        # .txt/.md/.csv/.html are, since text/plain is a truthful Content-
        # Type a real client may declare for it (#126 review item 6).
        extension_check_exempt=True,
        surfaces=frozenset({"rest"}),
        extractor="rtf",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="odt",
        mime_types=("application/vnd.oasis.opendocument.text",),
        extensions=(".odt",),
        # ODT is also a ZIP container (ODF) -- same PK\x03\x04 family as
        # docx/epub above; see the epub entry's comment for why this is safe.
        magic=b"PK\x03\x04",
        surfaces=frozenset({"rest"}),
        extractor="odt",
        chunking_hint="prose",
    ),
    # -- #121: structured text (YAML, TOML, XML) -------------------------
    # Ingested as decoded text with NO parse step: malformed YAML is still
    # searchable rather than rejecting the upload over a syntax error a
    # human writer made (the same "never lossy, never a hard gate on
    # correctness" philosophy `_decode_text` already applies -- see
    # extract.py). RFC 9512 registers "application/yaml"; "text/yaml" is
    # the long-standing de facto alias most tooling still emits.
    FileTypeSpec(
        key="yaml",
        mime_types=("application/yaml", "text/yaml"),
        extensions=(".yaml", ".yml"),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="structured",
    ),
    FileTypeSpec(
        key="toml",
        mime_types=("application/toml",),
        extensions=(".toml",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="structured",
    ),
    # XML tags are stripped via the same BeautifulSoup `html.parser` path as
    # HTML (extractor="xml" -> `_extract_html_text` in inh-ingestion-svc) --
    # deliberately the stdlib `html.parser` backend, not `lxml`'s XML mode:
    # `html.parser` never resolves DTDs or external entities at all, so it
    # has no XXE / billion-laughs entity-expansion surface on untrusted
    # input, unlike a naive `xml.etree.ElementTree.parse`. Trade-off: it is
    # not a strict/validating XML parser, so malformed XML degrades to
    # best-effort text extraction instead of raising -- consistent with
    # YAML/TOML's own "still searchable" policy above. Attribute VALUES are
    # dropped (only element text content survives `get_text()`), same as
    # HTML's existing attribute-stripping behavior.
    FileTypeSpec(
        key="xml",
        mime_types=("application/xml", "text/xml"),
        extensions=(".xml",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="xml",
        chunking_hint="structured",
    ),
    # -- #122: source code -- explicit extension contract ----------------
    # The 21-extension allowlist IS the contract (`extensions` below is the
    # authoritative source of truth per the issue) -- `mime_types` is an
    # accepted-alias convenience layer on top of it, not the gate: a client
    # sending a generic/absent content type (see `get_spec_for_upload`)
    # falls back to this list. Extraction is a plain decode (chunking_hint
    # "code" -- see the ChunkingHint comment -- awaits #129's chunker;
    # "plain decode until then" per the issue).
    FileTypeSpec(
        key="code",
        mime_types=(
            "text/x-python",
            "application/javascript",
            "text/javascript",
            "application/typescript",
            "text/x-go",
            "text/x-java-source",
            "text/x-rustsrc",
            "text/x-csrc",
            "text/x-chdr",
            "text/x-c++src",
            "text/x-csharp",
            "text/x-ruby",
            "text/x-php",
            "text/x-swift",
            "text/x-kotlin",
            "text/x-scala",
            "application/x-sh",
            "text/x-sh",
            "application/sql",
            "text/x-sql",
            "text/x-r-source",
            "text/x-lua",
        ),
        extensions=(
            ".py",
            ".js",
            ".ts",
            ".tsx",
            ".jsx",
            ".go",
            ".java",
            ".rs",
            ".c",
            ".h",
            ".cpp",
            ".cs",
            ".rb",
            ".php",
            ".swift",
            ".kt",
            ".scala",
            ".sh",
            ".sql",
            ".r",
            ".lua",
        ),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="text_passthrough",
        chunking_hint="code",
        # #197 fix: `mime_types` above is a POOL of 22 accepted aliases for
        # 21 extensions -- not a positional, one-per-extension mapping (.js,
        # .sh, and .sql each legitimately have two accepted aliases; .ts/
        # .tsx/.jsx share no dedicated IANA-registered type at all). Every
        # value here is still a member of `mime_types` above (so declaring it
        # explicitly on either surface keeps working exactly as before) --
        # this map only decides which ONE of the accepted aliases is
        # "canonical" for a given extension when the caller doesn't declare
        # one, replacing the old `mime_types[0]` guess that answered
        # "text/x-python" for every single one of them.
        mime_type_by_extension=(
            (".py", "text/x-python"),
            (".js", "text/javascript"),
            (".ts", "application/typescript"),
            (".tsx", "application/typescript"),
            (".jsx", "text/javascript"),
            (".go", "text/x-go"),
            (".java", "text/x-java-source"),
            (".rs", "text/x-rustsrc"),
            (".c", "text/x-csrc"),
            (".h", "text/x-chdr"),
            (".cpp", "text/x-c++src"),
            (".cs", "text/x-csharp"),
            (".rb", "text/x-ruby"),
            (".php", "text/x-php"),
            (".swift", "text/x-swift"),
            (".kt", "text/x-kotlin"),
            (".scala", "text/x-scala"),
            (".sh", "application/x-sh"),
            (".sql", "application/sql"),
            (".r", "text/x-r-source"),
            (".lua", "text/x-lua"),
        ),
    ),
    # -- #127: transcripts (SRT, WebVTT) ----------------------------------
    # Cue numbers and raw per-cue timestamp lines are stripped; cue text is
    # joined into prose with a coarse `[t=MM:SS]` marker reinserted every
    # few cues so an agent can still cite roughly WHEN something was said
    # without the sentence-level timestamp noise polluting embeddings (see
    # `_extract_subtitle_text` in inh-ingestion-svc for the exact policy).
    FileTypeSpec(
        key="srt",
        mime_types=("application/x-subrip",),
        extensions=(".srt",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="srt",
        chunking_hint="prose",
    ),
    FileTypeSpec(
        key="vtt",
        mime_types=("text/vtt",),
        extensions=(".vtt",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="vtt",
        chunking_hint="prose",
    ),
    # -- #128: audio (speech-to-text behind optional `asr` extra) ----------
    # Mirror PNG OCR: REST-only binary, optional_extra + placeholder
    # degradation. Shared extractor key `audio_asr` (Sprint 1 stub returns
    # the placeholder; Sprint 2/3 wire faster-whisper). Size is capped by
    # AUDIO_MAX_SIZE_BYTES (#431; see its comment) -- do NOT raise it above
    # the public API's global upload cap.
    # Magic choices (Sprint 0): wav=`RIFF` (always at byte 0); m4a=`ftyp`
    # (ISO BMFF, typically at offset 4); mp3=`None` because ID3 is optional
    # and MPEG frame-sync bytes false-positive too easily in a wide window.
    # Cross-format sniff (check 2) is ID3v2-aware for mp3: skip the tag body
    # so embedded APIC album-art PNG/JPEG is not treated as a type mismatch
    # (see `_id3v2_payload_offset` / `sniff_content_type`).
    FileTypeSpec(
        key="mp3",
        mime_types=("audio/mpeg", "audio/mp3"),
        extensions=(".mp3",),
        magic=None,
        surfaces=frozenset({"rest"}),
        extractor="audio_asr",
        chunking_hint="prose",
        optional_extra="asr",
        degradation="placeholder",
        max_size_bytes=AUDIO_MAX_SIZE_BYTES,
    ),
    FileTypeSpec(
        key="wav",
        mime_types=("audio/wav", "audio/x-wav"),
        extensions=(".wav",),
        # WAV is a RIFF container, like WebP: "RIFF" at bytes 0-3, a size
        # field at 4-7, "WAVE" at 8-11. A bare "RIFF" magic would make every
        # WebP upload trip check 2 (both start with RIFF), so identity is
        # pinned with magic_segments, mirroring the webp entry. `magic`
        # names the distinguishing form type ("WAVE"), not the shared prefix.
        magic=b"WAVE",
        magic_segments=((0, b"RIFF"), (8, b"WAVE")),
        surfaces=frozenset({"rest"}),
        extractor="audio_asr",
        chunking_hint="prose",
        optional_extra="asr",
        degradation="placeholder",
        max_size_bytes=AUDIO_MAX_SIZE_BYTES,
    ),
    FileTypeSpec(
        key="m4a",
        # audio/mp4 is the IANA type; audio/x-m4a is a common alias clients
        # still send for Apple/QuickTime exports.
        mime_types=("audio/mp4", "audio/x-m4a"),
        extensions=(".m4a",),
        magic=b"ftyp",
        # 'ftyp' sits at offset 4 after a 4-byte size field in ISO BMFF.
        magic_anchor_window=16,
        surfaces=frozenset({"rest"}),
        extractor="audio_asr",
        chunking_hint="prose",
        optional_extra="asr",
        degradation="placeholder",
        max_size_bytes=AUDIO_MAX_SIZE_BYTES,
    ),
    # -- #123: Jupyter notebooks -------------------------------------------
    # JSON text, so MCP can carry it. "structured" because the extractor
    # writes a "## Cell N" line per cell, which the chunker splits on.
    FileTypeSpec(
        key="ipynb",
        mime_types=("application/x-ipynb+json",),
        extensions=(".ipynb",),
        magic=None,
        surfaces=frozenset({"rest", "mcp"}),
        extractor="ipynb",
        chunking_hint="structured",
        broader_mime_types=("application/json",),
    ),
)


# ---------------------------------------------------------------------------
# Explicitly unsupported formats -- deliberately NOT in FILE_TYPE_REGISTRY,
# but with a real supported replacement, so a caller gets a SPECIFIC,
# actionable rejection instead of the generic "Unsupported file type" allow-
# list dump (#124/#126). "Explicit 400, never accept-then-garble" per both
# issues -- the message names the replacement instead of leaving the caller
# to guess.
#
# This lives beside FILE_TYPE_REGISTRY (not duplicated per-service) after a
# #124/#126 review caught the single-service version of this table causing a
# cross-surface hole: REST's own local copy meant MCP's `upload_document`
# never learned about it, and MCP's content_type default (derived from the
# filename extension when the caller omits content_type) fell through to a
# generic MCP-eligible type for a filename like "report.doc" -- silently
# accepting and indexing the exact format both issues say must be rejected.
# Both `mime_types` AND `extensions` are needed here (unlike most of this
# module, which treats extension as a secondary signal): REST always has a
# declared Content-Type, but MCP's upload_document resolves its content_type
# FROM the filename extension when the caller omits it, so the extension
# itself must be a first-class rejection key, not just a fallback check.
@dataclass(frozen=True)
class ExplicitlyUnsupportedSpec:
    """One deliberately-rejected format: a short key, the MIME type(s) and
    extension(s) that identify it, and the actionable message every surface
    shows instead of the generic allow-list dump."""

    key: str
    mime_types: tuple[str, ...]
    extensions: tuple[str, ...]
    message: str


EXPLICITLY_UNSUPPORTED: tuple[ExplicitlyUnsupportedSpec, ...] = (
    ExplicitlyUnsupportedSpec(
        key="doc",
        mime_types=("application/msword",),
        extensions=(".doc",),
        message="Legacy .doc files are not supported. Convert the file to .docx and re-upload.",
    ),
    ExplicitlyUnsupportedSpec(
        key="msg",
        mime_types=("application/vnd.ms-outlook",),
        extensions=(".msg",),
        message="Outlook .msg files are not supported. Export the message to .eml and re-upload.",
    ),
)


def explicitly_unsupported_message_for_mime(content_type: str) -> str | None:
    """The actionable rejection message for `content_type`, or None if it
    isn't one of the specifically-called-out unsupported formats above.
    Normalized the same way `get_spec_for_mime` normalizes the registry
    (strip Content-Type parameters, lowercase, strip whitespace)."""
    normalized = content_type.split(";", 1)[0].strip().lower()
    for spec in EXPLICITLY_UNSUPPORTED:
        if normalized in spec.mime_types:
            return spec.message
    return None


def explicitly_unsupported_message_for_extension(filename: str) -> str | None:
    """The actionable rejection message for `filename`'s extension, or None.

    Needed on top of the MIME-based lookup above for any surface that can
    resolve a content type FROM the filename when none is declared (MCP's
    upload_document, see the module comment above) -- checking the MIME
    alone misses that path entirely, which is exactly how a `report.doc`
    upload with `content_type` omitted used to slip through as
    ``text/markdown`` (#124/#126 review blocker 3).
    """
    if "." not in filename:
        return None
    extension = "." + filename.rsplit(".", 1)[-1].strip().lower()
    for spec in EXPLICITLY_UNSUPPORTED:
        if extension in spec.extensions:
            return spec.message
    return None


# Files an operating system or Office creates on its own (#162). They hold no
# user content, so uploading one is always an accident. Compared lowercased.
_JUNK_FILENAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_JUNK_FILENAME_PREFIXES = ("._", "~$")


def junk_file_message(filename: str) -> str | None:
    """Why `filename` is refused as an OS junk file (#162), or None.

    Only the last path component is checked, so a folder upload that sends
    relative paths is covered too.
    """
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if name.lower() in _JUNK_FILENAMES or name.startswith(_JUNK_FILENAME_PREFIXES):
        return (
            f"'{name}' is a system or temporary file, not a document, so it was "
            f"not uploaded. Rename it if it holds real content."
        )
    return None


# ---------------------------------------------------------------------------
# Lookups derived from the registry -- REST, MCP, and extraction all call
# these instead of maintaining their own copy.
# ---------------------------------------------------------------------------


def get_spec_for_mime(mime_type: str) -> FileTypeSpec | None:
    """Look up the registry entry whose ``mime_types`` contains `mime_type`.

    Case-insensitive/whitespace-tolerant, and strips any Content-Type
    PARAMETERS (e.g. ``text/plain; charset=utf-8`` -> ``text/plain``) --
    the most common real-world Content-Type variation, routinely emitted by
    browsers and HTTP client libraries, since Content-Type headers are
    entirely client-supplied and inconsistently formatted in the wild.
    """
    normalized = mime_type.split(";", 1)[0].strip().lower()
    for spec in FILE_TYPE_REGISTRY:
        if normalized in spec.mime_types:
            return spec
    return None


def get_spec_for_extension(extension: str) -> FileTypeSpec | None:
    """Look up the registry entry whose ``extensions`` contains `extension`.

    Accepts the extension with or without a leading dot (".md" or "md").
    """
    normalized = extension if extension.startswith(".") else f".{extension}"
    normalized = normalized.strip().lower()
    for spec in FILE_TYPE_REGISTRY:
        if normalized in spec.extensions:
            return spec
    return None


def mime_type_for_extension(spec: FileTypeSpec, extension: str) -> str:
    """The single best, SPECIFIC MIME type `spec` resolves `extension` to
    (#197).

    `mime_types[0]` is "the" canonical MIME type ONLY for a spec describing
    ONE format -- true of every current spec except "code", whose
    `mime_types` pools 22 aliases across 21 distinct languages sharing one
    extractor. Blindly taking index 0 there answered "text/x-python" for
    every code file regardless of its real extension (a Go, Java, or SQL
    file all mislabelled identically -- the exact bug this function exists
    to close). This consults `spec.mime_type_by_extension` (see that field's
    docstring) when present; a spec with no override (`None`) keeps the
    original `mime_types[0]` behaviour unchanged, and an extension present
    in `spec.extensions` but missing from the override map (should not
    happen -- see the "every code extension has an override" test) degrades
    to the same safe fallback rather than raising.

    Args:
        spec: an already-resolved spec, e.g. from `get_spec_for_extension`.
        extension: with or without the leading dot, case-insensitively --
            same tolerance as `get_spec_for_extension`.
    """
    normalized = extension if extension.startswith(".") else f".{extension}"
    normalized = normalized.strip().lower()
    if spec.mime_type_by_extension is not None:
        # A tuple of (extension, mime) pairs, not a dict (see the field's
        # docstring on FileTypeSpec for why) -- a linear scan over it is
        # negligible at this size (currently 21 entries, one spec) and keeps
        # the field itself hashable/immutable, preserving this dataclass's
        # `frozen=True` contract.
        for candidate_extension, mime in spec.mime_type_by_extension:
            if candidate_extension == normalized:
                return mime
    return spec.mime_types[0]


# Content-Type values that carry no real type information -- the "I don't
# know what this is" signal a client sends when it has nothing better, most
# commonly `file.content_type or "application/octet-stream"` fallbacks in
# inh-public-api-svc's own REST route. `get_spec_for_upload` only consults
# the extension for THESE values, never for a specific-but-unrecognized one
# (see that function's docstring for why this distinction is load-bearing).
GENERIC_CONTENT_TYPES = frozenset({"application/octet-stream", ""})


@dataclass(frozen=True)
class UploadResolution:
    """A resolved upload spec, plus HOW it was resolved (#211).

    `get_spec_for_upload` -- kept as a thin wrapper around
    `resolve_upload_spec` below -- collapses this down to just the `spec`
    for its existing callers, since widening ITS return type would have
    forced every current caller (REST/MCP validation, both services' test
    suites) to unpack a richer value they don't need. A caller that DOES
    need to know whether resolution went through the generic/extension
    fallback -- #211's normalize-the-stored-label decision hinges on
    exactly that -- gets it from here instead, where it is a plain fact
    recorded at the point of resolution, rather than re-derived at the call
    site via a fragile, easily-drifting re-implementation of this
    function's own resolution order (e.g. re-checking
    `content_type in GENERIC_CONTENT_TYPES` independently).
    """

    spec: FileTypeSpec

    # True only when `content_type` itself carried no real information (was
    # generic/absent, see `GENERIC_CONTENT_TYPES`), or was a broader label for
    # the extension's own format (#123, see `get_narrower_spec`), and `spec`
    # was recovered from `filename`'s extension instead.
    # False for a direct hit on `content_type` (step 1) -- including a
    # SPECIFIC MIME type that happens to also match a generic-looking
    # filename; only the CONTENT TYPE'S own genericness decides this, never
    # the filename's.
    via_generic_fallback: bool


def get_narrower_spec(content_type: str, filename: str) -> FileTypeSpec | None:
    """The spec named by `filename`'s extension, if `content_type` is only a
    broader label for that same format (#123: `application/json` for a
    `.ipynb`; #191: `text/plain` for a `.eml`). None in every other case."""
    if "." not in filename:
        return None
    spec = get_spec_for_extension(filename.rsplit(".", 1)[-1])
    normalized = content_type.split(";", 1)[0].strip().lower()
    return spec if spec is not None and normalized in spec.broader_mime_types else None


def resolve_upload_spec(content_type: str, filename: str) -> UploadResolution | None:
    """Resolve the spec for an upload, consulting the filename extension as
    a FALLBACK only when `content_type` is generic or absent (#122), and
    report which of those two paths was actually taken.

    This completes the design `FileTypeSpec.extensions` was reserved for at
    #117 ("a fallback classifier for a generic/absent content-type ... not
    yet consulted") rather than working around it: the extension was always
    intended to answer "what is this file" when the declared MIME type
    can't, and this is that consultation, finally wired into the upload
    path. See `get_spec_for_upload` for the plain-`FileTypeSpec` wrapper
    most callers want; use THIS function instead when the caller also needs
    `UploadResolution.via_generic_fallback` (#211: deciding whether a
    generic declared type may be normalized to the resolved spec's specific
    MIME for storage).

    Resolution order:
    0. `content_type` is a broader label for the extension's own format ->
       the extension's spec (#123, see `get_narrower_spec`).
    1. `content_type` maps to a registered spec directly -> that spec wins,
       filename is never even inspected. The common case (a client sending
       an accurate, specific Content-Type) is unaffected by this function
       existing at all.
    2. `content_type` is one of `GENERIC_CONTENT_TYPES` (i.e. genuinely
       carries no information) AND `filename`'s extension is registered ->
       fall back to the extension's spec.
    3. Otherwise -> None, same as `get_spec_for_mime` returning None today.

    SECURITY (#122 review note): step 2 fires ONLY for a generic/absent
    content type, never for a SPECIFIC-but-unrecognized one (e.g.
    "application/x-something-made-up"). Falling back on any unrecognized
    MIME type would turn every unregistered format into an accepted upload
    the moment its filename happened to carry a known extension -- an
    over-broad allowlist widening, not the narrow "octet-stream + a listed
    extension is accepted" contract #122 actually asks for. A client that
    declares a real, WRONG, specific type is still flatly rejected; only a
    client that admits it doesn't know gets the extension consulted.

    Callers that also need to sniff the bytes should pass the returned
    spec into `sniff_content_type`'s `resolved_spec` parameter -- re-deriving
    a spec from `content_type` alone inside that function would fail for
    exactly the generic-content-type case this function exists to resolve.
    """
    narrower_spec = get_narrower_spec(content_type, filename)
    if narrower_spec is not None:
        return UploadResolution(spec=narrower_spec, via_generic_fallback=True)

    spec = get_spec_for_mime(content_type)
    if spec is not None:
        return UploadResolution(spec=spec, via_generic_fallback=False)

    normalized = content_type.split(";", 1)[0].strip().lower()
    if normalized not in GENERIC_CONTENT_TYPES:
        return None

    if "." not in filename:
        return None
    extension = "." + filename.rsplit(".", 1)[-1]
    fallback_spec = get_spec_for_extension(extension)
    if fallback_spec is None:
        return None
    return UploadResolution(spec=fallback_spec, via_generic_fallback=True)


def get_spec_for_upload(content_type: str, filename: str) -> FileTypeSpec | None:
    """Resolve the spec for an upload, consulting the filename extension as
    a FALLBACK only when `content_type` is generic or absent (#122).

    A thin wrapper around `resolve_upload_spec` (see that function for the
    full resolution-order docstring) that keeps this function's original,
    simpler `FileTypeSpec | None` signature for every existing caller that
    only needs "what spec does this upload resolve to", not "and did that
    go through the fallback". Use `resolve_upload_spec` directly for the
    latter.
    """
    resolution = resolve_upload_spec(content_type, filename)
    return resolution.spec if resolution is not None else None


def get_spec_by_key(key: str) -> FileTypeSpec | None:
    """Look up a registry entry by its short `key` (e.g. "pdf")."""
    for spec in FILE_TYPE_REGISTRY:
        if spec.key == key:
            return spec
    return None


def all_mime_types() -> list[str]:
    """Every accepted MIME type across all registered formats.

    Replaces the old hand-maintained ``ALLOWED_MIME_TYPES`` list: REST
    upload validation, the 400 error text, and generated docs all derive
    from this so they cannot disagree about what "supported" means.
    """
    return [mime for spec in FILE_TYPE_REGISTRY for mime in spec.mime_types]


def mcp_mime_types() -> tuple[str, ...]:
    """MIME types the MCP ``upload_document`` tool accepts.

    Replaces the old ``ALLOWED_MIME_TYPES`` ``.startswith("text/")`` guess in
    ``mcp_server/server.py``. That heuristic happened to be correct only
    because every current MCP-eligible type's MIME starts with "text/" --
    the moment a sibling issue adds a text/*-prefixed type that ISN'T
    MCP-safe, or a non-"text/"-prefixed type that IS (e.g. a future
    structured format transported as text), the heuristic silently
    misclassifies it. ``surfaces`` makes the decision an explicit, per-type
    fact in the registry instead of an inferred string property.
    """
    return tuple(
        sorted(
            mime
            for spec in FILE_TYPE_REGISTRY
            if "mcp" in spec.surfaces
            for mime in spec.mime_types
        )
    )


# ---------------------------------------------------------------------------
# Intake-time sniffing -- closes hole #1 from the module docstring
# ---------------------------------------------------------------------------


# Legacy-format hint table (#192) -- MESSAGE TEXT ONLY, never consulted by
# dispatch. #117 deliberately removed per-type if/elif branching from the
# validation/extraction path in favour of one flat `FILE_TYPE_REGISTRY`; a
# legacy MIME type has no entry there on purpose (see the xlsx/pptx specs'
# comments above) and must keep hard-failing exactly like any other
# unregistered type -- that contract is unchanged, only the reason string
# gains a sentence.
#
# This table only answers "does the generic rejection message also deserve
# one bespoke, actionable sentence naming the modern replacement" and is
# consulted from nowhere else. #118/#119 asked for this sentence and it
# never landed.
#
# `legacy_format_hint_for_mime` below is a PUBLIC function, not a private
# helper of `UnknownContentTypeError` alone: REST's `document_intake.py` and
# MCP's `server.py` each build their OWN "unsupported type" message inline
# rather than raising/catching `UnknownContentTypeError` (that class is only
# ever raised internally by `sniff_content_type`, whose docstring notes
# reaching it for a resolvable spec would itself be a contract bug -- it is
# not on either surface's actual unregistered-type rejection path). Per
# #211 (the open cross-surface message-divergence defect), the fix belongs
# in one function BOTH surfaces call into their own message, not only on an
# error class neither surface's rejection path actually raises for this
# case -- see the call sites in those two files. It is still ALSO wired into
# `UnknownContentTypeError` below for the contract-level guarantee (and any
# future/other caller that does raise it) even though today's REST/MCP
# handlers reach their own string first.
#
# Maps a legacy MIME type -> (the legacy format's OWN extension, for the
# "this looks like legacy X" half of the sentence -- there's no registry
# entry to read this back from, since legacy formats are deliberately
# unregistered, so it's spelled out here instead; the `FILE_TYPE_REGISTRY`
# `key` of its modern replacement, for the "convert to Y" half). Adding a
# future legacy sibling (e.g. legacy .doc) is one line here; the
# replacement's MIME/extension text is derived from the registry via
# `get_spec_by_key`/`mime_type_for_extension` below rather than hardcoded a
# second time.
_LEGACY_FORMAT_HINTS: tuple[tuple[str, str, str], ...] = (
    ("application/vnd.ms-excel", ".xls", "xlsx"),
    ("application/vnd.ms-powerpoint", ".ppt", "pptx"),
)


def legacy_format_hint_for_mime(declared_mime: str) -> str | None:
    """One bespoke sentence naming the modern replacement for `declared_mime`
    if it's a known legacy format, else ``None``. Message-only -- see
    `_LEGACY_FORMAT_HINTS`.
    """
    normalized = declared_mime.split(";", 1)[0].strip().lower()
    for legacy_mime, legacy_extension, replacement_key in _LEGACY_FORMAT_HINTS:
        if normalized == legacy_mime:
            replacement_spec = get_spec_by_key(replacement_key)
            if replacement_spec is None:
                return None  # pragma: no cover -- table/registry kept in sync by test
            replacement_extension = replacement_spec.extensions[0]
            replacement_mime = mime_type_for_extension(replacement_spec, replacement_extension)
            return (
                f"This looks like the legacy {legacy_extension} format -- convert to "
                f"{replacement_extension} ({replacement_mime}) and re-upload."
            )
    return None


class UnknownContentTypeError(ValueError):
    """A declared/stored content type has no matching registry entry."""

    def __init__(self, declared_mime: str):
        self.declared_mime = declared_mime
        message = (
            f"Unsupported content type '{declared_mime}'. "
            f"Supported types: {', '.join(all_mime_types())}"
        )
        hint = legacy_format_hint_for_mime(declared_mime)
        if hint is not None:
            message = f"{message} {hint}"
        super().__init__(message)


class ContentTypeMismatchError(ValueError):
    """A file's magic bytes contradict its declared content type."""

    def __init__(self, declared_mime: str, reason: str):
        self.declared_mime = declared_mime
        self.reason = reason
        super().__init__(
            f"File content does not match the declared content type "
            f"'{declared_mime}': {reason}."
        )


# Bounded prefix window magic bytes are searched within, instead of requiring
# an exact match at byte offset 0. PDF is the concrete reason: this repo's
# own pypdf parses PDFs that have a leading blank line, a UTF-8 BOM, or
# leading whitespace before "%PDF-" just fine (scanner/legacy-tool output
# routinely has this shape; the PDF spec itself tolerates junk before the
# header), so a strict startswith() rejected real, already-working uploads.
# 1024 bytes is the conventional tolerance (matches common `file`-style
# magic detectors) -- generous enough for any realistic preamble, small
# enough that an unrelated coincidental match deep in a large file is not a
# realistic concern for the formats registered today.
_SNIFF_WINDOW = 1024


def _contains_signature(content: bytes, magic: bytes, window: int = _SNIFF_WINDOW) -> bool:
    """Whether `magic` appears within the first `window` bytes of `content`
    -- see the module comment above for why this isn't a strict
    ``content.startswith(magic)``. `window` defaults to `_SNIFF_WINDOW` but
    is overridable per-spec via `FileTypeSpec.magic_anchor_window` (#126
    review item 5) for a format whose real files never have anything before
    the signature, where a full 1024-byte substring search risks matching
    ordinary prose instead of an actual file of that format."""
    return magic in content[:window]


def _id3v2_payload_offset(content: bytes) -> int:
    """Byte offset where the MPEG payload begins after an ID3v2 tag, or 0.

    ID3v2 tags commonly embed album art (APIC frames) as PNG or JPEG. The
    cross-format half of ``sniff_content_type`` (check 2) would otherwise
    treat those embedded signatures inside the first ``_SNIFF_WINDOW`` bytes
    as proof the upload is a PNG/JPEG rather than ``audio/mpeg`` -- a false
    reject on ordinary phone/YouTube MP3s.

    This is **not** a blanket "ignore PNG for audio" exception. We only skip
    the metadata region the ID3v2 header declares (10-byte header + synchsafe
    size). Conflicting magic in the audio payload *after* that region is still
    rejected. Files that do not start with ``ID3`` return 0 (unchanged scan).

    Synchsafe size: four bytes at offsets 6..9, each contributing 7 bits
    (MSB must be clear per the ID3v2 spec). Total tag length = 10 + size.
    """
    if len(content) < 10 or content[:3] != b"ID3":
        return 0
    size = (
        (content[6] & 0x7F) << 21
        | (content[7] & 0x7F) << 14
        | (content[8] & 0x7F) << 7
        | (content[9] & 0x7F)
    )
    # Cap at EOF so a corrupt/overstated size cannot invent a negative slice
    # or skip past bytes we do not have.
    return min(10 + size, len(content))


def _spec_magics(spec: FileTypeSpec) -> tuple[bytes, ...]:
    """All magic signatures that identify `spec` (#120).

    Returns ``()`` when the spec has no binary signature (text formats).
    Otherwise returns ``magic`` plus any ``magic_alternates`` -- sniffing
    treats the set as an OR (content matches when ANY signature is found).
    """
    if spec.magic is None:
        return ()
    if not spec.magic_alternates:
        return (spec.magic,)
    return (spec.magic, *spec.magic_alternates)


def _content_matches_spec(content: bytes, spec: FileTypeSpec) -> bool:
    """Whether `content` matches `spec`'s magic signature(s).

    A spec declaring `magic_segments` is matched by those exact offsets (an
    AND); every other spec is matched by the `magic`/`magic_alternates` OR
    within its anchor window. The branch is on the spec's declared DATA, not
    on `spec.key`: a rule keyed to a format name lives only in this function,
    so `spec.magic` stops describing what the sniff actually accepts and any
    caller that builds bytes from the registry (or any doc generated from it)
    silently goes stale.
    """
    if spec.magic_segments:
        # Slice comparison subsumes the length check: a truncated file yields
        # a short slice, which cannot equal the full signature.
        return all(content[at : at + len(sig)] == sig for at, sig in spec.magic_segments)
    magics = _spec_magics(spec)
    if not magics:
        return False
    window = spec.magic_anchor_window if spec.magic_anchor_window is not None else _SNIFF_WINDOW
    return any(_contains_signature(content, magic, window) for magic in magics)


def _magic_families_overlap(a: bytes, b: bytes) -> bool:
    """Whether two magic signatures belong to the same underlying container
    format (#117 structural fix -- see the `docx` registry entry's comment).

    OOXML formats (docx/xlsx/pptx) and plain ZIP all share the identical
    4-byte ZIP local-file-header signature ``PK\\x03\\x04`` -- a 4-byte
    prefix cannot distinguish "this zip is a .docx" from "this zip is a
    .xlsx" without inspecting the archive's internal ``[Content_Types].xml``,
    which this lightweight, dependency-free sniff deliberately does not do.
    One signature being a PREFIX of the other (equal, in the current
    registry, but checked both ways for any future format whose signature
    happens to extend another's) means "same family, cannot disambiguate at
    this level" -- and the correct response to "cannot disambiguate" is to
    ALLOW both, not reject both. Rejecting would mean the moment a second
    OOXML-family format (#118 XLSX) is registered, EVERY upload of the
    FIRST one (docx) starts failing too -- the exact structural bug a
    sibling-format issue must not be able to introduce.
    """
    return a.startswith(b) or b.startswith(a)


def _specs_share_magic_family(a: FileTypeSpec, b: FileTypeSpec) -> bool:
    """Whether any magic of `a` overlaps any magic of `b` (#120).

    Extends `_magic_families_overlap` across ``magic_alternates`` so a
    multi-signature format (TIFF LE/BE) still participates correctly in the
    shared-family allow path used by the OOXML/ZIP group.
    """
    for magic_a in _spec_magics(a):
        for magic_b in _spec_magics(b):
            if _magic_families_overlap(magic_a, magic_b):
                return True
    return False


# Bounded prefix inspected by the text-content check (#194), and the share of
# control bytes in it above which a "text" upload is treated as binary.
_TEXT_SNIFF_PREFIX = 8192
_TEXT_MAX_CONTROL_RATIO = 0.10
# Control bytes that legitimately occur in text: BS, TAB, LF, FF, CR, ESC.
_TEXT_OK_CONTROLS = frozenset(b"\b\t\n\f\r\x1b")


def _is_text_family(spec: FileTypeSpec) -> bool:
    """Signature-less formats whose bytes must be text (everything but audio)."""
    return spec.magic is None and spec.chunking_hint != "media" and spec.extractor != "audio_asr"


def _wide_text_codec(head: bytes) -> str | None:
    """Name the UTF-16/32 codec `head` looks like (BOM or alternating NULs)."""
    # UTF-32 LE BOM starts with the UTF-16 LE BOM, so test it first.
    if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if b"\x00" not in head:
        return None
    # BOM-less: ASCII-range text has NULs in a fixed share of byte positions.
    for width, codec_le, codec_be in ((4, "utf-32-le", "utf-32-be"), (2, "utf-16-le", "utf-16-be")):
        usable = len(head) - len(head) % width
        if usable < width * 2:
            continue
        ratios = [head[i:usable:width].count(0) / (usable // width) for i in range(width)]
        low = [i for i, r in enumerate(ratios) if r < 0.1]
        if len(low) == 1 and all(r > 0.5 for i, r in enumerate(ratios) if i != low[0]):
            return codec_le if low[0] == 0 else codec_be
    return None


def _looks_like_text(content: bytes, *, is_json: bool = False) -> bool:
    """Heuristic: is the bounded prefix plausibly text? (#194)

    Rejects NUL bytes and a high share of control bytes -- what unregistered
    binary (executables, archives, databases) looks like. UTF-16/32 (BOM or
    BOM-less) legitimately contains NULs, so it is strictly decoded first and
    the control ratio is applied to the decoded text; a wide BOM alone does
    not exempt arbitrary bytes. Legacy 8-bit encodings pass: bytes >= 0x80
    are not counted.
    """
    head = content[:_TEXT_SNIFF_PREFIX]
    if not head:
        return True
    codec = _wide_text_codec(head)
    if is_json:
        # RFC 4627 s.3: JSON encoding is fixed by the NUL pattern of the first
        # four bytes, which also covers short or non-ASCII BOM-less UTF-16/32.
        detected = json.detect_encoding(head[:4])
        codec = detected if detected.startswith(("utf-16", "utf-32")) else None
    if codec is not None:
        try:
            # Tolerate a code unit cut by the 8 KiB boundary only when the
            # prefix truncates the input; whole content must decode fully.
            truncated = len(content) > _TEXT_SNIFF_PREFIX
            text = codecs.getincrementaldecoder(codec)("strict").decode(head, final=not truncated)
        except UnicodeDecodeError:
            return False
        if not text:
            return True
        bad = sum(1 for c in text if (c < " " and c not in "\b\t\n\f\r\x1b") or c == "\x7f")
        return bad / len(text) <= _TEXT_MAX_CONTROL_RATIO
    if b"\x00" in head:
        return False
    bad = sum(1 for b in head if (b < 0x20 and b not in _TEXT_OK_CONTROLS) or b == 0x7F)
    return bad / len(head) <= _TEXT_MAX_CONTROL_RATIO


def sniff_content_type(
    content: bytes, declared_mime: str, *, resolved_spec: FileTypeSpec | None = None
) -> FileTypeSpec:
    """Validate that `content`'s magic bytes agree with `declared_mime` (#117).

    MIME type is entirely client-supplied and, before this function existed,
    was never checked against the actual bytes -- a mislabeled binary (e.g.
    PNG bytes declared as ``text/plain``) passed validation and was garbled
    downstream instead of rejected. Two checks, run in both directions so
    either a wrong "this IS a real binary format" claim or a wrong "this is
    just text" claim gets caught:

    1. `declared_mime` maps to a spec with a known signature -> `content`
       MUST contain it within the first `_SNIFF_WINDOW` bytes (catches
       "declared PDF, isn't actually PDF").
    2. `content`'s bytes match a DIFFERENT spec's signature than the
       declared one -> still a mismatch (catches "PNG bytes declared as
       text/plain", where text/plain has no signature of its own for
       check 1 to fail on) -- UNLESS the two signatures belong to the same
       container family (see `_magic_families_overlap`), in which case
       neither can be disambiguated at this level and both are allowed.

    Formats with no magic signature (every current text/* format) skip
    check 1 -- there is nothing to compare against -- but remain subject to
    check 2, so a binary file mislabeled as text is still caught. Text-family
    formats additionally get check 3 (#194): the first 8 KiB must not contain
    NUL bytes or a high share of control bytes (BOM-marked UTF-16/32 exempt),
    which catches unregistered binary that matches no signature.

    For ``audio/mpeg`` (mp3), check 2 scans only the post-ID3v2 payload when
    the file begins with an ``ID3`` tag -- see ``_id3v2_payload_offset``.
    Embedded APIC album art must not count as a conflicting outer type.

    Returns the resolved ``FileTypeSpec`` for `declared_mime` on success.

    Args:
        resolved_spec: pass this when the caller already resolved a spec via
            `get_spec_for_upload` (#122) instead of a plain
            `get_spec_for_mime` lookup -- e.g. an ``application/octet-stream``
            upload that resolved through the filename-extension fallback.
            Re-deriving from `declared_mime` alone inside this function
            would fail for exactly that case (a generic content type has no
            direct registry entry by construction), so the already-resolved
            spec is threaded through rather than recomputed. When omitted,
            behavior is unchanged: `declared_mime` is looked up directly.

    Raises:
        UnknownContentTypeError: `declared_mime` has no registry entry (and
            no `resolved_spec` was supplied).
        ContentTypeMismatchError: the bytes contradict `declared_mime`.
    """
    spec = resolved_spec if resolved_spec is not None else get_spec_for_mime(declared_mime)
    if spec is None:
        raise UnknownContentTypeError(declared_mime)

    # The window a given spec's OWN signature is searched within is a
    # property of THAT spec (`magic_anchor_window`), not of the sniff call
    # site -- whether junk may legitimately precede the signature depends on
    # the format itself (PDF: yes: RTF: no, see the field's docstring).
    # #120: a spec may have multiple equivalent signatures (TIFF LE/BE);
    # matching ANY of them satisfies check 1.
    if spec.magic is not None and not _content_matches_spec(content, spec):
        raise ContentTypeMismatchError(
            declared_mime,
            f"expected the '{spec.key}' file signature but the bytes did not match it",
        )

    # For mp3, exclude the ID3v2 tag from check 2 so embedded APIC album art
    # (PNG/JPEG) is not mistaken for a conflicting outer file type. Other
    # formats keep scanning the raw prefix unchanged.
    cross_scan = content
    if spec.key == "mp3":
        cross_scan = content[_id3v2_payload_offset(content) :]

    for other in FILE_TYPE_REGISTRY:
        if other.magic is None or other.key == spec.key:
            continue
        if _specs_share_magic_family(spec, other):
            continue
        if _content_matches_spec(cross_scan, other):
            raise ContentTypeMismatchError(
                declared_mime,
                f"the bytes match the '{other.key}' file signature instead",
            )

    # Check 3 (#194): no registered signature matched, but a text format must
    # still look like text -- otherwise unregistered binary passes via the
    # extension fallback.
    # EML is a MIME container: binary-CTE attachments may carry NULs.
    if (
        _is_text_family(spec)
        and spec.key != "eml"
        and not _looks_like_text(content, is_json=spec.key in ("json", "ipynb"))
    ):
        raise ContentTypeMismatchError(
            declared_mime,
            "the bytes contain binary data (NUL or control characters) but a text format was declared",
        )

    return spec


class ExtensionMismatchError(ValueError):
    """A filename's extension belongs to a DIFFERENT registered type than
    the one resolved from the declared content type."""

    def __init__(self, filename: str, declared_key: str, extension_key: str):
        self.filename = filename
        self.declared_key = declared_key
        self.extension_key = extension_key
        super().__init__(
            f"Filename '{filename}' has an extension registered to type "
            f"'{extension_key}', which does not match the declared content "
            f"type (resolved to '{declared_key}')."
        )


def check_extension_consistency(filename: str, declared_spec: FileTypeSpec) -> None:
    """Cross-check a filename's extension against the DECLARED type (#117).

    Three independent signals describe an upload: the declared content type,
    the filename's extension, and the actual bytes. `sniff_content_type`
    checks bytes against the declared type; this checks the filename against
    the declared type -- but ONLY when the extension resolves to a BINARY
    format (``magic is not None``). A binary-format extension (``.pdf``,
    ``.docx``, ``.png``, ...) claiming a different declared type than that
    IS a real, actionable contradiction. A text-format extension does not
    get the same treatment, because MIME type for plain text is inherently
    ambiguous: ``text/plain`` is a truthful, IANA-valid Content-Type for a
    Markdown, CSV, or HTML file too (``text/markdown`` was only registered
    in 2016; plenty of HTTP clients and OS mime databases still default any
    text file to ``text/plain``), so ``README.md`` declared ``text/plain``,
    ``data.csv`` declared ``text/plain``, ``page.html`` declared
    ``text/plain``, and ``notes.txt`` declared ``text/markdown`` are all
    correctly-labeled uploads that worked before #117 and must keep working.
    Rejecting those combinations bought nothing (three of the four dispatch
    to the identical ``"text_passthrough"`` extractor regardless of which
    was declared) and broke working callers.

    Deliberately permissive when the extension is NOT one this registry
    recognizes at all (e.g. ``.log``, ``.rst`` -- formats the registry doesn't cover
    yet, or no extension at all, e.g. the REST route's ``"unnamed"``
    fallback): content type remains the authoritative signal, and an
    unrecognized extension is not evidence of anything.

    Raises:
        ExtensionMismatchError: the filename has a BINARY-format extension
            registered to a different type than `declared_spec`.
    """
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if not extension:
        return

    extension_spec = get_spec_for_extension(extension)
    if (
        extension_spec is None
        or extension_spec.magic is None
        # RTF has a `magic` (needed for the binary-mislabel sniff above) but
        # is genuinely ASCII text, not a binary container -- exempted here
        # the same way .txt/.md/.csv/.html are, via `extension_check_exempt`
        # rather than `magic is None`, since it still needs real sniffing
        # (#126 review item 6).
        or extension_spec.extension_check_exempt
    ):
        return
    if extension_spec.key == declared_spec.key:
        return

    raise ExtensionMismatchError(filename, declared_spec.key, extension_spec.key)


# ---------------------------------------------------------------------------
# Docs generation -- closes the "docs can drift from code" defect (#117)
# ---------------------------------------------------------------------------


def render_markdown_table() -> str:
    """Render the supported-file-types table straight from the registry.

    ``docs/reference/file-types.md`` embeds this exact string between
    generated-content markers. ``scripts/generate_supported_formats.py``
    regenerates it; ``test_docs_sync.py`` (inh-public-api-svc) fails CI the
    moment the checked-in table and this function disagree -- the docs/code
    drift #117 exists to prevent, made unable to happen silently.
    """
    header = (
        "| Type | Extension(s) | MIME type(s) | Surfaces | Chunking hint | Extra required |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
    )
    rows = []
    for spec in FILE_TYPE_REGISTRY:
        exts = ", ".join(f"`{e}`" for e in spec.extensions)
        mimes = ", ".join(f"`{m}`" for m in spec.mime_types)
        # Stable "rest" / "rest + mcp" rendering regardless of frozenset order.
        surfaces = " + ".join(s for s in ("rest", "mcp") if s in spec.surfaces)
        extra = f"`{spec.optional_extra}`" if spec.optional_extra else "—"
        rows.append(
            f"| {spec.key} | {exts} | {mimes} | {surfaces} | {spec.chunking_hint} | {extra} |"
        )
    return header + "\n".join(rows) + "\n"
