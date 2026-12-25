# Supported file types

Every format Inherent accepts is declared once, as a `FileTypeSpec` entry in
[`FILE_TYPE_REGISTRY`](https://github.com/inherent-prime/inherent/blob/main/services/inh-contracts/src/inh_contracts/file_types.py)
(`services/inh-contracts`, shared by both services). REST upload validation,
the MCP `upload_document` tool's text-type allow-list, ingestion's extraction
dispatch, and the table below all derive from that one registry — none of
them maintain their own copy, so they cannot disagree about what "supported"
means (#117).

## Table

The table is generated from the registry, not hand-maintained. Regenerate it
after changing `FILE_TYPE_REGISTRY`:

```bash
uv run --project services/inh-contracts python scripts/generate_supported_formats.py
```

A CI test (`services/inh-public-api-svc/tests/unit/test_docs_sync.py`) fails
the build if this table and the registry ever disagree.

<!-- BEGIN GENERATED FILE TYPES TABLE (#117; run scripts/generate_supported_formats.py to refresh) -->

| Type | Extension(s) | MIME type(s) | Surfaces | Chunking hint | Extra required |
| --- | --- | --- | --- | --- | --- |
| txt | `.txt` | `text/plain` | rest + mcp | prose | — |
| markdown | `.md`, `.markdown` | `text/markdown` | rest + mcp | prose | — |
| csv | `.csv` | `text/csv` | rest + mcp | tabular | — |
| html | `.html`, `.htm` | `text/html` | rest + mcp | prose | — |
| pdf | `.pdf` | `application/pdf` | rest | prose | — |
| json | `.json` | `application/json` | rest | structured | — |
| docx | `.docx` | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | rest | prose | — |
| xlsx | `.xlsx` | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | rest | tabular | — |
| pptx | `.pptx` | `application/vnd.openxmlformats-officedocument.presentationml.presentation` | rest | structured | — |
| png | `.png` | `image/png` | rest | media | `ocr` |
| jpeg | `.jpg`, `.jpeg` | `image/jpeg` | rest | media | `ocr` |
| webp | `.webp` | `image/webp` | rest | media | `ocr` |
| tiff | `.tif`, `.tiff` | `image/tiff` | rest | media | `ocr` |
| bmp | `.bmp` | `image/bmp` | rest | media | `ocr` |
| eml | `.eml` | `message/rfc822` | rest | prose | — |
| epub | `.epub` | `application/epub+zip` | rest | prose | — |
| rtf | `.rtf` | `application/rtf`, `text/rtf` | rest | prose | — |
| odt | `.odt` | `application/vnd.oasis.opendocument.text` | rest | prose | — |
| yaml | `.yaml`, `.yml` | `application/yaml`, `text/yaml` | rest + mcp | structured | — |
| toml | `.toml` | `application/toml` | rest + mcp | structured | — |
| xml | `.xml` | `application/xml`, `text/xml` | rest + mcp | structured | — |
| code | `.py`, `.js`, `.ts`, `.tsx`, `.jsx`, `.go`, `.java`, `.rs`, `.c`, `.h`, `.cpp`, `.cs`, `.rb`, `.php`, `.swift`, `.kt`, `.scala`, `.sh`, `.sql`, `.r`, `.lua` | `text/x-python`, `application/javascript`, `text/javascript`, `application/typescript`, `text/x-go`, `text/x-java-source`, `text/x-rustsrc`, `text/x-csrc`, `text/x-chdr`, `text/x-c++src`, `text/x-csharp`, `text/x-ruby`, `text/x-php`, `text/x-swift`, `text/x-kotlin`, `text/x-scala`, `application/x-sh`, `text/x-sh`, `application/sql`, `text/x-sql`, `text/x-r-source`, `text/x-lua` | rest + mcp | code | — |
| srt | `.srt` | `application/x-subrip` | rest + mcp | prose | — |
| vtt | `.vtt` | `text/vtt` | rest + mcp | prose | — |
| mp3 | `.mp3` | `audio/mpeg`, `audio/mp3` | rest | prose | `asr` |
| wav | `.wav` | `audio/wav`, `audio/x-wav` | rest | prose | `asr` |
| m4a | `.m4a` | `audio/mp4`, `audio/x-m4a` | rest | prose | `asr` |
| ipynb | `.ipynb` | `application/x-ipynb+json` | rest + mcp | structured | — |

<!-- END GENERATED FILE TYPES TABLE -->

**Surfaces**: `rest` = `POST /v1/documents` accepts it. `rest + mcp` =
also accepted by the MCP `upload_document` tool (text-only by design — see
[MCP tools](mcp-tools.md)). Every binary format is REST-only: MCP tool
arguments are JSON strings, so raw bytes cannot cross that boundary.

**Chunking hint**: the strategy family the format-aware chunker uses for this
type (`prose`, `tabular`, `structured`, `media`).

**Extra required**: a pyproject optional-dependency group that must be
installed for extraction to produce real text instead of degrading. Today
the image OCR formats (`image/png`, `image/jpeg`, `image/webp`,
`image/tiff`, `image/bmp`) use `ocr` (pytesseract + Pillow, plus the
`tesseract` system binary) and audio (`audio/mpeg` / `audio/mp3`,
`audio/wav` / `audio/x-wav`, `audio/mp4` / `audio/x-m4a`) uses `asr`
(`faster-whisper`, opt-in, see #128): without the matching extra,
extraction falls back to a placeholder string instead of failing the
upload. With the extra installed, a failed extraction (corrupt or undecodable
file, OCR/ASR error) marks the document `failed` with the cause; it is never
indexed as a placeholder (#428).

## Size limits

`POST /v1/documents` rejects an upload over its format's cap with `400`.
The cap is the spec's `max_size_bytes`, or the global 50 MB when unset.

| Formats | Cap | Source |
| --- | --- | --- |
| mp3, wav, m4a | 50 MiB | `AUDIO_MAX_SIZE_BYTES` (#431) |
| Every other format | 50 MiB | Global `MAX_UPLOAD_SIZE_BYTES` |

EPUB and ODT files are ZIP archives, so ingestion also limits what they
expand to: 20 MB of markup and 1,000,000 tags per file, counted while reading.
A file over either limit is marked `failed` with the cause.

Audio has its own cap so raising the global cap never admits longer
recordings. How much audio fits in 50 MiB depends on the encoding:

| Encoding | Fits in 50 MiB |
| --- | --- |
| WAV, 16-bit 44.1 kHz stereo (CD) | ~5 min |
| WAV, 16-bit 16 kHz mono (speech) | ~27 min |
| MP3 / M4A, 128 kbps | ~55 min |
| MP3 / M4A, 64 kbps | ~1 h 49 min |
| MP3 / M4A, 32 kbps | ~3 h 38 min |

Duration is checked later, in ingestion: a recording longer than
`ASR_MAX_DURATION_SECONDS` (default 2 h) is accepted at upload, then the
document fails with `status=failed`. For long recordings, prefer mono speech
encodings (16 kHz WAV, or 32-64 kbps MP3/M4A) and split files over 2 h.

## Structure-preserving DOCX/PDF extraction (#389)

`docx` and `pdf` both stay in the `prose` chunking hint above, but their
extractors (`services/inh-ingestion-svc/src/temporal/activities/extract.py`)
no longer flatten the document into an unstructured blob of text:

- **DOCX** walks the body in document order — paragraphs and tables
  interleaved exactly as authored, not all paragraphs followed by all
  tables. Heading and Title styles stay plain lines of their own (no
  markdown `#`: DOCX is chunked as prose, and the marker measurably
  lowered retrieval recall). Automatic list/outline
  numbering (`w:numPr`, set directly on a paragraph or inherited from its
  style) is resolved through `numbering.xml` and rendered inline — e.g.
  `1.1 Scope of the service...`, `(a) the first case...` — via
  `src/temporal/activities/docx_numbering.py`, which supports the `decimal`,
  `lowerLetter`, `upperLetter`, `lowerRoman`, `upperRoman`, and `bullet`
  (rendered as `-`) number formats, falling back to `decimal` for anything
  else. Tables render as GitHub-flavoured markdown tables, with `|`
  escaped inside cells.
- **PDF** keeps pypdf's own per-page line breaks intact — a numbered
  heading line (`1.1 ...`) stays on its own line rather than running
  together with the text before or after it — and conservatively rejoins
  words split by a line-wrap hyphen (e.g. `informa-\ntion` ->
  `information`), without collapsing genuine line/paragraph structure.

Numbered-section documents (contracts, policies, specs, ...) are the
motivating case, but neither change is contract-specific: any DOCX using
built-in heading styles, automatic numbering, or tables, and any PDF with
numbered or lettered lines, benefits the same way.

## Email attachments (#191)

`.eml` attachments are not extracted. The indexed text ends with their count
(`[2 attachment(s) not extracted]`); the names are in the document's
`metadata`, returned by `GET /v1/documents/{id}` and MCP `get_document`:

```json
{"attachments": {"count": 2, "names": ["invoice.pdf", "notes.txt"]}}
```

The sender chooses these names, so treat them as untrusted text. At most 100
names of 255 characters are kept; `count` is the full number. Attachments are
counted at any nesting depth; a forwarded email counts as one, and images shown
inside an HTML body are not counted.

An `.eml` declared `text/plain` is still read as an email on REST. MCP refuses
`.eml` files, because it can only carry text. An email saved under another
extension, or declared as another text type, is indexed as given, attachment
names included.

## Jupyter notebooks (#123)

`.ipynb` files (nbformat 4, and the older nbformat 2/3 `worksheets` layout)
are read cell by cell. Each cell becomes its own section, so two cells never
share a chunk, unless the upload sets `chunking_strategy`, which ignores cells.

| Kept | Dropped |
| --- | --- |
| Markdown and raw cells, as written | Images, HTML, widgets and other rich output |
| Code cells, fenced with the notebook's language | Error tracebacks (the error name and message stay) |
| Printed output and `text/plain` results, up to 2,000 characters each | Base64 data anywhere: `data:` URIs, unbroken runs of 200+ characters, or three or more lines wrapped at 64/76 columns, replaced with `[base64 data removed]`. A short last line that could be ordinary text is kept |

An `.ipynb` uploaded as `application/json` is still treated as a notebook on
REST and MCP, and stored as `application/x-ipynb+json`. Any other declared type,
such as `text/plain`, is honored as given and indexes the raw JSON. A file that
is not a valid notebook, or has no text in any cell, ends as `status=failed`
with the reason, without retries.

## Validation at upload

An upload carries three independent signals: the declared `Content-Type`,
the filename, and the actual bytes. Beyond the MIME allow-list, #117 added
two cross-checks so a disagreement between any pair of these is caught
before anything is stored:

- **Bytes vs. declared type.** Binary formats are magic-byte sniffed against
  the declared `Content-Type`: the uploaded bytes must start with that
  format's real file signature, or the upload is rejected with
  `400 Bad Request`. Catches e.g. PNG bytes declared as `text/plain`, or a
  file declared `application/pdf` whose bytes aren't actually a PDF. Text
  formats have no binary signature of their own to check directly, but are
  still caught if their bytes match a *different* format's known signature.
  A format may have more than one legal signature, and any of them satisfies
  the sniff: TIFF has four — an `II` (little-endian) or `MM` (big-endian)
  byte-order mark followed by version 42 for classic TIFF or 43 for BigTIFF,
  so all four combinations are accepted under `image/tiff`. A container
  format can instead require several signatures at fixed positions: WebP is
  checked as a RIFF container, needing `RIFF` at bytes 0-3 *and* `WEBP` at
  bytes 8-11, so neither a RIFF-less file that merely contains the string
  `WEBP` nor a genuine RIFF file that is actually WAV or AVI is accepted as
  `image/webp`.
- **Filename vs. declared type.** A filename extension the registry
  recognizes (e.g. `.pdf`) must belong to the SAME type as the declared
  `Content-Type`, or the upload is rejected. Catches e.g. a file named
  `report.pdf` uploaded as `text/plain`, even when the bytes ARE valid plain
  text (so the byte-level sniff above has nothing to object to). An
  extension the registry does not recognize (or no extension at all) is not
  treated as evidence of anything — `Content-Type` stays authoritative for
  formats #117 doesn't cover yet.

Between the two checks, any pairwise disagreement among {declared type,
filename, bytes} is caught by at least one of them.

**Junk file names (#162).** Files an operating system or Office creates on its
own are refused by name on REST (`400`), MCP and the CLI, with the same reason:
`.DS_Store`, `Thumbs.db`, `desktop.ini` (any letter case), and names starting
with `._` (macOS metadata) or `~$` (Office lock files). Nothing is stored. The
list is fixed; there are no per-workspace rules.

**Stored `content_type` label (#211).** A validated upload's `content_type`
is normally stored exactly as the client declared it. Exceptions are an
`.ipynb` file declared `application/json` (see
[Jupyter notebooks](#jupyter-notebooks-123)), an `.eml` file declared
`text/plain` (see [Email attachments](#email-attachments-191)), and a
GENERIC or absent declared type (`application/octet-stream`, or no header at
all) that only validated because the filename extension resolved it via the
fallback above: that carries no real information from the client, so the
stored label is rewritten to the resolved spec's specific MIME (e.g. a `.go`
file uploaded as `application/octet-stream` stores `text/x-go`, not
`application/octet-stream`) — matching what MCP's `upload_document` already
derives when its own `content_type` argument is omitted. A SPECIFIC declared
type is always preserved verbatim, including one the registry maps to a
different canonical MIME for that extension.

A content type reaching the ingestion extractor with no registry entry (or a
registry entry whose extractor isn't wired up) fails the document with a
clear `error_message` — there is no default "decode it as text and hope"
fallback. A format whose extraction needs an optional dependency that isn't
installed (image OCR via the `ocr` extra — PNG/JPEG/WebP/TIFF/BMP; audio
via the `asr` extra) degrades to a placeholder instead of failing, per that
format's `degradation` setting. Only a missing extra degrades: with the extra
installed, an OCR/ASR failure fails the document (#428).

**Legacy formats.** Legacy `application/msword` (.doc) and Outlook
`application/vnd.ms-outlook` (.msg) have no registry entry and are rejected
with a `400` naming the supported replacement (.docx / .eml) instead of the
generic allow-list. Legacy `application/vnd.ms-excel` (.xls) and
`application/vnd.ms-powerpoint` (.ppt) likewise have no registry entry and
also `400` — but since neither is a plain drop-in swap for its OOXML
successor, that rejection keeps the full allow-list and adds one sentence
naming the replacement (.xlsx / .pptx), rather than replacing the list
outright.

## Adding a new format

Landing support for a new type ([#118](https://github.com/inherent-prime/inherent/issues/118)
XLSX, [#119](https://github.com/inherent-prime/inherent/issues/119) PPTX, ...
— see the file-type backlog tracked from
[#117](https://github.com/inherent-prime/inherent/issues/117)) is:

1. One `FileTypeSpec` entry in `services/inh-contracts/src/inh_contracts/file_types.py`.
2. One extraction function + `EXTRACTORS` entry in
   `services/inh-ingestion-svc/src/temporal/activities/extract.py`.
3. Run `scripts/generate_supported_formats.py` to refresh this page.

REST validation, MCP exposure (if the type's `surfaces` include `mcp`),
extraction dispatch, and this doc all pick it up with no other edits.
