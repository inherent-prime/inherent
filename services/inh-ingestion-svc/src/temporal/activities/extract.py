"""Text extraction activity for converting document content to plain text.

Fetches file content directly from storage (instead of receiving bytes
via gRPC) and writes extracted text to the staging table.

Extraction dispatch (#117)
---------------------------
Which function handles a content type used to be an if/elif chain here,
duplicating the allow-list REST/MCP validation maintained independently in
``inh-public-api-svc``. Dispatch is now driven by the shared
``inh_contracts.FILE_TYPE_REGISTRY`` (the same registry REST/MCP validate
against): ``_resolve_extractor`` looks up the registry entry for a content
type and then the function wired for it in ``EXTRACTORS`` below. Two
failure modes are explicit and tested (see ``test_temporal_activities.py::
TestFileTypeRegistryDispatch``), never a silent lossy decode:

- No registry entry for the content type at all -> the document fails with
  a message naming the type and the supported set.
- A registry entry exists but its ``extractor`` key has no function in
  ``EXTRACTORS`` -- a wiring bug (a sibling format issue added a
  ``FileTypeSpec`` without its extractor) -- fails with a message that says
  so, instead of a bare ``KeyError`` crashing the Temporal worker.
"""

import asyncio
import contextvars
import datetime
import email
import io
import math
import re
import threading
import time
import zipfile
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from email import policy
from typing import Any, NamedTuple
from urllib.parse import unquote

import charset_normalizer

# EPUB container.xml / content.opf and ODT content.xml come from a
# customer-uploaded archive, so they are parsed with defusedxml (rejects
# entity-expansion / quadratic-blowup bombs) rather than stdlib ElementTree
# (#247). defusedxml raises DefusedXmlException (not ParseError) on a bomb, so
# the call sites catch both.
import defusedxml.ElementTree
import structlog
from defusedxml.common import DefusedXmlException
from inh_contracts.file_types import all_mime_types, get_spec_for_upload
from temporalio import activity
from temporalio.exceptions import ApplicationError

from src.temporal.activities.notebook import extract_notebook_text
from src.temporal.lineage import track_event
from src.temporal.models import ExtractTextInput, ExtractTextOutput

logger = structlog.get_logger(__name__)


class ExtractedDocument(NamedTuple):
    """What an extractor returns when it has facts to record besides text.

    ``metadata`` is merged into the document's ``metadata`` JSONB (#191). Use
    it for anything that describes the file but is not its content, so it can
    never be searched or quoted as if the document said it.
    """

    text: str
    metadata: dict[str, Any]


@activity.defn
async def extract_text(input: ExtractTextInput) -> ExtractTextOutput:
    """Extract text from document content based on content type.

    Which formats are supported, and which function handles each, is defined
    once in ``inh_contracts.FILE_TYPE_REGISTRY`` (#117) -- see the module
    docstring above and ``docs/reference/file-types.md`` for the current
    list, rather than duplicated here where it would drift.

    The activity fetches file content from storage itself (avoiding the
    4MB gRPC limit) and writes extracted text to the staging table.

    Args:
        input: Contains storage refs, content type, filename, and workflow_run_id

    Returns:
        ExtractTextOutput with text_length (text itself is in staging)
    """
    async with track_event(
        workflow_run_id=input.workflow_run_id,
        document_id=input.document_id or "",
        workspace_id=input.workspace_id,
        event_type="text_extracted",
    ):
        return await _extract_text_inner(input)


def _read_content_from_storage(storage_service: Any, input: ExtractTextInput) -> Any:
    """Blocking storage read for ``extract_text``; run it off the event loop (#429)."""
    if input.storage_backend == "local":
        return storage_service.read_file(
            path=input.storage_path,
            backend="local",
            bucket=input.storage_bucket,
        )
    elif input.storage_backend == "gcs":
        return storage_service.read_file(
            path=input.storage_path,
            backend="gcs",
            bucket=input.storage_bucket,
        )
    elif input.storage_backend == "s3":
        return storage_service.read_file(
            path=input.storage_path,
            backend="s3",
            bucket=input.storage_bucket,
        )
    elif input.storage_backend == "azure":
        # #214: same gate as fetch.py's azure branch -- keep both in sync.
        # This activity runs AFTER fetch_document in the workflow, but must
        # not assume fetch_document's own gate already ran (activities are
        # independently retryable/replayable and must each be safe to call
        # on their own; see docs/developer/learnings.md on trusting an
        # earlier step's check instead of re-checking at the point of use).
        from src.config.settings import get_settings

        if not get_settings().allow_url_based_ingestion:
            raise RuntimeError(
                "Storage backend 'azure' (direct URL fetch) is disabled "
                "(ALLOW_URL_BASED_INGESTION is not set) -- see #214"
            )
        if input.storage_url:
            return storage_service.read_file_from_url(input.storage_url)
        else:
            raise RuntimeError(f"Storage backend '{input.storage_backend}' requires storage_url")
    else:
        raise RuntimeError(f"Unknown storage backend: {input.storage_backend}")


async def _extract_text_inner(input: ExtractTextInput) -> ExtractTextOutput:
    """Inner implementation for text extraction (wrapped by lineage tracking)."""
    from src.temporal.shared_services import get_staging_service, get_storage_service

    # Fetch file content from storage. The read is blocking, so it runs off the
    # event loop; for audio (2-minute heartbeat_timeout) the activity also
    # heartbeats while a slow download runs (#429).
    storage_service = get_storage_service()
    if _is_audio_asr(input):
        content = await _run_blocking_with_heartbeat(
            _read_content_from_storage, storage_service, input
        )
    else:
        content = await asyncio.to_thread(_read_content_from_storage, storage_service, input)

    if content is None:
        raise RuntimeError("Failed to fetch document content from storage")

    content_type = input.content_type.lower()
    filename = input.original_filename.lower()

    logger.info(
        "Extracting text",
        content_type=content_type,
        filename=filename,
        content_size=len(content),
    )

    # Dispatch via the shared FILE_TYPE_REGISTRY (#117) -- see the module
    # docstring. `_resolve_extractor` raises a specific, actionable
    # RuntimeError for either "no registry entry" or "registry entry with no
    # wired extractor"; there is deliberately no catch-all decode-as-text
    # fallback anymore -- an unrecognized type must fail the document, never
    # silently produce garbled chunks. `original_filename` is passed through
    # so a generic/absent content type (e.g. "application/octet-stream")
    # persisted by the #122 upload-time extension fallback resolves the same
    # way here that it did at intake -- see `_resolve_extractor`.
    extractor = _resolve_extractor(content_type, input.original_filename)
    # Extractors are synchronous and CPU-bound; running one on the event loop
    # stalls health checks and every other activity (#128).
    if extractor is EXTRACTORS["audio_asr"]:
        extracted = await _run_asr_with_heartbeat(extractor, content, input.original_filename)
    else:
        extracted = await asyncio.to_thread(extractor, content, input.original_filename)
    text, metadata = extracted if isinstance(extracted, ExtractedDocument) else (extracted, None)

    # Run data quality checks on extracted text
    from src.services.quality import DataQualityService

    quality = DataQualityService()
    quality_results = quality.check_extracted_text(text, input.original_filename)
    quality.log_results(quality_results, document_id="extract:" + input.workflow_run_id)
    if quality.has_critical_failure(quality_results):
        raise RuntimeError(
            f"Text quality check failed for {input.original_filename}: empty extraction"
        )

    # Strip NUL (0x00) bytes before staging (issue #84). Postgres text/varchar
    # columns cannot store the NUL byte at all -- the driver raises before the
    # query reaches the server -- so an unsanitized value fails the staging
    # write permanently. Some documents (e.g. PDFs pypdf decodes imperfectly)
    # produce embedded NUL bytes. We strip *after* the quality check so its
    # `no_binary_content` diagnostic still sees the raw signal, and before the
    # empty-text guard so a text made up entirely of NUL bytes is caught below.
    if "\x00" in text:
        null_count = text.count("\x00")
        text = text.replace("\x00", "")
        logger.warning(
            "Stripped NUL bytes from extracted text before staging",
            filename=input.original_filename,
            null_bytes_removed=null_count,
        )

    if not text.strip():
        raise RuntimeError(
            f"Text extraction produced empty result for {filename} "
            f"(content_type={content_type}, size={len(content)} bytes)"
        )

    logger.info(
        "Text extracted successfully",
        content_type=content_type,
        text_length=len(text),
    )

    # Write extracted text to staging
    staging = get_staging_service()
    staging.write_text(input.workflow_run_id, text)

    return ExtractTextOutput(text_length=len(text), metadata=metadata)


def _decode_text(content: bytes) -> str:
    """Decode raw bytes to text without ever silently dropping bytes (#117).

    1. Try strict UTF-8 first: the overwhelming common case for uploaded
       text/markdown/csv/html content, and the only decoding that's provably
       correct when it succeeds -- it also handles content with embedded NUL
       bytes exactly right (needed for the #84 NUL-stripping step above),
       where encoding-detection heuristics on short/ambiguous input can
       misfire (see ``test_temporal_activities.py::TestDecodeText``).
    2. If the bytes are NOT valid UTF-8, use charset-normalizer to detect the
       actual encoding (Windows-1252, UTF-16, ...) and decode with it. This
       replaces the previous ``content.decode("utf-8", errors="ignore")``,
       which silently DELETED every byte that wasn't valid UTF-8 -- data loss
       with no signal, not even a log line.
    3. If detection can't confidently identify an encoding either, fall back
       to UTF-8 with replacement characters (a visible mojibake marker)
       rather than silently vanishing the byte.
    """
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass

    best = charset_normalizer.from_bytes(content).best()
    if best is not None:
        return str(best)
    return content.decode("utf-8", errors="replace")


def _extract_json_text(content: bytes) -> str:
    """Parse JSON and pretty-print it as extractable text.

    ``json.loads`` accepts bytes directly (auto-detecting UTF-8/16/32 via any
    BOM present, per the JSON spec), so this needs no separate decode step.

    Raises:
        ApplicationError (non_retryable=True): `content` is not valid JSON
            (malformed syntax, or not JSON at all -- e.g. a mislabeled
            upload reaching this extractor). Deterministic given fixed
            `content` bytes -- retrying cannot change the outcome (#195,
            same reasoning as the XLSX/PPTX/DOCX/PDF open failures in this
            module), so this is non-retryable rather than burning
            Temporal's default 3-attempt retry budget on a guaranteed-repeat
            failure. `json.JSONDecodeError`'s own message is already clean
            (no heap addresses, unlike python-docx's -- see
            `_extract_docx_text`), so it is safe to include directly.
    """
    import json

    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise ApplicationError(
            f"JSON extraction failed: could not parse the document ({e}). "
            f"The file may be corrupt, truncated, or not actually JSON "
            f"despite its declared type.",
            type="JsonParseFailed",
            non_retryable=True,
        ) from e
    return json.dumps(data, indent=2)


# Extraction dispatch table (#117): one entry per FileTypeSpec.extractor key
# in inh_contracts.FILE_TYPE_REGISTRY. An extractor returns the text, or an
# ExtractedDocument when it also has metadata to record. Adding a sibling format (#118 XLSX,
# #119 PPTX, ...) means adding ONE FileTypeSpec entry (services/inh-contracts)
# and ONE function + entry here -- `test_every_registry_extractor_key_is_wired`
# fails CI if the two ever disagree. Every extractor has the uniform
# ``(content: bytes, filename: str) -> str`` signature `_resolve_extractor`
# dispatches through, even where a given extractor ignores `filename` --
# lambdas adapt the helpers below that predate this table and only take
# `content`, so their own signatures/tests (and imports elsewhere) stay
# untouched. Lambdas also defer name lookup to call time, so this table can
# sit above the helper functions it references without a definition-order
# NameError at import.
EXTRACTORS: dict[str, Callable[[bytes, str], str | ExtractedDocument]] = {
    "text_passthrough": lambda content, filename: _decode_text(content),
    "json_pretty": lambda content, filename: _extract_json_text(content),
    "html": lambda content, filename: _extract_html_text(content),
    "pdf": lambda content, filename: _extract_pdf_text(content),
    "docx": lambda content, filename: _extract_docx_text(content, filename),
    "xlsx": lambda content, filename: _extract_xlsx_text(content, filename),
    "pptx": lambda content, filename: _extract_pptx_text(content, filename),
    "image_ocr": lambda content, filename: _extract_image_text(content, filename),
    # Long-tail formats (#124/#125/#126).
    "eml": lambda content, filename: _extract_eml_text(content, filename),
    "epub": lambda content, filename: _extract_epub_text(content, filename),
    "rtf": lambda content, filename: _extract_rtf_text(content, filename),
    "odt": lambda content, filename: _extract_odt_text(content, filename),
    # #121: XML shares HTML's tag-stripping path -- see `_extract_xml_text`
    # for why `html.parser` (not an XML/DTD-aware parser) is the deliberate,
    # XXE-safe choice.
    "xml": lambda content, filename: _extract_xml_text(content),
    # #127: SRT and WebVTT share one cue parser (see `_extract_subtitle_text`).
    "srt": lambda content, filename: _extract_subtitle_text(content, filename),
    "vtt": lambda content, filename: _extract_subtitle_text(content, filename),
    # #128: mp3/wav/m4a share one ASR extractor (optional `asr` extra;
    # missing faster-whisper → placeholder, same shape as OCR; #428: an
    # installed-but-failing ASR fails the document instead).
    "audio_asr": lambda content, filename: _extract_audio_text(content, filename),
    "ipynb": lambda content, filename: extract_notebook_text(content),  # #123
}


def _resolve_extractor(
    content_type: str, filename: str = ""
) -> Callable[[bytes, str], str | ExtractedDocument]:
    """Resolve the extractor function for `content_type`, or fail loudly.

    Two distinct, explicit failure modes -- both DETERMINISTIC (the same
    `content_type` will fail identically on every retry, since neither is a
    transient dependency/network condition), so both raise a non-retryable
    ``ApplicationError`` instead of a bare ``RuntimeError``: Temporal fails
    the activity after the FIRST attempt rather than burning the workflow's
    full retry budget (multiple attempts with backoff) on a bug retrying
    cannot fix (#117 review item 13) -- cheaper and faster to reach the same
    terminal `failed` document status. Contrast with the storage read
    failures in `_extract_text_inner` (genuinely transient -- a retry can
    plausibly succeed once the dependency recovers), which deliberately keep
    the default retry policy. A missing extraction library is NOT one of
    those: every such case in this module (pypdf/PyPDF2, python-docx,
    openpyxl, python-pptx) is deterministic per worker/image -- retrying the
    same build can never install a package -- and is itself a non-retryable
    ``ApplicationError`` (``MissingExtractionDependency``), same reasoning as
    here (#195 closed the last gap, PDF's own missing-library case).

    1. No FILE_TYPE_REGISTRY entry for this content type at all -- an
       unsupported or unrecognized upload reaching extraction. `filename` is
       consulted as a fallback for a generic/absent content type (e.g.
       "application/octet-stream") via ``get_spec_for_upload`` (#122) -- the
       SAME resolution `inh-public-api-svc`'s intake validation already
       applied, so a document accepted at upload through that fallback does
       not permanently fail here for the same reason it would have been
       rejected there. Defaults to "" (no fallback) so every pre-#122 call
       site -- including this module's own non-generic content types --
       behaves exactly as before.
    2. A registry entry exists but its ``extractor`` key has no function
       wired into EXTRACTORS -- a wiring bug (a sibling format issue added a
       FileTypeSpec without its extractor), not a bad upload, but it must
       still fail the document with an actionable message instead of a bare
       KeyError crashing the Temporal worker.
    """
    spec = get_spec_for_upload(content_type, filename)
    if spec is None:
        raise ApplicationError(
            f"No extractor registered for content type '{content_type}'. "
            f"Supported types: {', '.join(all_mime_types())}",
            type="UnregisteredContentType",
            non_retryable=True,
        )

    extractor = EXTRACTORS.get(spec.extractor)
    if extractor is None:
        raise ApplicationError(
            f"Registry entry '{spec.key}' ({content_type}) names extractor "
            f"'{spec.extractor}', which has no function wired in EXTRACTORS. "
            f"This is a wiring bug: add EXTRACTORS['{spec.extractor}'] in "
            f"src/temporal/activities/extract.py.",
            type="ExtractorWiringBug",
            non_retryable=True,
        )
    return extractor


# Rejoins a word split across a line-wrap hyphen (#389: "normalise
# hyphenation ... conservatively"), e.g. "informa-\ntion" -> "information".
# Deliberately narrow: both the character before the hyphen and the one
# after the following newline must be lowercase LETTERS -- this is what
# makes it "conservative" rather than a blanket dehyphenator:
# - A numbered-section marker like "1.1" or "(a)" never matches (digits and
#   punctuation aren't `[a-z]`), so #389's whole point -- keeping numbered
#   heading lines legible and intact -- is never touched by this.
# - An UPPERCASE word (an acronym, a defined term like "Force-Majeure"
#   written in title case) is also left alone, since a genuine wrap-artifact
#   hyphen in body prose is overwhelmingly lowercase-lowercase.
# The accepted tradeoff, stated plainly: a genuine compound word that
# happens to line-wrap right at its hyphen (e.g. "well-\nbeing") loses its
# hyphen too ("wellbeing") -- indistinguishable from a wrap artifact without
# a dictionary, and pypdf gives no other signal to tell the two apart.
_PDF_HYPHEN_LINEBREAK_RE = re.compile(r"(?<=[a-z])-\n(?=[a-z])")


def _normalize_pdf_page_text(text: str) -> str:
    """Conservatively clean up one page's raw `extract_text()` output
    (#389), without ever touching the LINE STRUCTURE pypdf already produced
    -- newlines are exactly what keeps a numbered heading ("1.1 The Seller
    shall...") on its own line rather than run together with the paragraph
    before or after it, so this only:

    1. Rejoins line-wrap-hyphenated words (`_PDF_HYPHEN_LINEBREAK_RE`).
    2. Collapses runs of horizontal whitespace (spaces/tabs -- never `\\n`)
       within a line, and strips trailing whitespace from each line -- pypdf
       can emit multiple spaces where a PDF's content stream used explicit
       positioning (`Tz`/`TJ` kerning arrays) instead of a literal space
       character.
    """
    text = _PDF_HYPHEN_LINEBREAK_RE.sub("", text)
    lines = [re.sub(r"[ \t]+", " ", line).rstrip() for line in text.split("\n")]
    return "\n".join(lines)


def _extract_pdf_text(content: bytes) -> str:
    """Extract text from PDF content, preserving per-page line structure so
    numbered heading lines (e.g. "1.1 The Seller shall...") stay on their
    own line rather than running together with adjacent text (#389).
    pypdf's own `extract_text()` already reconstructs line breaks from each
    page's text-positioning operators (verified against hand-built PDFs with
    both generous and tight line leading) -- #389's contribution is
    `_normalize_pdf_page_text`'s conservative hyphenation/whitespace cleanup
    layered on top, never a change to pypdf's own line-break placement.

    Deterministic given fixed `content` bytes -- retrying cannot change the
    outcome, so both failure modes below raise a non-retryable
    ``ApplicationError`` instead of a bare exception (#195, same reasoning
    already applied to XLSX/PPTX/DOCX in this module -- see
    `_extract_xlsx_text`/`_extract_pptx_text`/`_extract_docx_text`). Before
    this fix, `pypdf.PdfReader(...)` was completely unwrapped: a corrupt/
    truncated/password-protected PDF raised pypdf's raw exception type
    (``PdfReadError``, ``PdfStreamError``, ...) directly, and Temporal's
    default 3-attempt RetryPolicy retried it 3x before giving up on an
    outcome already known at attempt 1 -- verified empirically that all
    three of those shapes fail at `PdfReader()` CONSTRUCTION (pypdf parses
    the xref table/trailer eagerly), not later during page access.

    The try/except is scoped to ONLY the `PdfReader()` construction call --
    matching `_extract_xlsx_text`'s `load_workbook()` precedent exactly
    (that function's row-iteration loop is likewise NOT wrapped in a broad
    except; only its explicit cap checks raise). The page-iteration loop
    below is deliberately left UNWRAPPED (review follow-up: an earlier
    version of this fix wrapped the whole loop, which would have turned a
    `MemoryError` from a large/pathological PDF into `non_retryable=True` --
    permanently dead-lettering a load-dependent failure a retry, possibly on
    a less-contended worker, could plausibly resolve, instead of the
    transient failure it actually is). The tradeoff this accepts: a
    corruption localized to one page's content stream (structurally valid
    xref/trailer, broken per-page data) that pypdf only discovers lazily
    during `.pages`/`extract_text()` retries 3x under the default policy
    rather than failing once -- same accepted tradeoff XLSX/PPTX already
    make for their own row/shape iteration.

    Raises:
        ApplicationError (non_retryable=True): neither pypdf nor PyPDF2 is
            installed (deterministic per worker/image -- retrying the same
            build can never succeed), or pypdf can't construct a `PdfReader`
            from `content` at all (corrupt/truncated bytes, password-
            protected file, or a different binary format entirely reaching
            this extractor despite its declared PDF type). One clear,
            actionable message either way -- never a bare pypdf exception
            type leaking into the document's ``error_message`` / dead-letter
            row.
    """
    try:
        import pypdf
    except ImportError:
        try:
            import PyPDF2 as pypdf  # type: ignore[no-redef]  # noqa: N813
        except ImportError:
            raise ApplicationError(
                "PDF extraction libraries not available (pypdf or PyPDF2)",
                type="MissingExtractionDependency",
                non_retryable=True,
            )

    try:
        reader = pypdf.PdfReader(io.BytesIO(content))
    except MemoryError:
        # A load-dependent condition, not a property of the bytes -- must
        # stay retryable (see the docstring above). pypdf's own read path
        # can allocate heavily while parsing a pathological xref/object
        # stream; this must never be reclassified as non_retryable.
        raise
    except Exception as e:
        # Covers corrupt/truncated PDFs (pypdf.errors.PdfReadError,
        # PdfStreamError, EmptyFileError, ...), password-protected files,
        # and any other "pypdf couldn't open this" failure -- one clear
        # message instead of a library-specific exception type leaking out,
        # same contract as XLSX/PPTX's own open-failure wrapping.
        raise ApplicationError(
            f"PDF extraction failed: could not read the document "
            f"({type(e).__name__}: {e}). The file may be corrupt, truncated, "
            f"password-protected, or not actually a PDF despite its "
            f"declared type.",
            type="PdfOpenFailed",
            non_retryable=True,
        ) from e

    text_parts = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            text_parts.append(_normalize_pdf_page_text(text))
    return "\n\n".join(text_parts)


# DOCX heading styles (Title, Heading 1..6) are emitted as plain lines of their
# own, with no markdown "#" marker: DOCX is chunked as prose (which ignores "#"),
# the numbered_sections strategy detects sections by numbering, and the marker
# measurably lowered retrieval (the compose retrieval-eval gate's semantic
# recall@5 fell 0.88 -> 0.84 when #389 first added it).


_DOCX_RUN_TEXT = ("br", "cr", "noBreakHyphen", "ptab", "t", "tab")


def _docx_paragraph_text(p: Any) -> str:
    """Same text as python-docx's ``Paragraph.text``, read in one pass.

    That property asks for several kinds of child in one query, and the XML
    library then sorts the answer with work that grows with its square.
    """
    from docx.oxml.ns import qn

    run_text = {qn(f"w:{name}") for name in _DOCX_RUN_TEXT}
    run_tag, link_tag = qn("w:r"), qn("w:hyperlink")
    pieces: list[str] = []
    for child in p:
        if child.tag == run_tag:
            pieces.extend(str(e) for e in child if e.tag in run_text)
        elif child.tag == link_tag:
            for run in child:
                if run.tag == run_tag:
                    pieces.extend(str(e) for e in run if e.tag in run_text)
    return "".join(pieces)


def _docx_escape_table_cell(text: str) -> str:
    """Escape one table cell's text for a GitHub-flavoured markdown table
    row (#389): ``|`` is the column delimiter and must be escaped, and a
    cell spanning multiple paragraphs (embedded newlines) would otherwise
    break the single-line row syntax entirely -- collapsed to a space
    instead of dropped."""
    return text.replace("|", "\\|").replace("\n", " ").strip()


_MAX_DOCX_TABLE_CELLS = 500_000
_MAX_DOCX_TEXT_CHARS = 20_000_000


class _DocxBudget:
    """What one DOCX may still emit. A merged cell and a list marker repeat
    text that the file holds only once, so the file's own size is no bound."""

    def __init__(self, filename: str) -> None:
        self._filename = filename
        self._cells_left = _MAX_DOCX_TABLE_CELLS
        self._chars_left = _MAX_DOCX_TEXT_CHARS

    def spend(self, *, chars: int, cells: int = 0) -> None:
        self._cells_left -= cells
        self._chars_left -= chars
        if self._cells_left < 0 or self._chars_left < 0:
            raise ApplicationError(
                f"DOCX extraction failed: '{self._filename}' holds more text or "
                f"table cells than can be extracted. Split the document into "
                f"smaller files and re-upload.",
                type="DocxTextCapExceeded",
                non_retryable=True,
            )


def _docx_table_to_markdown(table: Any, budget: _DocxBudget) -> str:
    """Render a python-docx ``Table`` as a GitHub-flavoured markdown table
    (#389 requirement: "Tables -> GitHub markdown tables"). `table` is typed
    ``Any`` (not ``docx.table.Table``) so this module has no top-level
    import of ``docx`` -- see `_extract_docx_text`'s docstring for why that
    matters (the "python-docx not installed" degrade path).

    The FIRST row is always treated as the header: markdown tables have no
    other way to mark a row as a header, and a DOCX table used as data
    overwhelmingly has its column labels in row one.

    Every row yields one cell per GRID column: a horizontally merged cell's
    text repeats across its span rather than leaving blank columns, and a
    vertically merged cell repeats the text of the cell it continues. This is a
    smaller, simpler contract than `_extract_xlsx_text`'s ``[merged A1:D1]``
    marker (deliberately out of scope here -- tables are a small fraction of
    the "numbered sections" documents #389 targets) but it never drops a column
    or crashes on a merged cell either.

    The rows are walked here rather than through python-docx's ``row.cells``,
    which looks up every vertically merged cell again from the top of its span.

    Returns ``""`` for a table with zero rows (an edge case OOXML allows but
    Word's own UI cannot produce) so the caller's ``if table_markdown:``
    check skips it cleanly rather than emitting an empty table shell.
    """
    lines: list[str] = []
    # Grid offset -> (text, span) of the cell that starts there, in the row above.
    above: dict[int, tuple[str, int]] = {}
    for tr in table._tbl.tr_lst:
        cells: list[str] = []
        current: dict[int, tuple[str, int]] = {}
        offset = tr.grid_before
        for tc in tr.tc_lst:
            continued = above.get(offset) if tc.vMerge == "continue" else None
            text, span = continued or (
                _docx_escape_table_cell("\n".join(_docx_paragraph_text(p) for p in tc.p_lst)),
                tc.grid_span,
            )
            budget.spend(cells=max(span, 1), chars=len(text) * max(span, 1))
            current[offset] = (text, span)
            cells.extend([text] * span)
            offset += tc.grid_span
        above = current
        lines.append("| " + " | ".join(cells) + " |")
        if len(lines) == 1:
            lines.append("| " + " | ".join("---" for _ in cells) + " |")
    return "\n".join(lines)


def _docx_paragraph_line(paragraph: Any, numbering_scheme: Any, style_numbering: Any) -> str | None:
    """One paragraph's rendered output line: its outline-numbering marker
    (if any) and markdown heading prefix (if any), both prepended to its
    text (#389). Returns ``None`` for a paragraph that renders to nothing at
    all (blank text and no numbering marker) -- e.g. a purely presentational
    empty paragraph used for vertical spacing.

    `numbering_scheme.marker_for` is called whenever this paragraph resolves
    to a `(numId, ilvl)` binding REGARDLESS of whether its text is blank --
    numbering counters are document-order state (see
    ``docx_numbering.NumberingScheme``'s docstring): a blank numbered
    paragraph still occupies a slot in its list and must still advance (and
    reset) counters exactly as Word would, even though this function then
    discards its own empty line.
    """
    from src.temporal.activities.docx_numbering import resolve_paragraph_num_id_ilvl

    text = _docx_paragraph_text(paragraph._p).strip()

    marker: str | None = None
    num_id_ilvl = resolve_paragraph_num_id_ilvl(paragraph, style_numbering)
    if num_id_ilvl is not None:
        marker = numbering_scheme.marker_for(*num_id_ilvl)

    if not text and not marker:
        return None

    rendered = f"{marker} {text}".strip() if marker else text

    return rendered or None


def _docx_body_to_text(doc: Any, filename: str = "") -> str:
    """Walk `doc`'s body in DOCUMENT ORDER -- paragraphs and tables
    interleaved exactly as authored, via ``doc.element.body`` -- rather than
    all paragraphs followed by all tables (#389: the pre-#389
    ``doc.paragraphs`` walk silently dropped every table's text entirely,
    since ``.paragraphs`` only ever returns TOP-LEVEL paragraphs).

    Only ``w:p`` (paragraph) and ``w:tbl`` (table) body children carry
    extractable text; every other body child (``w:sectPr`` section
    properties, bookmarks, ...) is silently skipped, same as the pre-#389
    walk implicitly did for everything that wasn't a top-level paragraph.

    Numbering is resolved via a single `NumberingScheme` built once here and
    threaded through the whole walk (never per-paragraph) -- its counters
    are document-order state that must accumulate across the entire body,
    exactly once, in exactly this order (see that class's docstring).
    Building it is wrapped in a bare ``except Exception`` -- deliberately
    broader than this module's usual narrow catches -- because a malformed
    ``numbering.xml`` is a rendering NICETY layered on top of body text, not
    a reason to fail extraction outright; it degrades to "no markers" the
    same way `_xlsx_merge_anchors` degrades to "no merge markers" for a
    similarly non-essential XLSX annotation.
    """
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    from src.temporal.activities.docx_numbering import NumberingScheme, StyleNumbering

    budget = _DocxBudget(filename)
    style_numbering = StyleNumbering(doc)
    try:
        numbering_scheme = NumberingScheme.from_document(doc)
    except MemoryError:
        # Same load-dependent carve-out as everywhere else in this module
        # (#215) -- a genuine OOM parsing numbering.xml must stay retryable,
        # never silently swallowed into "no numbering" by the broad except
        # below.
        raise
    except Exception:
        logger.warning("DOCX numbering.xml could not be parsed; extracting without list markers")
        numbering_scheme = NumberingScheme()

    p_tag = qn("w:p")
    tbl_tag = qn("w:tbl")

    parts: list[str] = []
    for child in doc.element.body:
        if child.tag == p_tag:
            line = _docx_paragraph_line(Paragraph(child, doc), numbering_scheme, style_numbering)
            if line:
                budget.spend(chars=len(line))
                parts.append(line)
        elif child.tag == tbl_tag:
            table_markdown = _docx_table_to_markdown(Table(child, doc), budget)
            if table_markdown:
                parts.append(table_markdown)

    return "\n\n".join(parts)


def _extract_docx_text(content: bytes, filename: str = "") -> str:
    """Extract text from DOCX content, preserving document structure (#389):

    - Body walked in DOCUMENT ORDER (paragraphs and tables interleaved) via
      `_docx_body_to_text`, not paragraphs-then-tables.
    - Heading/Title styles kept as plain lines of their own (no markdown
      ``#``; see the note above ``_docx_escape_table_cell``).
    - Automatic list/outline numbering (``w:numPr``, direct or inherited via
      style) resolved and rendered inline (e.g. ``1.1``, ``(a)``, ``-``) via
      ``docx_numbering.NumberingScheme`` -- see that module for the format
      support matrix and counter-reset rules.
    - Tables rendered as GitHub-flavoured markdown tables
      (`_docx_table_to_markdown`).

    Before #389 this returned ``"\\n\\n".join(p.text for p in doc.paragraphs
    if p.text.strip())`` -- table content, heading structure, and every
    rendered list number were all silently absent from the extracted text.

    Wrapped (review follow-up on #118/#119) so a mismatched OOXML sibling --
    see inh_contracts.file_types's docx entry comment: the shared ZIP magic
    across docx/xlsx/pptx means a mislabeled upload CAN reach this function
    with, say, genuine XLSX bytes -- fails with a clear, filename-bearing
    message instead of leaking python-docx's raw exception (observed
    verbatim: ``ValueError: file '<_io.BytesIO object at 0x7f...>' is not a
    Word file, content type is '...spreadsheetml.sheet.main+xml'``) -- a
    bare heap-address repr with no filename -- into the document's
    ``error_message`` and the dead-letter row. This is the extraction-stage
    safety net #118/#119's PR description names for the mislabeled-OOXML
    case; leaving it unwrapped while wrapping the two new extractors was a
    pattern-sweep miss caught on review.

    Deterministic given fixed `content` bytes -- retrying cannot change the
    outcome, so failures raise a non-retryable ``ApplicationError``, the same
    reasoning as the XLSX/PPTX open/cap failures below (and the existing
    ``_resolve_extractor`` "no extractor"/"wiring bug" cases).

    The try/except is scoped to ONLY the `Document()` construction call --
    matching `_extract_pdf_text`'s `PdfReader()`-only wrap exactly (#215:
    before this fix, the same `try` also wrapped the paragraph-iteration
    list comprehension below, so a `MemoryError` raised while iterating
    `doc.paragraphs` on a large/pathological document was swept into
    `non_retryable=True` right alongside a genuine "wrong OOXML content
    type" `ValueError` -- permanently dead-lettering a load-dependent
    failure a retry could plausibly resolve, instead of the transient
    failure it actually is). The paragraph-iteration comprehension below is
    deliberately left UNWRAPPED, same accepted tradeoff `_extract_pdf_text`'s
    page-iteration loop and `_extract_xlsx_text`'s row-iteration loop already
    make for their own iteration.

    Raises:
        ApplicationError (non_retryable=True): python-docx is not installed
            (deterministic per worker/image -- retrying the same build can
            never install a package), or `Document()` can't open `content`
            at all (corrupt/truncated bytes, password-protected file, or a
            different OOXML format -- e.g. XLSX or PPTX -- reaching this
            extractor despite its declared DOCX type).
    """
    try:
        from docx import Document

        # Imported here (not module top-level) for the exact same reason as
        # `Document` itself: this whole function must degrade to the
        # `MissingExtractionDependency` ApplicationError below when
        # python-docx isn't installed, never a bare `ModuleNotFoundError` at
        # `extract.py` IMPORT time. `docx_numbering` itself only depends on
        # `docx`, so it is safe to import in the same try -- if `docx` just
        # imported successfully, so will this.
        from src.temporal.activities.docx_numbering import (  # noqa: F401
            NumberingScheme,
            resolve_paragraph_num_id_ilvl,
        )
    except ImportError:
        raise ApplicationError(
            "python-docx not available for DOCX extraction",
            type="MissingExtractionDependency",
            non_retryable=True,
        )

    _check_office_package(content, "Docx", filename)

    label = f" ({filename})" if filename else ""
    try:
        doc = Document(io.BytesIO(content))
    except MemoryError:
        # A load-dependent condition, not a property of the bytes -- must
        # stay retryable (#215, same reasoning as `_extract_pdf_text`'s own
        # carve-out above). python-docx's package-opening path can allocate
        # heavily while unzipping/parsing a pathological OOXML package; this
        # must never be reclassified as non_retryable.
        raise
    except Exception as e:
        # python-docx's own "wrong OOXML content type" ValueError embeds a
        # raw `<_io.BytesIO object at 0x...>` repr -- a heap address -- in
        # its message (observed verbatim: "file '<_io.BytesIO object at
        # 0x...>' is not a Word file, content type is '...'"). NEVER relay
        # `str(e)` verbatim here: extract just the useful "content type is
        # '...'" fragment for that specific, expected shape, and fall back
        # to the exception's TYPE NAME ONLY (never its message) for anything
        # else -- the safe default once one exception type from this same
        # library has already demonstrated it leaks an object repr.
        import re

        content_type_match = re.search(r"content type is '([^']+)'", str(e))
        detail = (
            f"wrong OOXML content type ({content_type_match.group(1)})"
            if content_type_match
            else type(e).__name__
        )
        raise ApplicationError(
            f"DOCX extraction failed{label}: could not read the document "
            f"({detail}). The file may be corrupt, truncated, "
            f"password-protected, or actually a different OOXML format "
            f"(e.g. XLSX or PPTX) despite its declared type.",
            type="DocxOpenFailed",
            non_retryable=True,
        ) from e

    # Scoped to ONLY `Document()` construction above (#215 review follow-up:
    # a version of this fix that also wrapped the body walk below would have
    # turned a `MemoryError` from a large/pathological document into
    # `non_retryable=True` -- permanently dead-lettering a load-dependent
    # failure a retry, possibly on a less-contended worker, could plausibly
    # resolve, instead of the transient failure it actually is). Mirrors
    # `_extract_pdf_text`'s own page-iteration loop and `_extract_xlsx_text`'s
    # row-iteration loop, neither of which is wrapped in a broad except
    # either -- same accepted tradeoff: a corruption localized to one
    # paragraph/table that python-docx only discovers lazily while
    # `_docx_body_to_text` walks `doc.element.body` retries under the
    # default policy rather than failing once.
    return _docx_body_to_text(doc, filename)


# Cost guards for XLSX extraction (#118 issue requirement: "cap evaluated
# cells (e.g. 500k) and emitted text length; exceeding -> document `failed`
# with actionable error, never OOM"). All three are checked INCREMENTALLY,
# INSIDE the row loop -- not after joining the whole workbook into one string
# -- so a pathological workbook fails fast with bounded peak memory instead
# of fully materializing before any guard can fire. The per-cell bound
# matters as much as the aggregate cap: `_MAX_XLSX_CELLS` counts CELLS, and a
# cell is an unbounded-length string -- a grid at 8% of the cell cap with
# 32KB strings in every cell reached 2.5GB peak RSS before the aggregate
# checks (measured on review) because nothing bounded any single value.
_MAX_XLSX_CELLS = 500_000
_MAX_XLSX_COLUMNS = 16_384
# Blank rows without cells still cost a step each, and a row number can jump by
# any amount. One sheet can hold 1,048,576 rows.
_MAX_XLSX_ROWS = 2_000_000
_MAX_XLSX_CELL_CHARS = 10_000
_MAX_XLSX_TEXT_CHARS = 5_000_000

# Cheap chunking insurance for #129 (which owns the real per-format chunker):
# a 10k-row sheet flattens to one string where only the FIRST chunk a
# downstream fixed-size chunker produces carries the sheet name and header
# row -- re-emitting both every N data rows means most chunks still carry
# that context even before #129 lands.
_XLSX_HEADER_REPEAT_ROWS = 50

# Mirrors the XLSX guards above for PPTX: a slide-count ceiling generous
# enough that a genuinely large deck (the #119 issue's illustrative "500
# slides" case) still extracts in full, a per-run/per-cell character bound
# so one pathological paragraph or table cell can't blow the budget alone,
# and a text-length cap checked incrementally per slide (not after joining
# the whole deck) -- same reasoning as XLSX above.
_MAX_PPTX_SLIDES = 5_000
_MAX_PPTX_SHAPES = 500_000
_MAX_PPTX_RUN_CHARS = 10_000
_MAX_PPTX_TEXT_CHARS = 5_000_000


def _format_xlsx_cell(value: object) -> str:
    """Render one cell's value deterministically (#118 acceptance criterion:
    "Numbers and dates render deterministically; formula cells render
    computed values"), bounded so one pathological value cannot blow the
    text-length cost guard alone.

    ``openpyxl`` (opened with ``data_only=True``, see `_extract_xlsx_text`)
    already resolves formula cells to their last-computed value before this
    function ever sees them, so there is no formula-vs-literal branch here --
    every value arriving is already the value to render.

    Dates: openpyxl has no separate "date-only" Python type -- a cell
    formatted in Excel as a pure date (no time component) still comes back
    as a `datetime.datetime` with the time fixed at midnight, not a
    `datetime.date`. Rendering every `datetime.datetime` with a full
    ISO-8601 timestamp would put a noisy, meaningless "T00:00:00" suffix on
    every date column. Instead: a `datetime.datetime` at exactly midnight
    renders as a bare date; anything with a real time component keeps the
    full timestamp. Accepted tradeoff, stated plainly: a genuine timestamp
    that happens to land exactly on midnight also renders as date-only --
    openpyxl gives no other signal at this API layer to distinguish the two
    without dropping ``read_only=True`` for a second, non-read-only parse
    (the per-cell number-format lookup `.iter_rows(values_only=True)`
    intentionally forgoes), which would undo the memory-safety that buys us.
    """
    if value is None:
        return ""
    if isinstance(value, datetime.datetime):
        rendered = (
            value.date().isoformat()
            if value.time() == datetime.time(0, 0, 0, 0)
            else value.isoformat()
        )
    elif isinstance(value, datetime.date):
        rendered = value.isoformat()
    else:
        rendered = str(value)

    if len(rendered) > _MAX_XLSX_CELL_CHARS:
        # One pathological cell must not blow the text-length budget alone
        # -- truncate with a visible marker (never a silent partial value).
        original_len = len(rendered)
        rendered = rendered[:_MAX_XLSX_CELL_CHARS] + f"...[truncated, {original_len} chars]"
    return rendered


# Uncompressed-size gate for `_xlsx_merge_anchors` below. A worksheet's XML
# can be many orders of magnitude larger UNCOMPRESSED than the upload's
# on-disk (compressed) size -- verified on review: a 2.6MB uploaded .xlsx
# (pathological, from the BLOCKER 1 fix above: a 200x200 grid of 32KB-string
# cells written as OOXML inline strings, not shared strings) decompresses to
# a 1.3GB `sheet1.xml`. `zipfile.ZipFile.read()` has no size limit of its
# own -- reading that part unconditionally would decompress the whole 1.3GB
# into memory just to regex-search it for `<mergeCell>` tags, silently
# reintroducing the exact unbounded-memory failure mode BLOCKER 1 exists to
# close, through a completely different code path. Any worksheet whose
# uncompressed XML exceeds this cap skips merge-span annotation entirely
# (falls back to `{}`, i.e. "no marker" -- a presentation nicety, never
# worth this risk) rather than reading it. In practice this never matters
# for a legitimate large sheet either: a sheet whose iter_rows() reaches
# `_MAX_XLSX_TEXT_CHARS` (which a sheet of this raw size will hit almost
# immediately) fails via that cap regardless of whether this function ran.
_MAX_MERGE_SCAN_BYTES = 5_000_000


def _xlsx_merge_anchors(package: zipfile.ZipFile, worksheet_path: str | None) -> dict[str, str]:
    """Best-effort ``{anchor_coordinate: "A1:D1"}`` map of `worksheet_path`'s
    merged cell ranges, so a merged cell's rendered value can carry a
    ``[merged A1:D1]`` marker instead of flattening to a value cell followed
    by silently blank cells with nothing distinguishing "merged" from
    "genuinely empty".

    Read directly from the sheet's raw XML via a targeted regex, NOT via
    openpyxl's `Worksheet.merged_cells` API -- `ReadOnlyWorksheet` (what
    ``read_only=True`` gives us) has no such attribute at all (verified:
    accessing it raises `AttributeError`).

    Gated by `_MAX_MERGE_SCAN_BYTES` on the part's UNCOMPRESSED size (see
    that constant's comment) before ever calling `zf.read()` -- checking
    `ZipInfo.file_size` costs nothing (it's zip central-directory metadata,
    already in hand once the archive is opened) and is what makes this safe
    to call unconditionally, once per sheet, regardless of the upload's
    contents.

    Returns ``{}`` (no annotation, extraction proceeds unaffected) if the
    part is too large to scan safely, or if anything else about this lookup
    fails -- merge-span annotation is a presentation nicety, never worth
    failing (or slowing, or ballooning the memory of) an otherwise-successful
    extraction over.
    """
    if not worksheet_path:
        return {}
    try:
        info = package.getinfo(worksheet_path)
        if info.file_size > _MAX_MERGE_SCAN_BYTES:
            return {}
        xml = package.read(worksheet_path).decode("utf-8", errors="ignore")
        anchors: dict[str, str] = {}
        for match in re.finditer(r'<mergeCell\s+ref="([A-Z]+\d+):[A-Z]+\d+"', xml):
            full_ref = match.group(0)
            ref = re.search(r'ref="([^"]+)"', full_ref)
            if ref is None:
                continue
            full_range = ref.group(1)
            anchors[match.group(1)] = full_range
        return anchors
    except Exception:
        return {}


def _xlsx_rows(sheet: Any) -> Iterator[tuple[Any, ...]]:
    """``sheet.iter_rows(values_only=True)`` that reads only the rows.

    openpyxl also builds an object for each column, link and validation rule
    around the rows, although a read-only sheet then drops them. It also keeps
    every row it has read until the sheet ends.
    """
    from openpyxl.worksheet._reader import CELL_TAG, DATA_TAG, ROW_TAG, WorkSheetParser
    from openpyxl.xml.functions import iterparse

    workbook = sheet.parent
    max_column, max_row = sheet.max_column, sheet.max_row
    blank = (None,) * (max_column or 0)
    next_row = 1
    with sheet._get_source() as source:
        parser = WorkSheetParser(
            source,
            sheet._shared_strings,
            data_only=True,
            epoch=workbook.epoch,
            date_formats=workbook._date_formats,
            timedelta_formats=workbook._timedelta_formats,
        )
        root: Any = None
        data: Any = None
        in_row = False
        cells = 0
        for event, element in iterparse(source, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = element
                if element.tag == CELL_TAG:
                    cells += 1
                    if cells > _MAX_XLSX_COLUMNS:
                        raise ApplicationError(
                            f"XLSX extraction failed: a row of sheet '{sheet.title}' "
                            f"has more than {_MAX_XLSX_COLUMNS} cells, the most "
                            f"that XLSX allows.",
                            type="XlsxCellCapExceeded",
                            non_retryable=True,
                        )
                elif element.tag == ROW_TAG:
                    in_row = True
                    cells = 0
                elif element.tag == DATA_TAG:
                    data = element
                continue
            if element.tag == DATA_TAG:
                return
            if element.tag != ROW_TAG:
                if data is None:
                    root.clear()
                elif not in_row:
                    data.clear()
                continue

            in_row = False
            index, row = parser.parse_row(element)
            parser.row_dimensions.clear()
            (root if data is None else data).clear()
            if max_row is not None and index > max_row:
                for _ in range(next_row, max_row + 1):
                    yield blank
                return
            for _ in range(next_row, index):
                yield blank
            if next_row <= index:
                yield sheet._get_row(row, 1, max_column, values_only=True)
            next_row = max(next_row, index + 1)


def _extract_xlsx_text(content: bytes, filename: str = "") -> str:
    """Extract text from XLSX content with row-aware, sheet-boundary
    serialization (#118).

    Per sheet, emits ``## Sheet: <name>`` then one pipe-delimited line per
    non-empty row, cells in column order -- so an agent reading the
    flattened text can still tell which value sat in which column (row-aware
    serialization) and which sheet a row came from (sheet boundaries). This
    property holds for the raw extracted STRING; it does NOT by itself
    survive a downstream fixed-size chunker splitting that string apart
    (measured on review: a 10k-row sheet produces ~669 chunks, of which
    exactly one carries the header row and exactly one carries the "## Sheet:"
    line) -- `_XLSX_HEADER_REPEAT_ROWS` below re-emits both periodically as
    cheap insurance ahead of #129's real per-format chunker.

    ``data_only=True`` reads each formula cell's last-COMPUTED value (the
    cached result Excel/LibreOffice stores when it saves the file) rather
    than the formula source text -- exactly the "computed values only, no
    formula source" contract in the #118 issue. CAVEAT: a workbook whose
    formulas were never cached by a calculating engine (Excel, LibreOffice --
    including any workbook openpyxl itself wrote, since openpyxl does not
    evaluate formulas) reads every formula cell as `None` -- a formula-only
    row is then indistinguishable from a genuinely blank one and is skipped
    (see the blank-row-skip comment below); a sheet logged as "had rows but
    none evaluated to data" is the runtime signal for exactly this case.
    ``read_only=True`` streams rows instead of loading the whole workbook
    into memory, which is what makes the incremental caps below actually
    protective instead of cosmetic.

    Raises:
        ApplicationError (non_retryable=True): openpyxl can't open `content`
            at all (corrupt/truncated zip, password-protected/OLE2 file, a
            legitimately different binary format sharing the OOXML zip
            signature -- see inh_contracts.file_types's docx entry comment),
            the evaluated-cell cap is exceeded, or the running character
            count exceeds the text cap. Deterministic given fixed bytes --
            retrying cannot change the outcome, so these are non-retryable
            rather than burning Temporal's default retry budget on a
            guaranteed-repeat failure. Every message is clear and actionable
            -- never a bare zipfile/openpyxl exception surfacing to the
            caller, and never a silent partial result.

            The try/except around `load_workbook()` re-raises `MemoryError`
            BEFORE falling through to the broad `except Exception` (#215
            pattern-sweep fix: this carve-out was missing here even though
            `_extract_pdf_text`/`_extract_docx_text` already had it) -- a
            load-dependent OOM opening a pathological workbook must stay
            retryable, never reclassified as non-retryable. The row-
            iteration loop below is separately, and correctly, left entirely
            outside this try block already.
    """
    try:
        import openpyxl  # noqa: F401
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise ApplicationError(
            "openpyxl not available for XLSX extraction",
            type="MissingExtractionDependency",
            non_retryable=True,
        )

    nodes = _check_office_package(content, "Xlsx", filename)

    try:
        workbook = _open_xlsx(content, filename, nodes)
    except ApplicationError:
        raise
    except MemoryError:
        # A load-dependent condition, not a property of the bytes -- must
        # stay retryable (#215 pattern-sweep fix, same carve-out as
        # `_extract_pdf_text`/`_extract_docx_text` above: opening a
        # pathological workbook can allocate heavily; this must never be
        # reclassified as non_retryable).
        raise
    except Exception as e:
        # Covers corrupt/truncated zips (zipfile.BadZipFile), password-
        # protected files (OLE2/CFBF container -- not a zip at all), and any
        # other "openpyxl couldn't make sense of this" failure -- one clear
        # message instead of a library-specific exception type leaking out.
        raise ApplicationError(
            f"XLSX extraction failed: could not open workbook ({type(e).__name__}: {e}). "
            f"The file may be corrupt, truncated, password-protected, or not "
            f"actually an XLSX despite its declared type.",
            type="XlsxOpenFailed",
            non_retryable=True,
        ) from e

    sheet_parts: list[str] = []
    total_cells = 0
    total_rows = 0
    total_chars = 0
    any_data_emitted = False
    try:
        for sheet in workbook.worksheets:
            heading = f"## Sheet: {sheet.title}"
            sheet_lines = [heading]
            total_chars += len(heading)
            merge_anchors = _xlsx_merge_anchors(
                workbook._archive, getattr(sheet, "_worksheet_path", None)
            )

            header_line: str | None = None
            rows_since_heading = 0
            rows_with_data = 0
            row_number = sheet.min_row or 1
            min_column = sheet.min_column or 1

            for row in _xlsx_rows(sheet):
                total_rows += 1
                if total_rows > _MAX_XLSX_ROWS:
                    raise ApplicationError(
                        f"XLSX extraction failed: row cap ({_MAX_XLSX_ROWS}) "
                        f"exceeded while reading sheet '{sheet.title}'. Split "
                        f"the workbook into smaller files and re-upload.",
                        type="XlsxRowCapExceeded",
                        non_retryable=True,
                    )
                total_cells += len(row)
                if total_cells > _MAX_XLSX_CELLS:
                    raise ApplicationError(
                        f"XLSX extraction failed: evaluated-cell cap "
                        f"({_MAX_XLSX_CELLS}) exceeded while reading sheet "
                        f"'{sheet.title}'. Split the workbook into smaller "
                        f"files and re-upload.",
                        type="XlsxCellCapExceeded",
                        non_retryable=True,
                    )
                # Skip fully blank rows (read-only mode yields a None-filled
                # row for a genuinely blank row, and -- see the CAVEAT above
                # -- for a row of uncached formula cells too, which looks
                # identical at this layer).
                if all(cell is None for cell in row):
                    row_number += 1
                    continue

                cells = []
                for col_offset, cell in enumerate(row):
                    rendered = _format_xlsx_cell(cell)
                    coord = f"{get_column_letter(min_column + col_offset)}{row_number}"
                    if coord in merge_anchors:
                        rendered = f"{rendered} [merged {merge_anchors[coord]}]"
                    cells.append(rendered)
                line = " | ".join(cells)

                if header_line is None:
                    header_line = line
                elif rows_since_heading >= _XLSX_HEADER_REPEAT_ROWS:
                    repeat_heading = f"## Sheet: {sheet.title} (continued)"
                    sheet_lines.append(repeat_heading)
                    sheet_lines.append(header_line)
                    total_chars += len(repeat_heading) + len(header_line)
                    rows_since_heading = 0

                sheet_lines.append(line)
                total_chars += len(line)
                rows_since_heading += 1
                rows_with_data += 1
                any_data_emitted = True
                row_number += 1

                # Checked INSIDE the row loop, right after the line that
                # pushed it over -- not after joining the whole workbook --
                # so peak memory is bounded to a small, fixed multiple of the
                # cap (a few oversized rows), never the full pathological
                # input's worth.
                if total_chars > _MAX_XLSX_TEXT_CHARS:
                    raise ApplicationError(
                        f"XLSX extraction failed: extracted text exceeds the "
                        f"{_MAX_XLSX_TEXT_CHARS}-character cap (hit while "
                        f"reading sheet '{sheet.title}'). Split the workbook "
                        f"into smaller files and re-upload.",
                        type="XlsxTextCapExceeded",
                        non_retryable=True,
                    )

            if rows_with_data == 0 and (sheet.max_row or 0) > 0:
                logger.warning(
                    "XLSX sheet had rows but none evaluated to visible data",
                    sheet=sheet.title,
                    max_row=sheet.max_row,
                    hint=(
                        "If this sheet contains formulas, data_only=True reads "
                        "only their cached computed value -- a workbook never "
                        "opened/saved by a calculating engine (Excel, "
                        "LibreOffice) has no cache, so formula cells read as "
                        "empty. Re-save the file in a spreadsheet application "
                        "before re-uploading."
                    ),
                )

            sheet_parts.append("\n".join(sheet_lines))
    finally:
        # read_only workbooks hold an open zip/file handle until closed --
        # always release it, success or failure.
        workbook.close()

    if not any_data_emitted:
        # No sheet in the entire workbook produced a real data row -- return
        # an honestly empty extraction (not "## Sheet: Sheet" masquerading as
        # content) so the caller's existing empty-extraction guard fails the
        # document instead of silently indexing a content-free one. Mirrors
        # PPTX's "0 slides -> ''" contract below -- XLSX's asymmetry (every
        # workbook has >=1 sheet, unlike a deck's 0-slides case) previously
        # meant an empty/uncached-formula workbook cleared that guard by
        # accident via its sheet-heading text alone.
        return ""

    return "\n\n".join(sheet_parts)


def _pptx_slide_title(slide: object) -> str | None:
    """Best-effort slide title, or None if this slide has no title
    placeholder (a valid, common case -- e.g. a section-divider or
    image-only slide)."""
    shapes = getattr(slide, "shapes", None)
    title_shape = getattr(shapes, "title", None) if shapes is not None else None
    if title_shape is None:
        return None
    text = (title_shape.text or "").strip()
    return text or None


# Sentinel distinguishing "attribute absent" from "attribute is None/False".
# Typed `Any` (not left to infer as `object`) so it doesn't narrow the
# getattr() calls below away from their usual `Any` return -- `notes_slide`
# and `text_frame` are themselves python-pptx objects with no usable stubs
# (see the module-level getattr rationale on _pptx_slide_title), so chaining
# a further `.text`/`.notes_text_frame` off of them must stay unchecked, same
# as every other getattr in this module.
_PPTX_ATTR_MISSING: Any = object()


def _pptx_slide_notes(slide: object) -> str | None:
    """Speaker notes text for `slide`, or None if it has no notes slide, or
    the notes slide has no non-whitespace text.

    getattr (rather than attribute access) throughout, matching
    _pptx_slide_title above: `slide` is typed `object` because python-pptx
    ships no usable stubs. That has a cost -- getattr-with-default makes a
    genuine python-pptx object-model change (an attribute renamed/removed)
    read identically to "this slide legitimately has no notes". We log (never
    raise) when an expected attribute is unexpectedly missing, so that
    degradation is observable -- extraction must not fail a whole document
    over one slide's notes, but silence would let the object-model drift go
    unnoticed indefinitely (#255).
    """
    has_notes = getattr(slide, "has_notes_slide", _PPTX_ATTR_MISSING)
    if has_notes is _PPTX_ATTR_MISSING:
        logger.warning(
            "PPTX slide object missing expected has_notes_slide attribute -- "
            "python-pptx object model may have changed; treating as no notes",
        )
        return None
    if not has_notes:
        return None  # legitimate "no notes" (has_notes_slide is False) -- stay silent

    notes_slide = getattr(slide, "notes_slide", _PPTX_ATTR_MISSING)
    if notes_slide is _PPTX_ATTR_MISSING or notes_slide is None:
        logger.warning(
            "PPTX slide has has_notes_slide=True but notes_slide is missing -- "
            "python-pptx object model may have changed; skipping this slide's notes",
        )
        return None

    text_frame = getattr(notes_slide, "notes_text_frame", _PPTX_ATTR_MISSING)
    if text_frame is _PPTX_ATTR_MISSING or text_frame is None:
        logger.warning(
            "PPTX slide's notes_slide is missing notes_text_frame -- "
            "python-pptx object model may have changed; skipping this slide's notes",
        )
        return None

    notes_text = (text_frame.text or "").strip()
    return notes_text or None


def _pptx_bounded_text(text: str) -> str:
    """Bound a single paragraph/table-cell's rendered text so one
    pathological shape cannot blow the text-length budget alone -- mirrors
    `_format_xlsx_cell`'s per-cell bound, same reasoning (see the
    module-level cost-guard comment above `_MAX_XLSX_CELLS`)."""
    if len(text) > _MAX_PPTX_RUN_CHARS:
        original_len = len(text)
        return text[:_MAX_PPTX_RUN_CHARS] + f"...[truncated, {original_len} chars]"
    return text


def _extract_pptx_text(content: bytes, filename: str = "") -> str:
    """Extract text from PPTX content with slide-boundary sections (#119).

    Per slide, emits ``## Slide <n>: <title>`` (or ``## Slide <n>`` when the
    slide has no title placeholder), then every text-frame shape's text in
    shape order (reading order as authored), then any table shape's rows
    pipe-delimited (same row-aware convention as XLSX, #118), then speaker
    notes under a ``Notes:`` line -- so a query matching only speaker-notes
    text still lands in the same chunk as its slide's visible content once
    #129's chunker splits on these section boundaries. Embedded images are
    deliberately excluded in v1 (#119: "no OCR to manage costs" -- consistent
    with PNG's OCR being an explicit opt-in optional extra elsewhere in this
    module, not a default-on cost for every upload).

    Raises:
        ApplicationError (non_retryable=True): python-pptx can't open
            `content` at all (corrupt/truncated zip, password-protected/OLE2
            file, a different binary format sharing the OOXML zip
            signature), the slide-count cap is exceeded, or the running
            character count exceeds the text cap. Same "deterministic ->
            non-retryable, clear, actionable, never silent" contract as
            XLSX above.

            The try/except around `Presentation()` re-raises `MemoryError`
            BEFORE falling through to the broad `except Exception` (#215
            pattern-sweep fix, same carve-out XLSX above now has) -- a
            load-dependent OOM opening a pathological deck must stay
            retryable, never reclassified as non-retryable. The slide-
            iteration loop below is separately, and correctly, left entirely
            outside this try block already.
    """
    try:
        from pptx import Presentation
    except ImportError:
        raise ApplicationError(
            "python-pptx not available for PPTX extraction",
            type="MissingExtractionDependency",
            non_retryable=True,
        )

    _check_office_package(content, "Pptx", filename)

    try:
        presentation = Presentation(io.BytesIO(content))
    except MemoryError:
        # A load-dependent condition, not a property of the bytes -- must
        # stay retryable (#215 pattern-sweep fix, same carve-out as
        # `_extract_pdf_text`/`_extract_docx_text` above: opening a
        # pathological deck can allocate heavily; this must never be
        # reclassified as non_retryable).
        raise
    except Exception as e:
        # Covers corrupt/truncated zips, password-protected (OLE2/CFBF)
        # files, and any other "python-pptx couldn't open this" failure.
        raise ApplicationError(
            f"PPTX extraction failed: could not open presentation "
            f"({type(e).__name__}: {e}). The file may be corrupt, truncated, "
            f"password-protected, or not actually a PPTX despite its "
            f"declared type.",
            type="PptxOpenFailed",
            non_retryable=True,
        ) from e

    slide_parts: list[str] = []
    total_chars = 0
    total_shapes = 0
    seen_parts: set[str] = set()
    notes_by_part: dict[str, str | None] = {}
    for index, slide in enumerate(presentation.slides, start=1):
        if index > _MAX_PPTX_SLIDES:
            raise ApplicationError(
                f"PPTX extraction failed: slide cap ({_MAX_PPTX_SLIDES}) "
                f"exceeded. Split the deck into smaller files and re-upload.",
                type="PptxSlideCapExceeded",
                non_retryable=True,
            )

        # A small file can list one slide any number of times.
        if slide.part.partname in seen_parts:
            raise _office_repeat_error("Pptx", filename, "slide")
        seen_parts.add(slide.part.partname)

        total_shapes += len(slide.shapes)
        if total_shapes > _MAX_PPTX_SHAPES:
            raise ApplicationError(
                f"PPTX extraction failed: shape cap ({_MAX_PPTX_SHAPES}) "
                f"exceeded on slide {index}. Split the deck into smaller "
                f"files and re-upload.",
                type="PptxShapeCapExceeded",
                non_retryable=True,
            )

        title_shape = slide.shapes.title
        title = _pptx_slide_title(slide)
        heading = f"## Slide {index}: {title}" if title else f"## Slide {index}"
        slide_lines = [heading]
        total_chars += len(heading)

        for shape in slide.shapes:
            if shape.has_text_frame:
                # Title text is already in the heading above -- skip it here
                # so it isn't duplicated in the body.
                if shape == title_shape:
                    continue
                for paragraph in shape.text_frame.paragraphs:
                    paragraph_text = _pptx_bounded_text("".join(run.text for run in paragraph.runs))
                    if paragraph_text.strip():
                        slide_lines.append(paragraph_text)
                        total_chars += len(paragraph_text)
            elif shape.has_table:
                # `table.rows` looks up every row again from the top.
                for tr in shape.table._tbl.tr_lst:
                    line = " | ".join(_pptx_bounded_text(tc.text) for tc in tr.tc_lst)
                    slide_lines.append(line)
                    total_chars += len(line)

            # Checked INSIDE the shape loop, right after the text that pushed
            # it over -- not after joining the whole deck -- so peak memory
            # is bounded, same reasoning as XLSX's per-row check above.
            if total_chars > _MAX_PPTX_TEXT_CHARS:
                raise ApplicationError(
                    f"PPTX extraction failed: extracted text exceeds the "
                    f"{_MAX_PPTX_TEXT_CHARS}-character cap (hit on slide "
                    f"{index}). Split the deck into smaller files and "
                    f"re-upload.",
                    type="PptxTextCapExceeded",
                    non_retryable=True,
                )

        notes = None
        if slide.has_notes_slide:
            notes_part = slide.notes_slide.part.partname
            if notes_part not in notes_by_part:
                notes_by_part[notes_part] = _pptx_slide_notes(slide)
            notes = notes_by_part[notes_part]
        if notes:
            notes = _pptx_bounded_text(notes)
            slide_lines.append("Notes:")
            slide_lines.append(notes)
            total_chars += len(notes) + len("Notes:")
            if total_chars > _MAX_PPTX_TEXT_CHARS:
                raise ApplicationError(
                    f"PPTX extraction failed: extracted text exceeds the "
                    f"{_MAX_PPTX_TEXT_CHARS}-character cap (hit on slide "
                    f"{index}'s notes). Split the deck into smaller files "
                    f"and re-upload.",
                    type="PptxTextCapExceeded",
                    non_retryable=True,
                )

        slide_parts.append("\n".join(slide_lines))

    return "\n\n".join(slide_parts)


# Soft cap on multi-page image OCR (#120). Pathological multi-page TIFFs
# (scanner dumps, fax archives) can be thousands of pages; OCR is CPU-
# expensive, so stop after this many frames. Single-frame images are
# unaffected. Parallel to `_MAX_PPTX_SLIDES` / `_MAX_XLSX_CELLS`.
_MAX_IMAGE_OCR_PAGES = 50


class _OcrLimits(NamedTuple):
    """Per-document OCR bounds (#432); see the OCR_* settings for meaning."""

    page_timeout_seconds: int
    document_timeout_seconds: int
    max_image_pixels: int
    max_concurrency: int


def _ocr_limits() -> _OcrLimits:
    """Read the OCR limits from settings (a function so tests can pin them)."""
    from src.config.settings import get_settings

    settings = get_settings()
    return _OcrLimits(
        page_timeout_seconds=settings.ocr_page_timeout_seconds,
        document_timeout_seconds=settings.ocr_document_timeout_seconds,
        max_image_pixels=settings.ocr_max_image_pixels,
        max_concurrency=settings.ocr_max_concurrency,
    )


# Clock used for the per-document OCR budget; a module attribute so tests can
# substitute a fake clock instead of sleeping.
_ocr_clock = time.monotonic

# Process-wide cap on pages being decoded + OCR'd at once (#432). Extract
# activities run in parallel threads (up to TEMPORAL_MAX_CONCURRENT_ACTIVITIES),
# so without this, peak memory and CPU scale with how many images arrive
# together. Created lazily because the size comes from settings.
_ocr_semaphore: threading.BoundedSemaphore | None = None
_ocr_semaphore_size = 0
_ocr_semaphore_lock = threading.Lock()


def _get_ocr_semaphore(size: int) -> threading.BoundedSemaphore:
    """Return the shared OCR semaphore, rebuilding it if the limit changed."""
    global _ocr_semaphore, _ocr_semaphore_size
    with _ocr_semaphore_lock:
        if _ocr_semaphore is None or _ocr_semaphore_size != size:
            _ocr_semaphore = threading.BoundedSemaphore(size)
            _ocr_semaphore_size = size
        return _ocr_semaphore


class _OcrPageTimeoutError(Exception):
    """Tesseract hit its per-page ``timeout=`` (#432)."""


def _ocr_page(
    pytesseract: Any,
    image_ops: Any,
    page: Any,
    *,
    timeout_seconds: int,
    semaphore: threading.BoundedSemaphore,
) -> tuple[str, float]:
    """OCR one page under the concurrency limit and a tesseract timeout.

    Decoding happens inside the semaphore too (``exif_transpose`` loads the
    pixels), so the limit bounds decoded-image memory, not only CPU.

    Returns:
        The OCR text and the seconds spent OCR'ing (excluding the wait for a
        semaphore slot, so queueing behind other documents does not eat this
        document's OCR budget).

    Raises:
        _OcrPageTimeoutError: tesseract was killed after ``timeout_seconds``.
            pytesseract signals this with a plain ``RuntimeError``; any other
            error propagates unchanged.
    """
    with semaphore:
        started = _ocr_clock()
        try:
            # Applies EXIF rotation; the copy also drops format "MPO", which
            # pytesseract rejects.
            text = pytesseract.image_to_string(
                image_ops.exif_transpose(page), timeout=timeout_seconds
            )
        except RuntimeError as e:
            if "timeout" in str(e).lower():
                raise _OcrPageTimeoutError(str(e)) from e
            raise
        return text, _ocr_clock() - started


def _pixel_count(image: Any) -> int:
    """Width x height from the image header (Pillow reads it without decoding)."""
    width, height = getattr(image, "size", (0, 0))
    return int(width) * int(height)


def _extract_image_text(content: bytes, original_filename: str) -> str:
    """Extract text from an image via Tesseract OCR with graceful fallback (#61, #120).

    Accepts any Pillow-decodable still image the registry routes to
    ``image_ocr`` (PNG, JPEG, WebP, TIFF, BMP). OCR is an optional
    capability (requires the ``ocr`` extra plus the ``tesseract`` system
    binary). When OCR is not installed -- the libraries are missing or the
    tesseract binary is missing -- or the image simply contains no readable
    text, this returns a minimal placeholder instead of raising, so a
    deployment without the OCR extra can still ingest images.

    #428: when OCR IS installed but fails (corrupt/undecodable image,
    tesseract error), this raises a non-retryable ``ApplicationError``
    (``ImageOcrFailed``) so the document is marked ``failed`` with the cause,
    instead of being indexed as ``processed`` with only the placeholder.
    ``MemoryError`` propagates unchanged (#206).

    Bounds (#432, settings ``OCR_*``): each page gets a tesseract timeout,
    the document gets a total OCR time budget, an image/page larger than
    ``OCR_MAX_IMAGE_PIXELS`` is never decoded, and at most
    ``OCR_MAX_CONCURRENCY`` pages are OCR'd at once per process. In a
    multi-page TIFF a page that times out or is too large is kept as
    ``## Page N`` plus a ``[page N skipped: ...]`` marker and the other pages
    are kept; once the budget is spent the remaining pages are dropped with a
    ``[truncated: ...]`` notice. If that leaves no text at all -- or a
    single-frame image times out or is too large -- the document fails
    (``ImageOcrTimeout`` / ``ImageTooLarge``, non-retryable), per #428.

    Multi-page TIFF (#120): only when Pillow reports ``format == "TIFF"``
    and ``n_frames > 1``. Iterates frames via ``PIL.ImageSequence``, OCRs
    each page up to ``_MAX_IMAGE_OCR_PAGES``, and joins non-empty results
    with ``## Page N`` markers (same section-marker style as PPTX slides),
    followed by a truncation notice when pages were dropped by the cap.
    Animated non-TIFF formats (APNG, animated WebP) deliberately stay on
    the single-frame path -- frame iteration is for document pages, not
    animation frames. Single-frame images (PNG/JPEG/WebP/BMP, or a 1-page
    TIFF) keep the original bare-text return shape so existing PNG
    behavior is unchanged.

    Args:
        content: Raw image bytes.
        original_filename: Original filename, used in the fallback placeholder.

    Returns:
        OCR-extracted text, or a placeholder string when OCR yields nothing
        or is not installed.

    Raises:
        ApplicationError: ``ImageOcrFailed`` (non-retryable) when OCR is
            installed but the image cannot be decoded or OCR'd (#428).
    """
    placeholder = f"[image: {original_filename}, no text extracted]"

    try:
        import pytesseract
        from PIL import Image, ImageOps
    except ImportError:
        logger.warning(
            "OCR libraries not available (install the 'ocr' extra: pytesseract, pillow); "
            "returning placeholder for image",
            filename=original_filename,
        )
        return placeholder

    limits = _ocr_limits()
    semaphore = _get_ocr_semaphore(limits.max_concurrency)

    try:
        image = Image.open(io.BytesIO(content))
        n_frames = getattr(image, "n_frames", 1)
        # Gate multipage OCR to TIFF only. Pillow also sets n_frames > 1 for
        # animated WebP/APNG; OCRing those frames would burn CPU and emit
        # misleading ``## Page N`` markers for animation, not document pages.
        # getattr: test fakes (and odd Pillow objects) may omit ``format``.
        is_multipage_tiff = getattr(image, "format", None) == "TIFF" and n_frames > 1
        if is_multipage_tiff:
            from PIL import ImageSequence

            page_parts: list[str] = []
            any_text = False
            # Pages that were skipped (timeout / too large), and whether any
            # of them timed out -- decides the failure type if no text is left.
            skipped_pages = 0
            any_timeout = False
            budget_used = 0.0
            budget_notice = ""
            last_page = min(n_frames, _MAX_IMAGE_OCR_PAGES)
            for page_num, page in enumerate(ImageSequence.Iterator(image), start=1):
                if page_num > _MAX_IMAGE_OCR_PAGES:
                    logger.warning(
                        "Image OCR page cap reached; stopping further pages",
                        filename=original_filename,
                        page_cap=_MAX_IMAGE_OCR_PAGES,
                        total_frames=n_frames,
                    )
                    break
                remaining = limits.document_timeout_seconds - budget_used
                if remaining < 1:
                    # #432: per-document budget spent; keep what we have.
                    budget_notice = (
                        f"\n\n[truncated: OCR time budget of "
                        f"{limits.document_timeout_seconds}s reached; pages "
                        f"{page_num}-{last_page} of {n_frames} were not OCR'd]"
                    )
                    logger.warning(
                        "Image OCR time budget reached; stopping further pages",
                        filename=original_filename,
                        budget_seconds=limits.document_timeout_seconds,
                        next_page=page_num,
                    )
                    break
                pixels = _pixel_count(page)
                if pixels > limits.max_image_pixels:
                    # #432: never decode an oversized page; mark it and go on.
                    skipped_pages += 1
                    page_parts.append(
                        f"## Page {page_num}\n[page {page_num} skipped: {pixels} pixels "
                        f"exceeds OCR_MAX_IMAGE_PIXELS ({limits.max_image_pixels})]"
                    )
                    continue
                # The last page(s) may only get what is left of the budget.
                page_timeout = min(limits.page_timeout_seconds, math.ceil(remaining))
                try:
                    raw_text, elapsed = _ocr_page(
                        pytesseract,
                        ImageOps,
                        page,
                        timeout_seconds=page_timeout,
                        semaphore=semaphore,
                    )
                except _OcrPageTimeoutError:
                    # #432: keep earlier (and later) pages; mark this one.
                    skipped_pages += 1
                    any_timeout = True
                    budget_used += page_timeout
                    logger.warning(
                        "Image OCR page timed out; skipping page",
                        filename=original_filename,
                        page=page_num,
                        timeout_seconds=page_timeout,
                    )
                    page_parts.append(
                        f"## Page {page_num}\n[page {page_num} skipped: "
                        f"OCR timed out after {page_timeout}s]"
                    )
                    continue
                budget_used += elapsed
                page_text = raw_text.strip()
                if page_text:
                    any_text = True
                    page_parts.append(f"## Page {page_num}\n{page_text}")
                else:
                    page_parts.append(f"## Page {page_num}")
            notice = budget_notice
            if n_frames > _MAX_IMAGE_OCR_PAGES:
                notice += (
                    f"\n\n[truncated: only the first {_MAX_IMAGE_OCR_PAGES} "
                    f"of {n_frames} pages were OCR'd]"
                )
            if not any_text:
                if skipped_pages or budget_notice:
                    # #428 + #432: nothing was extracted AND some pages were
                    # never read -- that is a failure, not a "no text" image.
                    if any_timeout or budget_notice:
                        raise _ocr_timeout_error(original_filename, limits)
                    raise _image_too_large_error(original_filename, limits)
                logger.warning(
                    "OCR produced no text for multi-page image; returning placeholder",
                    filename=original_filename,
                )
                return placeholder + notice
            return "\n\n".join(page_parts) + notice

        # Single frame: check the header size before anything is decoded.
        if _pixel_count(image) > limits.max_image_pixels:
            raise _image_too_large_error(original_filename, limits, _pixel_count(image))
        try:
            text, _elapsed = _ocr_page(
                pytesseract,
                ImageOps,
                image,
                timeout_seconds=min(limits.page_timeout_seconds, limits.document_timeout_seconds),
                semaphore=semaphore,
            )
        except _OcrPageTimeoutError:
            raise _ocr_timeout_error(original_filename, limits) from None
    except pytesseract.TesseractNotFoundError:
        logger.warning(
            "Tesseract binary not found; install the 'tesseract-ocr' system package. "
            "Returning placeholder for image",
            filename=original_filename,
        )
        return placeholder
    except MemoryError:
        # OOM must stay visible/retryable, never look like a bad file (#206).
        raise
    except ApplicationError:
        # Already a deliberate, classified failure from the block above.
        raise
    except Exception as e:
        # #428: OCR is installed, so this is a real extraction failure (corrupt
        # or undecodable image, tesseract crash). Fail the document instead of
        # indexing the placeholder as if it were the image's content. Non-
        # retryable: the same bytes fail the same way on every attempt.
        logger.warning(
            "OCR failed for image; failing document",
            filename=original_filename,
            error=str(e),
        )
        raise ApplicationError(
            f"Image OCR extraction failed for '{original_filename}': {e}",
            type="ImageOcrFailed",
            non_retryable=True,
        ) from e

    if not text.strip():
        logger.warning(
            "OCR produced no text for image; returning placeholder",
            filename=original_filename,
        )
        return placeholder

    return str(text)


def _ocr_timeout_error(filename: str, limits: _OcrLimits) -> ApplicationError:
    """#432: OCR ran out of time before extracting any text.

    Non-retryable: a page that exceeds the limit once will exceed it again,
    and retrying would burn the same CPU two more times.
    """
    return ApplicationError(
        f"Image OCR extraction failed for '{filename}': OCR timed out before any "
        f"text was extracted (per-page limit {limits.page_timeout_seconds}s, "
        f"OCR_PAGE_TIMEOUT_SECONDS; per-document limit "
        f"{limits.document_timeout_seconds}s, OCR_DOCUMENT_TIMEOUT_SECONDS). "
        f"Split the file or raise the limits.",
        type="ImageOcrTimeout",
        non_retryable=True,
    )


def _image_too_large_error(
    filename: str, limits: _OcrLimits, pixels: int | None = None
) -> ApplicationError:
    """#432: image (or every page with content) exceeds the pixel cap."""
    size = f"{pixels} pixels " if pixels is not None else "pages "
    return ApplicationError(
        f"Image OCR extraction failed for '{filename}': {size}exceed "
        f"OCR_MAX_IMAGE_PIXELS ({limits.max_image_pixels}). Downscale the image "
        f"or raise OCR_MAX_IMAGE_PIXELS.",
        type="ImageTooLarge",
        non_retryable=True,
    )


def _extract_html_text(content: bytes) -> str:
    """Extract text from HTML content.

    Falls back to a raw text decode if BeautifulSoup is not available (bs4 is
    a core, non-optional dependency of this service, so this branch is
    defense-in-depth rather than an expected runtime path). Uses
    `_decode_text` (#117) rather than `errors="ignore"` so even this fallback
    never silently drops bytes.
    """
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(content, "html.parser")
        for element in soup(["script", "style"]):
            element.decompose()
        return soup.get_text(separator="\n", strip=True)
    except ImportError:
        logger.warning("beautifulsoup4 not available, falling back to raw decode")
        return _decode_text(content)


# ---------------------------------------------------------------------------
# #124 -- EML (RFC 822 email)
# ---------------------------------------------------------------------------


# Bounds on what one email can put in the document's metadata (#191).
_MAX_ATTACHMENT_NAMES = 100
_MAX_ATTACHMENT_NAME_CHARS = 255


def _eml_attachment_label(part: email.message.MIMEPart) -> str:
    """A human-readable label for an EML attachment part, used only to name
    what was elided -- never its content (#124).

    The sender chooses this string, so it goes to metadata and never into the
    searchable text (#191).
    """
    filename = part.get_filename()
    if filename:
        return filename
    if part.get_content_type() == "message/rfc822":
        # A forwarded/embedded email with no explicit filename -- label it
        # with its own Subject so it's still identifiable. Deliberately does
        # NOT look any deeper than this one header: #124 scopes nested
        # message/rfc822 parts to "first level only", and `_eml_attachments`
        # never opens one, so this function is not asked about its parts.
        try:
            nested = part.get_payload(0)
            # get_payload(0) is typed to possibly return a raw `str` (the
            # non-multipart-message case) as well as a Message -- only a
            # Message has headers to read `.get("Subject")` from.
            subject = nested.get("Subject") if isinstance(nested, email.message.Message) else None
        except (IndexError, AttributeError):
            subject = None
        return f"(embedded message: {subject})" if subject else "(embedded message)"
    return "(unnamed attachment)"


def _eml_attachments(
    part: email.message.MIMEPart, body: Any, in_alternative: bool = False
) -> Iterator[email.message.MIMEPart]:
    """Every part whose content is left out of the text, at any MIME depth.

    Mail clients nest attachments (Apple Mail puts them inside the HTML
    alternative), which ``iter_attachments`` does not look into. Skipped: other
    versions of the body, and images the HTML body shows inline. A forwarded
    message counts as one attachment and is not opened.
    """
    in_related = part.get_content_subtype() == "related"
    in_alternative = in_alternative or part.get_content_subtype() == "alternative"
    for child in part.iter_parts():
        # A multipart part can itself be the attachment, such as a saved message.
        if child.get_content_maintype() == "multipart" and not child.is_attachment():
            yield from _eml_attachments(child, body, in_alternative)
        elif child is body:
            continue
        elif not child.is_attachment() and (
            in_related or (in_alternative and child.get_content_maintype() == "text")
        ):
            continue
        else:
            yield child


def _clean_attachment_name(name: str) -> str:
    """Drop unprintable characters and bound the length.

    NUL and lone surrogates, which a crafted header can contain, would make
    PostgreSQL refuse the whole JSONB value and fail the document.
    """
    return "".join(c for c in name if c.isprintable())[:_MAX_ATTACHMENT_NAME_CHARS]


def _extract_eml_text(content: bytes, filename: str) -> ExtractedDocument:
    """Extract text from an RFC 822 (.eml) email message (#124).

    An email is a tree, not a document -- three deliberate decisions:

    1. Headers (From/To/Cc/Date/Subject) are what make an email citable and
       searchable for an AI agent reader, so they are ALWAYS emitted first,
       never dropped -- even when there is no body at all.
    2. Body: prefer the text/plain part; fall back to text/html run through
       the EXISTING `_extract_html_text` (no second bespoke HTML parser).
       `email.policy.default`'s `EmailMessage.get_content()` already decodes
       quoted-printable/base64 Content-Transfer-Encoding and any declared
       charset for us -- no manual decode step needed here.
    3. Attachments (v1): NOT extracted. The text ends with their count, so an
       agent knows content was elided; their names go to metadata as
       ``{"attachments": {"count": N, "names": [...]}}``. A name is chosen by
       the sender and can read like a statement, so in the text it could be
       retrieved as something the email said (#191). The key is written even
       for zero attachments, so re-ingesting replaces an older list. Nested
       message/rfc822 parts are not opened: an email forwarded as an
       attachment is listed by name but never recursed into for its own
       body/attachments (see `_eml_attachments`).

    Raises nothing on its own for a missing body or missing headers -- an
    email with truly no headers, body, or attachments extracts to an empty
    string, and the caller's existing empty-text guard
    (`_extract_text_inner`) is what turns that into the actual document
    failure. This keeps exactly one place responsible for "empty extraction
    is a hard failure" instead of duplicating that check here.
    """
    msg = email.message_from_bytes(content, policy=policy.default)

    header_lines = [
        f"{header}: {value}"
        for header in ("From", "To", "Cc", "Date", "Subject")
        if (value := msg.get(header))
    ]

    body_text = ""
    body_part = msg.get_body(preferencelist=("plain", "html"))
    if body_part is not None:
        raw_body = body_part.get_content()
        if body_part.get_content_type() == "text/html":
            # get_content() for text/html already returns a decoded str;
            # re-encode so the bytes-based HTML extractor can strip tags the
            # same way the html/epub/odt paths do.
            body_text = _extract_html_text(raw_body.encode("utf-8"))
        else:
            body_text = raw_body

    attachments = (
        [_eml_attachment_label(part) for part in _eml_attachments(msg, body_part)]
        if msg.is_multipart()
        else []
    )

    sections = []
    if header_lines:
        sections.append("\n".join(header_lines))
    if body_text.strip():
        sections.append(body_text.strip())
    if attachments:
        sections.append(f"[{len(attachments)} attachment(s) not extracted]")

    names = [_clean_attachment_name(name) for name in attachments[:_MAX_ATTACHMENT_NAMES]]
    return ExtractedDocument(
        text="\n\n".join(sections),
        metadata={"attachments": {"count": len(attachments), "names": names}},
    )


# ---------------------------------------------------------------------------
# Reading markup out of an uploaded ZIP container (EPUB, ODT)
# ---------------------------------------------------------------------------

# The upload size cap covers the compressed file only. These two budgets cover
# what comes out of it, summed over every markup member read from one document
# (a chapter listed twice in an EPUB spine counts twice).
#
# Bytes: far above a real book, whose markup is a few MB.
_MAX_ZIP_MARKUP_BYTES = 20_000_000
# Tags: parsed markup costs memory per element, not per byte.
_MAX_ZIP_MARKUP_TAGS = 1_000_000


class _ZipMarkupReader:
    """Reads markup members of one ZIP container within a shared budget.

    Counts the bytes that really come out of the decompressor, never the size
    the archive declares, which the uploader controls. Over budget is a
    non-retryable failure: the same bytes fail the same way every time.
    """

    def __init__(self, zf: zipfile.ZipFile, kind: str, filename: str) -> None:
        self._zf = zf
        self._kind = kind
        self._filename = filename
        self._bytes_left = _MAX_ZIP_MARKUP_BYTES
        self._tags_left = _MAX_ZIP_MARKUP_TAGS

    def read(self, name: str) -> bytes:
        """Return the member's bytes. Raises KeyError if it does not exist."""
        info = self._zf.getinfo(name)
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            # EPUB and ODF allow only these two, and `ZipExtFile.read(n)`
            # bounds the output of only these two.
            raise self._error("uses an unsupported compression method", "UnsupportedCompression")

        with self._zf.open(info) as member:
            data = member.read(self._bytes_left + 1)
        self._bytes_left -= len(data)
        self._tags_left -= data.count(b"<")
        if self._bytes_left < 0 or self._tags_left < 0:
            raise self._error("expands to more content than can be extracted", "ExpandedTooLarge")
        return data

    def _error(self, reason: str, error_type: str) -> ApplicationError:
        return ApplicationError(
            f"{self._kind.upper()} extraction failed: '{self._filename}' {reason}",
            type=f"{self._kind}{error_type}",
            non_retryable=True,
        )


# ---------------------------------------------------------------------------
# Checking an uploaded Office package (DOCX, XLSX, PPTX) before it is opened
# ---------------------------------------------------------------------------

# The Office libraries read every part they can reach into memory with no limit
# of their own, so the whole package is measured first, one block at a time.
_MAX_OFFICE_PARTS = 50_000
_MAX_OFFICE_BYTES = 200_000_000  # everything, pictures and embedded files included
_MAX_OFFICE_XML_BYTES = 100_000_000
# Elements plus attributes. A parsed tree costs memory and time for each one.
_MAX_OFFICE_XML_NODES = 3_000_000
# XLSX sheets and shared strings are read piece by piece, so they may hold more.
# The other parts of a workbook (styles, names) are read whole by much slower
# code, so they may hold less. Parts that are never read (pivot data, charts)
# count towards the size limits only.
_MAX_XLSX_SHEET_NODES = 6_000_000
_MAX_XLSX_OTHER_NODES = 2_000_000
# python-docx compares each relationship with every part it has read so far.
_MAX_DOCX_PART_LOOKUPS = 500_000_000

_OFFICE_BLOCK = 1 << 20
# Encodings that write markup in the same bytes as ASCII, NULs aside. OPC itself
# allows only UTF-8 and UTF-16.
_OFFICE_XML_ENCODING = re.compile(
    rb"utf-?(8|16|16le|16be)|(us-)?ascii|latin-?1|(iso-8859|windows|koi8|euc)-\w+"
    rb"|gb2312|gbk|gb18030|big5|shift_jis",
    re.IGNORECASE,
)
_XML_DECLARATION = re.compile(rb"<\?xml\s.*?\?>", re.DOTALL)
_XML_ENCODING = re.compile(rb"encoding\s*=\s*[\"']([^\"']*)")


def _office_error(kind: str, filename: str, reason: str, error_type: str) -> ApplicationError:
    return ApplicationError(
        f"{kind.upper()} extraction failed: '{filename}' {reason}",
        type=f"{kind}{error_type}",
        non_retryable=True,
    )


def _office_repeat_error(kind: str, filename: str, what: str) -> ApplicationError:
    return _office_error(kind, filename, f"lists the same {what} more than once", "RepeatedPart")


def _is_office_xml(head: bytes) -> bool:
    """Whether a part that starts with `head` could be parsed as XML.

    Decided by content: a part's name and declared type are the uploader's.
    """
    start = head.replace(b"\0", b"").lstrip(b"\xef\xbb\xbf\xfe\xff \t\r\n")
    return not start or start.startswith((b"<", b"\x4c\x6f\xa7\x94"))


def _has_readable_encoding(head: bytes) -> bool:
    start = head.replace(b"\0", b"").lstrip(b"\xef\xbb\xbf\xfe\xff \t\r\n")
    if start.startswith(b"\x4c\x6f\xa7\x94"):  # "<?xml" in EBCDIC
        return False
    if not start.startswith(b"<?xml"):
        return True
    declaration = _XML_DECLARATION.match(start[:1024])
    if declaration is None:
        return False
    names = _XML_ENCODING.findall(declaration.group())
    return all(_OFFICE_XML_ENCODING.fullmatch(name) for name in names)


# What reading one damaged or encrypted part can raise. The Office libraries read
# parts the same way, so such a part fails for them too, or they never open it.
_UNREADABLE_PART = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError, ValueError)


def _office_too_large(kind: str, filename: str) -> ApplicationError:
    return _office_error(
        kind,
        filename,
        "expands to more content than can be extracted. Split it into smaller files and re-upload.",
        "ExpandedTooLarge",
    )


def _check_office_package(content: bytes, kind: str, filename: str) -> dict[str, int]:
    """Refuse an Office file that expands to more than can be read safely.

    `kind` is ``Docx``, ``Xlsx`` or ``Pptx``. Counts what really comes out of
    the decompressor, never the size the archive declares, which the uploader
    controls. A refusal is non-retryable: the same bytes fail every time. A file
    that is no readable ZIP is left to the library's own error handling.

    Returns the number of XML nodes in each part. For XLSX the caller limits
    them, because only some parts of a workbook are read.
    """
    nodes: dict[str, int] = {}
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except _UNREADABLE_PART:
        return nodes

    too_large = _office_too_large(kind, filename)
    with zf:
        members = zf.infolist()
        if len(members) > _MAX_OFFICE_PARTS:
            raise too_large
        bytes_left = _MAX_OFFICE_BYTES
        xml_bytes_left = _MAX_OFFICE_XML_BYTES
        nodes_left = _MAX_OFFICE_XML_NODES
        relationships = 0

        for info in members:
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                # OPC allows only these two, and only these two have an output
                # that `ZipExtFile.read(n)` bounds.
                raise _office_error(
                    kind,
                    filename,
                    "uses an unsupported compression method",
                    "UnsupportedCompression",
                )
            try:
                with zf.open(info) as member:
                    is_xml: bool | None = None
                    tail = b""
                    while block := member.read(_OFFICE_BLOCK):
                        bytes_left -= len(block)
                        if is_xml is None:
                            is_xml = _is_office_xml(block)
                            if is_xml and not _has_readable_encoding(block):
                                raise _office_error(
                                    kind,
                                    filename,
                                    "uses an unsupported encoding",
                                    "UnsupportedEncoding",
                                )
                        if is_xml:
                            xml_bytes_left -= len(block)
                            text = tail + (block.replace(b"\0", b"") if b"\0" in block else block)
                            tail = text[-1:]
                            # Every element ends in one "</" or "/>", and every
                            # attribute has two quotes. "<!" and "<?" start
                            # comments and instructions, which cost as much.
                            found = (
                                text.count(b"</")
                                + text.count(b"/>")
                                + text.count(b"<!")
                                + text.count(b"<?")
                                + (text.count(b'"') + text.count(b"'")) // 2
                            )
                            nodes[info.filename] = nodes.get(info.filename, 0) + found
                            if kind != "Xlsx":
                                nodes_left -= found
                            if info.filename.endswith(".rels"):
                                relationships += found
                        if min(bytes_left, xml_bytes_left, nodes_left) < 0:
                            raise too_large
            except _UNREADABLE_PART:
                continue

        # A relationship is at least four nodes: the element, Id, Type, Target.
        if kind == "Docx" and relationships // 4 * len(members) > _MAX_DOCX_PART_LOOKUPS:
            raise too_large
    return nodes


def _open_xlsx(content: bytes, filename: str, nodes: dict[str, int]) -> Any:
    """``openpyxl.load_workbook(read_only=True, data_only=True)`` within limits.

    `nodes` is what `_check_office_package` returned. The checks sit in the
    reader itself because only it knows which part of the package plays which
    role: the uploader picks the names.
    """
    from openpyxl.chartsheet import Chartsheet
    from openpyxl.reader import excel

    too_large = _office_too_large("Xlsx", filename)

    class _LimitedReader(excel.ExcelReader):  # type: ignore[misc]
        def read_manifest(self) -> None:
            whole = {
                name
                for name in nodes
                if name.endswith(".rels")
                or name.startswith("docProps/")
                or name in ("[Content_Types].xml", "xl/styles.xml", "xl/theme/theme1.xml")
            }
            self._whole = sum(nodes[name] for name in whole)
            if self._whole > _MAX_XLSX_OTHER_NODES:
                raise too_large
            super().read_manifest()

        def read_strings(self) -> None:
            self._streamed = 0
            strings = self.package.find(excel.SHARED_STRINGS)
            if strings is not None:
                self._streamed = nodes.get(strings.PartName[1:], 0)
            if self._streamed > _MAX_XLSX_SHEET_NODES:
                raise too_large
            super().read_strings()

        def read_workbook(self) -> None:
            workbook = excel._find_workbook_part(self.package).PartName[1:]
            if self._whole + nodes.get(workbook, 0) > _MAX_XLSX_OTHER_NODES:
                raise too_large
            super().read_workbook()

        def read_worksheets(self) -> None:
            seen: set[str] = set()
            for _, rel in self.parser.find_sheets():
                if rel.target in seen:
                    raise _office_repeat_error("Xlsx", filename, "sheet")
                seen.add(rel.target)
                self._streamed += nodes.get(rel.target, 0)
            if self._streamed > _MAX_XLSX_SHEET_NODES:
                raise too_large
            super().read_worksheets()

        def read_chartsheet(self, sheet: Any, rel: Any) -> None:
            # A chart sheet has no cells to extract. It only keeps its place.
            chartsheet = Chartsheet(parent=self.wb, title=sheet.name)
            self.wb._add_sheet(chartsheet)

    # External links hold cached copies of other workbooks, which are not used.
    reader = _LimitedReader(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    reader.read()
    return reader.wb


# ---------------------------------------------------------------------------
# #125 -- EPUB (reuses the HTML extraction path)
# ---------------------------------------------------------------------------

# XML namespaces used by the EPUB Open Container Format / Open Packaging
# Format specs -- needed to find the rootfile (container.xml) and to query
# the manifest/spine (content.opf) with ElementTree's namespace-qualified
# `find`/`findall`.
_EPUB_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_EPUB_OPF_NS = {"opf": "http://www.idpf.org/2007/opf"}


def _extract_epub_text(content: bytes, filename: str) -> str:
    """Extract EPUB chapter text in spine (reading) order (#125).

    An EPUB is a ZIP of XHTML documents plus a manifest/spine describing
    their reading order -- this REUSES the existing `_extract_html_text`
    for each chapter rather than writing a second HTML parser, per the
    issue's explicit contract. Spine order (not zip member order) is what
    determines chapter order: `content.opf`'s `<spine>` element is the
    single source of truth for reading sequence, resolved via
    `META-INF/container.xml` -> `content.opf` -> `<manifest>` (id -> href)
    -> `<spine>` (ordered idrefs).

    Failure paths (never a crash, always a non-retryable ApplicationError):
    - Corrupt zip.
    - Missing/unparseable META-INF/container.xml or content.opf.
    - No spine items at all (nothing to determine chapter order from).
    - DRM/encrypted EPUB, signalled by the standard
      META-INF/encryption.xml manifest -- its mere presence means the
      referenced resources cannot be read as plain XHTML, so this is
      checked and rejected BEFORE attempting to parse any chapter.
    - Markup that expands past the `_ZipMarkupReader` budget.

    All of these failure sites below raise a non-retryable ``ApplicationError``
    rather than a bare exception (#206, same reasoning already applied to
    PDF/JSON/XLSX/PPTX/DOCX in this module -- see `_extract_pdf_text`):
    every one is a pure function of `content`'s bytes, so it fails
    identically on all of Temporal's default 3 retry attempts. Every except
    clause here is scoped to a NARROW exception type
    (`zipfile.BadZipFile`/`KeyError`/`ET.ParseError`), never a broad
    `except Exception` -- so a `MemoryError` from a pathological zip central
    directory or an oversized XML part is never caught here and propagates
    completely unconverted, same discipline `_extract_pdf_text` established
    for its own construction-only wrap (#195 review follow-up). The chapter
    loop below is likewise unwrapped, for the same reason PDF's page loop
    and XLSX's row loop are: a per-chapter failure discovered lazily (e.g.
    `_extract_html_text` OOMing on one pathological chapter) must stay
    retryable, not be swept into `non_retryable=True` by a catch-all around
    the whole loop.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is not a valid EPUB (corrupt zip archive): {e}",
            type="EpubCorruptZip",
            non_retryable=True,
        ) from e

    try:
        names = zf.namelist()
    except zipfile.BadZipFile as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is not a valid EPUB "
            f"(corrupt zip central directory): {e}",
            type="EpubCorruptZip",
            non_retryable=True,
        ) from e

    if "META-INF/encryption.xml" in names:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is a DRM-protected/encrypted "
            f"EPUB and cannot be extracted.",
            type="EpubDrmProtected",
            non_retryable=True,
        )

    reader = _ZipMarkupReader(zf, "Epub", filename)
    try:
        container_xml = reader.read("META-INF/container.xml")
    except KeyError as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is not a valid EPUB: "
            f"missing META-INF/container.xml",
            type="EpubMissingContainerXml",
            non_retryable=True,
        ) from e

    try:
        container_root = defusedxml.ElementTree.fromstring(container_xml)
    except (defusedxml.ElementTree.ParseError, DefusedXmlException) as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' has an unparseable META-INF/container.xml: {e}",
            type="EpubUnparseableContainerXml",
            non_retryable=True,
        ) from e

    rootfile = container_root.find(f".//{{{_EPUB_CONTAINER_NS}}}rootfile")
    if rootfile is None or "full-path" not in rootfile.attrib:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is not a valid EPUB: no rootfile declared",
            type="EpubNoRootfile",
            non_retryable=True,
        )
    opf_path = rootfile.attrib["full-path"]

    try:
        opf_xml = reader.read(opf_path)
    except KeyError as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' is not a valid EPUB: "
            f"declared content.opf '{opf_path}' is missing",
            type="EpubMissingContentOpf",
            non_retryable=True,
        ) from e

    try:
        opf_root = defusedxml.ElementTree.fromstring(opf_xml)
    except (defusedxml.ElementTree.ParseError, DefusedXmlException) as e:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' has an unparseable content.opf: {e}",
            type="EpubUnparseableContentOpf",
            non_retryable=True,
        ) from e

    # Manifest: item id -> its attributes (href, media-type, properties).
    # `properties` carries EPUB3's "nav"/"cover-image" markers used below to
    # skip navigation and cover items.
    manifest = {
        item.attrib["id"]: item.attrib
        for item in opf_root.iterfind(".//opf:manifest/opf:item", _EPUB_OPF_NS)
        if "id" in item.attrib
    }

    spine_items = opf_root.findall(".//opf:spine/opf:itemref", _EPUB_OPF_NS)
    if not spine_items:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' has no spine -- cannot determine reading order",
            type="EpubNoSpine",
            non_retryable=True,
        )

    # Resolve manifest hrefs relative to content.opf's own directory.
    opf_dir = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""

    # Chapters are keyed by their SPINE POSITION (1-based), not by how many
    # have been successfully extracted so far (#125 review blocker 1): a
    # skipped chapter must leave a gap, never shift every later chapter's
    # number down. Renumbering by success-count silently mislabels every
    # chapter after the first miss -- content loss reported as success, with
    # every downstream citation for the rest of the book pointing at the
    # wrong chapter.
    chapters: list[tuple[int, str]] = []
    for position, itemref in enumerate(spine_items, start=1):
        idref = itemref.attrib.get("idref", "")
        item = manifest.get(idref)
        if item is None:
            logger.warning(
                "EPUB spine references a manifest id that does not exist -- "
                "skipping this chapter, not renumbering the rest",
                filename=filename,
                idref=idref,
                spine_position=position,
            )
            continue
        properties = item.get("properties", "").split()
        if "nav" in properties or "cover-image" in properties:
            continue  # nav/cover items skipped per #125 -- not a loss, no warning needed
        if item.get("media-type") not in ("application/xhtml+xml", "text/html"):
            continue  # spine can reference non-markup resources; only chapters are extracted

        # Manifest hrefs are URL references (EPUB OPF spec): spaces and
        # non-ASCII characters are percent-encoded (e.g. "chapter%201.xhtml"
        # for a zip member literally named "chapter 1.xhtml"). Without
        # unquoting, reader.read() misses the real member and this chapter is
        # silently dropped (#125 review blocker 1).
        href = unquote(item.get("href", ""))
        try:
            chapter_bytes = reader.read(opf_dir + href)
        except KeyError:
            logger.warning(
                "EPUB manifest references a zip member that does not exist -- "
                "skipping this chapter, not renumbering the rest",
                filename=filename,
                href=href,
                spine_position=position,
            )
            continue

        chapter_text = _extract_html_text(chapter_bytes).strip()
        if not chapter_text:
            logger.warning(
                "EPUB chapter produced no extractable text -- skipping",
                filename=filename,
                href=href,
                spine_position=position,
            )
            continue

        heading = _epub_chapter_heading(chapter_bytes) or f"Chapter {position}"
        chapters.append((position, f"## {heading}\n\n{chapter_text}"))

    if not chapters:
        raise ApplicationError(
            f"EPUB extraction failed: '{filename}' has a spine but no chapter "
            f"produced any extractable text",
            type="EpubNoExtractableContent",
            non_retryable=True,
        )

    # `chapters` is already in spine (reading) order because the loop above
    # walks `spine_items` in order and only ever appends -- no re-sort
    # needed. The tuple's position element exists for the log lines above,
    # not for reordering here.
    return "\n\n".join(text for _position, text in chapters)


def _epub_chapter_heading(chapter_bytes: bytes) -> str | None:
    """The chapter's own `<title>` or first `<h1>` text, if present --
    preferred over a generic "Chapter N" label so the markdown heading
    carries real information (#125 review blocker 1). Returns None if
    neither exists (or bs4 is unavailable), letting the caller fall back to
    the chapter's spine position.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None

    soup = BeautifulSoup(chapter_bytes, "html.parser")
    for tag_name in ("title", "h1"):
        tag = soup.find(tag_name)
        if tag is not None:
            text = tag.get_text(strip=True)
            if text:
                return text
    return None


# ---------------------------------------------------------------------------
# #126 -- RTF and ODT (two distinct formats, two distinct code paths)
# ---------------------------------------------------------------------------


def _extract_rtf_text(content: bytes, filename: str) -> str:
    """Extract text from RTF content via `striprtf` (#126).

    RTF is a control-word format, not XML/ZIP -- kept in its own function
    (not sharing code with `_extract_odt_text` below) so RTF's control-word
    parsing and ODT's zip/XML handling never bleed together.
    `striprtf.rtf_to_text` already handles arbitrarily nested control-word
    groups correctly (that's the whole point of the library), so no bespoke
    nesting logic is needed here.

    Raises:
        ApplicationError (non_retryable=True): striprtf is not installed
            (deterministic per worker/image -- same
            ``MissingExtractionDependency`` reasoning as every other missing
            -library case in this module), `rtf_to_text` cannot parse
            `content` at all, or parsing yields no non-whitespace text. All
            three are deterministic given fixed `content` bytes (#206, same
            fix shape as PDF/JSON/XLSX/PPTX/DOCX above) -- a bare
            `RuntimeError` here was retried 3x by Temporal's default
            RetryPolicy for an outcome already known at attempt 1.

            The try/except around `rtf_to_text` is scoped to ONLY that call
            -- matching `_extract_pdf_text`'s construction-only wrap -- and
            explicitly re-raises `MemoryError` before falling through to the
            broad `except Exception` (#195 review follow-up): a
            load-dependent OOM parsing a pathological/deeply-nested RTF must
            stay retryable, never be reclassified as non-retryable by a
            catch-all.
    """
    try:
        from striprtf.striprtf import rtf_to_text
    except ImportError as e:
        raise ApplicationError(
            "striprtf not available for RTF extraction",
            type="MissingExtractionDependency",
            non_retryable=True,
        ) from e

    # RTF is a control-word format where non-ASCII text is escaped inline
    # (\'hh hex escapes, \uNNNN unicode control words) rather than encoded
    # directly in the byte stream. latin-1 is used here purely as a
    # lossless byte<->str round trip (maps all 256 byte values 1:1, so it
    # never raises) -- striprtf resolves the ACTUAL characters from those
    # escapes during parsing, not from this decode step.
    raw_text = content.decode("latin-1")

    try:
        # striprtf ships no type stubs, so its return is untyped `Any` to
        # mypy -- str(...) is a no-op at runtime (rtf_to_text always returns
        # a str) but gives the function's own `-> str` signature a real
        # guarantee instead of just trusting an untyped third party.
        text = str(rtf_to_text(raw_text))
    except MemoryError:
        # Load-dependent, not a property of the bytes -- must stay
        # retryable (see the docstring above). Never reclassified as
        # non_retryable.
        raise
    except Exception as e:
        raise ApplicationError(
            f"RTF extraction failed: could not parse '{filename}' "
            f"({type(e).__name__}: {e}). The file may be corrupt or not "
            f"actually RTF despite its declared type.",
            type="RtfParseFailed",
            non_retryable=True,
        ) from e

    if not text.strip():
        raise ApplicationError(
            f"RTF extraction failed: '{filename}' produced no extractable text from RTF content",
            type="RtfNoExtractableText",
            non_retryable=True,
        )
    return text


# ODF (OpenDocument Format) namespaces used by content.xml.
_ODF_OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_ODF_TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"

# Subtrees whose text must NOT be indexed as current document content
# (#126 review blocker 2). content.xml is NOT "just another XML dialect
# with human text inside element bodies" -- it is a real, structured format
# with constructs that carry text an agent must never see as-is:
#   - text:tracked-changes holds DELETED text kept for revision history,
#     not the document's current content.
#   - office:annotation is a PRIVATE reviewer comment (and its dc:creator
#     child is the reviewer's NAME) attached inline to the body, not part
#     of the document itself.
# Indexing either indistinguishably from real content lets a retrieval
# agent cite retracted text as current fact, or surface a private review
# comment (and who wrote it) to anyone with read access to the chunk.
_ODF_EXCLUDED_TAGS = frozenset(
    {
        f"{{{_ODF_TEXT_NS}}}tracked-changes",
        f"{{{_ODF_OFFICE_NS}}}annotation",
    }
)

# Paragraph-level tags: text after one of these ends a line in the
# extracted output, mirroring how a word processor renders them.
_ODF_PARAGRAPH_TAGS = frozenset({f"{{{_ODF_TEXT_NS}}}p", f"{{{_ODF_TEXT_NS}}}h"})

# ODF represents runs of literal spaces/tabs as dedicated elements instead
# of raw whitespace in the XML text (which XML would otherwise collapse) --
# text:s optionally repeats via a text:c count attribute, text:tab is a
# single tab stop. Stripping these tags without substituting real
# whitespace merges adjacent words together; naively treating every tag
# boundary as a newline (the previous bs4-based approach) instead SPLIT one
# paragraph's words across several lines (#126 review blocker 2 secondary
# defect: "Word with spacing" indexed as three lines).
_ODF_SPACE_TAG = f"{{{_ODF_TEXT_NS}}}s"
_ODF_TAB_TAG = f"{{{_ODF_TEXT_NS}}}tab"
# Longer runs of spaces are cut to this; the width carries no meaning in text.
_MAX_ODF_SPACE_RUN = 100


def _odf_extract_text(element: Any) -> list[str]:
    """Recursively collect real body text fragments from an ODF element
    tree, in document order -- excluding `_ODF_EXCLUDED_TAGS` subtrees
    entirely and translating whitespace elements to literal whitespace
    (#126 review blocker 2). A paragraph/heading element's fragments end
    with a newline; everything else concatenates inline.
    """
    if element.tag in _ODF_EXCLUDED_TAGS:
        return []  # skip the whole subtree -- tracked changes / annotations

    if element.tag == _ODF_SPACE_TAG:
        # text:c (the repeat count) is itself namespaced -- prefixed XML
        # attributes carry their prefix's namespace, unlike unprefixed ones.
        count = int(element.get(f"{{{_ODF_TEXT_NS}}}c", "1") or "1")
        return [" " * min(count, _MAX_ODF_SPACE_RUN)]
    if element.tag == _ODF_TAB_TAG:
        return ["\t"]

    fragments: list[str] = []
    if element.text:
        fragments.append(element.text)
    for child in element:
        fragments.extend(_odf_extract_text(child))
        if child.tail:
            fragments.append(child.tail)
    if element.tag in _ODF_PARAGRAPH_TAGS:
        fragments.append("\n")
    return fragments


def _extract_odt_text(content: bytes, filename: str) -> str:
    """Extract text from an ODT (OpenDocument Text) `content.xml` (#126).

    ODT is a ZIP container like DOCX/EPUB, but text extraction only needs
    its `content.xml` member -- read via stdlib `zipfile`, then walked with
    stdlib `ElementTree` (no odfpy dependency needed, per the #126
    contract), ODF-STRUCTURE-AWARE rather than a generic tag-strip: real
    ODF documents carry revision-history and reviewer-comment text that must
    never be indexed as current content (see `_odf_extract_text`). Kept in
    its own function (not sharing code with `_extract_rtf_text` above) so
    ODT's zip/XML handling and RTF's control-word parsing never bleed
    together.

    Raises:
        ApplicationError (non_retryable=True): the zip cannot be opened or
            its central directory cannot be read, `content.xml` is missing
            (also the exact signal for a DOCX payload mislabeled as ODT --
            DOCX has `word/document.xml`, not `content.xml`, at its root),
            `content.xml` is unparseable XML, no `office:body/office:text`
            element exists, `content.xml` expands past the
            `_ZipMarkupReader` budget, or the walk yields no text at all. All are
            deterministic given fixed `content` bytes (#206, same fix shape
            as PDF/JSON/XLSX/PPTX/DOCX/EPUB above) -- a bare `RuntimeError`
            here was retried 3x by Temporal's default RetryPolicy for an
            outcome already known at attempt 1.

            Every except clause below is scoped to a NARROW exception type
            (`zipfile.BadZipFile`/`KeyError`/`ET.ParseError`), never a broad
            `except Exception` -- so a `MemoryError` (e.g. from a
            pathological zip central directory) is never caught here and
            propagates completely unconverted, same discipline
            `_extract_epub_text` above and `_extract_pdf_text` establish.
            `_odf_extract_text`'s recursive body walk below is likewise
            unwrapped, for the same reason.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as e:
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' is not a valid ODT (corrupt zip archive): {e}",
            type="OdtCorruptZip",
            non_retryable=True,
        ) from e

    try:
        content_xml = _ZipMarkupReader(zf, "Odt", filename).read("content.xml")
    except KeyError as e:
        # Also the exact signal for "extension says .odt but the zip is
        # actually a different OOXML/ZIP payload (e.g. DOCX)": a real ODT
        # always has content.xml at its root; DOCX has word/document.xml
        # instead, so this KeyError is a real, actionable contradiction.
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' is not a valid ODT: no "
            f"content.xml found in the archive (the file may be a different "
            f"ZIP-based format, e.g. DOCX, saved with an .odt extension)",
            type="OdtMissingContentXml",
            non_retryable=True,
        ) from e
    except zipfile.BadZipFile as e:
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' is not a valid ODT "
            f"(corrupt zip central directory): {e}",
            type="OdtCorruptZip",
            non_retryable=True,
        ) from e

    try:
        root = defusedxml.ElementTree.fromstring(content_xml)
    except (defusedxml.ElementTree.ParseError, DefusedXmlException) as e:
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' has an unparseable content.xml: {e}",
            type="OdtUnparseableContentXml",
            non_retryable=True,
        ) from e

    body = root.find(f".//{{{_ODF_OFFICE_NS}}}body/{{{_ODF_OFFICE_NS}}}text")
    if body is None:
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' is not a valid ODT: no "
            f"office:body/office:text found in content.xml",
            type="OdtMissingBody",
            non_retryable=True,
        )

    raw = "".join(_odf_extract_text(body))
    # Collapse to one non-empty, stripped line per paragraph/heading (mirrors
    # the previous get_text(separator="\n", strip=True) shape callers rely
    # on) -- text:s/text:tab whitespace inserted mid-line above survives
    # this since it isn't a newline.
    text = "\n".join(line.strip() for line in raw.splitlines() if line.strip())

    if not text:
        raise ApplicationError(
            f"ODT extraction failed: '{filename}' produced no extractable text from content.xml",
            type="OdtNoExtractableContent",
            non_retryable=True,
        )
    return text


def _extract_xml_text(content: bytes) -> str:
    """Extract text from XML content (#121) by reusing HTML's tag-stripping
    path verbatim, on the same stdlib `html.parser` BeautifulSoup backend.

    Deliberate parser choice, not an oversight: `html.parser` never resolves
    DTDs or external entities at all, so it carries no XXE / billion-laughs
    entity-expansion attack surface on untrusted uploaded content -- unlike
    a naive `xml.etree.ElementTree.parse` or an `lxml`-backed parser with
    entity resolution enabled. The trade-off is that it is not a strict,
    validating XML parser: malformed XML degrades to best-effort text
    extraction instead of raising, matching YAML/TOML's own "no parse step,
    still searchable" policy (`text_passthrough`) rather than hard-failing
    on a syntax error a human config author made. Attribute VALUES are
    dropped along with their tags -- only element text content survives
    `get_text()`, identical to HTML's existing behavior.

    bs4 warns (``XMLParsedAsHTMLWarning``) when it detects an ``<?xml ...?>``
    declaration being parsed by the HTML backend -- expected and harmless
    given the deliberate choice above, so warnings are suppressed for this
    call rather than left to print on every XML upload. Filtered by
    `simplefilter` (not importing the specific warning class) so this stays
    symmetric with `_extract_html_text`'s own defensive ``ImportError``
    handling -- bs4 IS a core dependency of this service today, but this
    function should degrade the same way that one does, not gain a harder
    unconditional import of its own.
    """
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _extract_html_text(content)


# ---------------------------------------------------------------------------
# #127: SRT / WebVTT subtitle transcript extraction
# ---------------------------------------------------------------------------

# Matches an SRT ("HH:MM:SS,mmm --> HH:MM:SS,mmm") or WebVTT
# ("HH:MM:SS.mmm --> HH:MM:SS.mmm") cue timestamp line. `search`ed against
# each line rather than `match`ed at position 0 so WebVTT's optional cue
# SETTINGS after the second timestamp (e.g. "align:start position:10%")
# don't need special-casing -- they simply trail the match untouched.
_TIMESTAMP_LINE_RE = re.compile(
    r"(\d{2}:\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[.,]\d{3})"
)

# A citation marker is re-inserted every Nth cue instead of every cue (which
# would pollute embeddings with a numeric timestamp token per line -- exactly
# the noise stripping cue numbers/timestamps was meant to remove) or never
# (which would make a transcript un-citable -- the whole reason a transcript
# beats a plain summary for an agent). 10 is a citable-but-not-noisy middle
# ground: roughly one marker per 20-60s of realistic dialogue-paced cues,
# close enough for an agent to locate a moment without scrubbing the entire
# file.
_TIMESTAMP_MARKER_EVERY_N_CUES = 10


def _timestamp_to_marker(timestamp: str) -> str:
    """Convert an 'HH:MM:SS[.,]mmm' cue timestamp to a coarse '[t=MM:SS]'
    citation marker (#127's exact proposed format).

    Hours fold into minutes (a 90-minute cue becomes "90:00", not
    "01:30:00") rather than adding a third conditional format -- #127 asks
    specifically for MM:SS, and a >99-minute source is an edge case this
    folding handles correctly without extra branching.
    """
    hours, minutes, seconds = timestamp.replace(",", ".").split(":")
    whole_seconds = seconds.split(".", 1)[0]
    total_minutes = int(hours) * 60 + int(minutes)
    return f"[t={total_minutes:02d}:{int(whole_seconds):02d}]"


def _parse_subtitle_cues(text: str) -> list[tuple[str, str]]:
    """Parse decoded SRT or WebVTT text into ``(start_timestamp, cue_text)``
    pairs, one function for both formats.

    Both share the same cue shape closely enough that one parser handles
    both: a block of lines separated by a blank line, one of which is a
    timestamp line (``_TIMESTAMP_LINE_RE`` accepts SRT's comma or WebVTT's
    dot decimal separator), optionally preceded by a cue number (SRT) or
    identifier (WebVTT), followed by one or more lines of cue text. A block
    with NO timestamp line -- WebVTT's ``WEBVTT`` header, a ``NOTE`` comment
    block, or any other non-cue content -- is simply not a cue and is
    skipped, no special-casing needed for either format's extra bookkeeping.
    """
    # Mixed line endings (bare \r, \r\n, \n in the same file -- real-world
    # subtitle files exported by different tools routinely mix these) must
    # not fragment a single cue's text across a phantom blank-line split, so
    # normalize once up front before splitting into blocks.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    cues: list[tuple[str, str]] = []
    for block in re.split(r"\n\s*\n", normalized):
        lines = [line for line in block.splitlines() if line.strip()]

        timestamp_line_index = None
        match = None
        for index, line in enumerate(lines):
            candidate = _TIMESTAMP_LINE_RE.search(line)
            if candidate is not None:
                timestamp_line_index, match = index, candidate
                break
        # The two are assigned together above, so `match is None` alone is the
        # real condition; the index test is what lets mypy narrow it to int.
        if match is None or timestamp_line_index is None:
            continue  # header / NOTE / cue-number-only / non-cue block

        cue_text = " ".join(lines[timestamp_line_index + 1 :]).strip()
        if cue_text:
            cues.append((match.group(1), cue_text))

    return cues


def _extract_subtitle_text(content: bytes, filename: str) -> str:
    """Extract prose from an SRT or WebVTT transcript (#127).

    Cue numbers and per-cue timestamp lines are stripped entirely -- pure
    retrieval noise, e.g. a ``00:00:04,500 --> 00:00:08,000`` line embeds as
    meaningless numeric tokens -- but a coarse ``[t=MM:SS]`` marker is
    reinserted every `_TIMESTAMP_MARKER_EVERY_N_CUES` cues (see that
    constant's comment) so an agent reading the extracted text can still
    cite roughly WHEN something was said. Timestamps are what makes a
    transcript citable evidence rather than an anonymous paraphrase; losing
    them entirely would make the extraction less useful to the end user
    (an AI agent) than the raw file, and keeping every single one would
    bury the actual spoken content in numeric noise -- this is the
    deliberate middle ground.

    Raises:
        ApplicationError (non_retryable=True): no cue has a recognizable
            timestamp line at all (#127 failure path) -- distinct from the
            generic "empty extraction" guard in `_extract_text_inner`: this
            is specifically "not a valid SRT/WebVTT file", not "a valid one
            that happened to be blank", so the message points at the actual
            problem. Deterministic given fixed `content` bytes (#206, same
            fix shape as PDF/JSON/XLSX/PPTX/DOCX/EPUB/RTF/ODT above) -- a
            bare `RuntimeError` here was retried 3x by Temporal's default
            RetryPolicy for an outcome already known at attempt 1.

            Neither `_decode_text` nor `_parse_subtitle_cues` is wrapped in
            any try/except in this function, so a `MemoryError` from either
            (e.g. charset detection scanning a huge mis-encoded file)
            already propagates completely unconverted.
    """
    text = _decode_text(content)
    cues = _parse_subtitle_cues(text)

    if not cues:
        raise ApplicationError(
            f"Subtitle extraction failed: no subtitle cues with valid timestamps "
            f"found in {filename}. Expected at least one "
            "'HH:MM:SS,mmm --> HH:MM:SS,mmm' (SRT) or 'HH:MM:SS.mmm --> HH:MM:SS.mmm' "
            "(WebVTT) cue.",
            type="SubtitleNoCuesFound",
            non_retryable=True,
        )

    parts: list[str] = []
    for index, (start_timestamp, cue_text) in enumerate(cues):
        if index % _TIMESTAMP_MARKER_EVERY_N_CUES == 0:
            parts.append(_timestamp_to_marker(start_timestamp))
        parts.append(cue_text)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# #128: audio ASR behind optional `asr` extra (faster-whisper)
# ---------------------------------------------------------------------------

# Process-level singleton so every audio file does not re-download / re-load
# the Whisper weights (Sprint 0: warm load ~2s vs cold ~30s + download).
# Cleared in tests via `extract_module._asr_model = None`.
_asr_model = None
_asr_model_key: tuple[str, str, str] | None = None
_asr_model_lock = threading.Lock()

# One transcription at a time: each already uses several CPU threads, and a
# dedicated pool keeps queued audio from occupying the default to_thread pool.
# #429: the workflow schedules audio on its own task queue whose worker takes
# one activity at a time (src/temporal/task_queues.py), so audio normally
# waits on the Temporal server, not here. This pool still serialises any
# audio that reaches the main queue (histories from before #429).
_asr_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")

# #429: how often extract_text heartbeats while audio is queued or
# transcribing. The workflow sets heartbeat_timeout to 2 minutes for audio;
# Temporal's SDK also throttles sends, so this only needs to be well under it.
_ASR_HEARTBEAT_INTERVAL_SECONDS: float = 15.0


class _AsrProgress:
    """Transcription progress, written by the ASR thread, read by heartbeats.

    Plain attribute writes of immutable values; the heartbeat loop only
    needs a recent snapshot, not a consistent one.
    """

    def __init__(self) -> None:
        self.phase = "queued"
        self.segments = 0
        self.audio_seconds = 0.0
        # Set from the event loop on cancellation; polled by the ASR thread
        # between Whisper segments so a RUNNING transcription stops early.
        self.cancel_event = threading.Event()

    def start_transcribing(self) -> None:
        self.phase = "transcribing"

    def record_segment(self, end_seconds: float) -> None:
        """Called once per Whisper segment with the segment's end time."""
        self.segments += 1
        self.audio_seconds = float(end_seconds)

    def snapshot(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "segments": self.segments,
            "audio_seconds": self.audio_seconds,
        }


# Hands the current file's progress object to `_extract_audio_text` without
# changing the EXTRACTORS (content, filename) signature: the context is
# copied into the ASR thread by `_run_asr_with_heartbeat`.
_asr_progress_var: contextvars.ContextVar[_AsrProgress | None] = contextvars.ContextVar(
    "asr_progress", default=None
)


def _heartbeat(details: dict[str, Any]) -> None:
    """Send a Temporal heartbeat; a no-op outside an activity (tests, scripts)."""
    if activity.in_activity():
        activity.heartbeat(details)


def _is_audio_asr(input: ExtractTextInput) -> bool:
    """True when this file takes the ASR path (same resolution as the workflow)."""
    try:
        extractor = _resolve_extractor(input.content_type.lower(), input.original_filename)
    except Exception:  # noqa: BLE001 - unsupported types fail later with the real error
        return False
    return extractor is EXTRACTORS["audio_asr"]


async def _run_blocking_with_heartbeat(func: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking call on a thread, heartbeating until it finishes (#429)."""
    _heartbeat(_AsrProgress().snapshot())
    task = asyncio.ensure_future(asyncio.to_thread(func, *args))
    while True:
        done, _pending = await asyncio.wait({task}, timeout=_ASR_HEARTBEAT_INTERVAL_SECONDS)
        if done:
            return await task
        _heartbeat(_AsrProgress().snapshot())


async def _run_asr_with_heartbeat(
    extractor: Callable[[bytes, str], str | ExtractedDocument], content: bytes, filename: str
) -> str | ExtractedDocument:
    """Run the ASR extractor on its thread and heartbeat until it finishes (#429).

    Heartbeats start before the ASR thread picks the file up, so a file
    queued behind another transcription is still reported alive, and carry
    the per-segment progress the extractor records. They are sent from the
    event loop, so they prove the worker process is alive (a crashed worker
    is detected within heartbeat_timeout instead of the 60-minute
    StartToClose); a transcription stuck inside Whisper is still bounded by
    StartToClose and ASR_MAX_DURATION_SECONDS.
    """
    progress = _AsrProgress()
    token = _asr_progress_var.set(progress)
    try:
        ctx = contextvars.copy_context()
    finally:
        _asr_progress_var.reset(token)
    # First heartbeat before the file is handed to the ASR thread, so the
    # activity is reported alive (phase "queued") from the very start.
    _heartbeat(progress.snapshot())
    future = asyncio.get_running_loop().run_in_executor(
        _asr_executor, ctx.run, extractor, content, filename
    )
    try:
        while True:
            done, _pending = await asyncio.wait({future}, timeout=_ASR_HEARTBEAT_INTERVAL_SECONDS)
            if done:
                return await future
            _heartbeat(progress.snapshot())
    except asyncio.CancelledError:
        # Cancelling this coroutine alone leaves the queued executor job alive,
        # so cancelled audio would be transcribed later. Cancel removes it if
        # it has not started; a running Whisper call cannot be interrupted.
        progress.cancel_event.set()
        future.cancel()
        raise


# Coarse citation markers every N seconds of audio (time-based, not every
# Whisper segment — segment count varies wildly with speaking rate, while
# wall-clock buckets stay citable the same way #127's [t=MM:SS] markers are).
_ASR_MARKER_EVERY_SECONDS = 30


def _seconds_to_asr_marker(seconds: float) -> str:
    """Format a Whisper segment start (seconds) as ``[t=MM:SS]`` (#128).

    Matches #127's MM:SS shape: hours fold into minutes (90 min → ``90:00``).
    """
    total = max(0, int(seconds))
    minutes = total // 60
    secs = total % 60
    return f"[t={minutes:02d}:{secs:02d}]"


def _format_asr_transcript(
    segments,
    on_segment: Callable[[float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> str:
    """Join segment texts with a ``[t=MM:SS]`` marker every ~30s of audio.

    ``segments`` is faster-whisper's lazy generator: each item is decoded as
    it is pulled, so ``on_segment(end_seconds)`` fires as transcription
    progresses (#429 heartbeat details).
    """
    parts: list[str] = []
    last_bucket = -1
    for seg in segments:
        if should_stop is not None and should_stop():
            # Cancelled (#429): the caller discards this partial result.
            break
        if on_segment is not None:
            on_segment(float(getattr(seg, "end", 0.0) or 0.0))
        text = (getattr(seg, "text", None) or "").strip()
        if not text:
            continue
        start = float(getattr(seg, "start", 0.0) or 0.0)
        bucket = int(start // _ASR_MARKER_EVERY_SECONDS)
        if bucket != last_bucket:
            parts.append(_seconds_to_asr_marker(start))
            last_bucket = bucket
        parts.append(text)
    return " ".join(parts)


def _probe_audio_duration_seconds(path: str) -> float | None:
    """Best-effort duration via PyAV before Whisper runs (early cost guard).

    Returns None when duration cannot be read — caller falls back to
    ``TranscriptionInfo.duration`` after ``transcribe`` returns.
    """
    try:
        import av
    except ImportError:
        return None
    try:
        with av.open(path) as container:
            if container.duration is None:
                return None
            # container.duration is in av.time_base units (microseconds).
            # av.time_base is the int 1_000_000, so divide (not multiply).
            return float(container.duration) / float(av.time_base)
    except MemoryError:
        # OOM must stay visible/retryable, never look like "unknown duration" (#206).
        raise
    except Exception:
        return None


def _get_asr_model():
    """Lazy-load ``faster_whisper.WhisperModel`` once per process.

    Reloads if ``ASR_MODEL_SIZE`` / device / compute_type change (rare).
    """
    global _asr_model, _asr_model_key
    from src.config.settings import get_settings

    settings = get_settings()
    key = (settings.asr_model_size, settings.asr_device, settings.asr_compute_type)
    with _asr_model_lock:
        if _asr_model is not None and _asr_model_key == key:
            return _asr_model

        from faster_whisper import WhisperModel

        _asr_model = WhisperModel(
            settings.asr_model_size,
            device=settings.asr_device,
            compute_type=settings.asr_compute_type,
        )
        _asr_model_key = key
        return _asr_model


def _extract_audio_text(content: bytes, filename: str) -> str:
    """Extract text from audio via optional ASR, or return a placeholder (#128).

    Mirrors ``_extract_image_text`` (OCR): the ``asr`` extra
    (``faster-whisper``) is optional. When the library is missing, or
    transcription yields no text (e.g. silence), return
    ``[audio: <name>, transcription unavailable]`` so the document still
    flows through the pipeline instead of hard-failing.

    #428: when the extra IS installed but fails, raise instead of returning
    the placeholder, so the document is marked ``failed`` rather than
    ``processed``:

    - model load failure -> ``AsrModelLoadFailed``, retryable (a weights
      download or cache problem may clear on the next attempt);
    - transcription/decode failure (corrupt file) -> ``AudioTranscriptionFailed``,
      non-retryable (the same bytes fail the same way every time).

    Duration over ``ASR_MAX_DURATION_SECONDS`` raises a non-retryable
    ``ApplicationError`` (document fails with an actionable message) — never
    accept-then-garble a multi-hour recording. The cap is a compute guard, so
    it applies only when the ``asr`` extra is installed: without it nothing is
    decoded (PyAV ships with faster-whisper), and any length gets the
    placeholder.

    ``MemoryError`` is deliberately NOT caught -- an OOM must stay retryable
    / visible rather than look like a successful empty transcript (#206).

    Successful transcripts include coarse ``[t=MM:SS]`` markers every
    ``_ASR_MARKER_EVERY_SECONDS`` of audio.
    """
    placeholder = f"[audio: {filename}, transcription unavailable]"

    try:
        from faster_whisper import WhisperModel  # noqa: F401 — presence check
    except ImportError:
        logger.warning(
            "ASR libraries not available (install the 'asr' extra: faster-whisper); "
            "returning placeholder for audio",
            filename=filename,
        )
        return placeholder

    try:
        model = _get_asr_model()
    except MemoryError:
        raise
    except Exception as e:
        # #428: the extra is installed, so a load failure is a real failure,
        # not "ASR unavailable". Retryable on purpose: a failed weights
        # download or a transient cache/filesystem error can succeed next time.
        logger.warning(
            "ASR model load failed; failing extraction attempt",
            filename=filename,
            error=str(e),
        )
        raise ApplicationError(
            f"Audio extraction failed for '{filename}': ASR model could not be loaded: {e}",
            type="AsrModelLoadFailed",
            non_retryable=False,
        ) from e

    from src.config.settings import get_settings

    max_duration = get_settings().asr_max_duration_seconds

    # faster-whisper wants a filesystem path (or ndarray). Write a temp file
    # so we never require callers to stage audio themselves.
    import tempfile
    from pathlib import Path

    suffix = Path(filename).suffix.lower() or ".bin"
    tmp_path: str | None = None
    parts: list[str] = []
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        probed = _probe_audio_duration_seconds(tmp_path)
        if probed is not None and probed > max_duration:
            raise ApplicationError(
                f"Audio duration ({probed:.0f}s) exceeds the "
                f"{max_duration}s limit for '{filename}'. "
                f"Trim the recording or raise ASR_MAX_DURATION_SECONDS.",
                type="AudioDurationExceeded",
                non_retryable=True,
            )

        try:
            # #429: report progress to the heartbeat loop, when there is one.
            progress = _asr_progress_var.get()
            if progress is not None:
                progress.start_transcribing()
            segments, info = model.transcribe(tmp_path, beam_size=1)
            duration = getattr(info, "duration", None)
            if duration is not None and float(duration) > max_duration:
                raise ApplicationError(
                    f"Audio duration ({float(duration):.0f}s) exceeds the "
                    f"{max_duration}s limit for '{filename}'. "
                    f"Trim the recording or raise ASR_MAX_DURATION_SECONDS.",
                    type="AudioDurationExceeded",
                    non_retryable=True,
                )
            transcript = _format_asr_transcript(
                segments,
                on_segment=progress.record_segment if progress is not None else None,
                should_stop=progress.cancel_event.is_set if progress is not None else None,
            )
            if transcript:
                parts = [transcript]
        except ApplicationError:
            raise
        except MemoryError:
            raise
        except Exception as e:
            # #428: corrupt or undecodable audio. Fail the document with the
            # cause instead of indexing the placeholder as its content.
            logger.warning(
                "ASR transcription failed; failing document",
                filename=filename,
                error=str(e),
            )
            raise ApplicationError(
                f"Audio extraction failed for '{filename}': transcription error: {e}",
                type="AudioTranscriptionFailed",
                non_retryable=True,
            ) from e
    finally:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to remove ASR temp file", path=tmp_path)

    if not parts:
        logger.warning(
            "ASR produced no text for audio; returning placeholder",
            filename=filename,
        )
        return placeholder

    return parts[0]
