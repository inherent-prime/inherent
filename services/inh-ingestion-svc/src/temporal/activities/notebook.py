"""Jupyter notebook (.ipynb) text extraction (#123).

Keeps what a reader would search for (prose, code, short text output) and
drops what only costs money to embed: images, HTML, widgets and other rich
output, and base64 data wherever it appears. Uses only the standard library.

Reads nbformat 4 (``cells``) and the older nbformat 2/3 (``worksheets``).
"""

import json
import re
from typing import Any

from temporalio.exceptions import ApplicationError

# One runaway print loop must not dominate the document's chunks.
_MAX_OUTPUT_CHARS = 2_000

# Base64 can hide in places that are otherwise kept: a `data:` URI in a
# markdown image, an encoded string in code, or a printed payload. Matches a
# data URI (also when wrapped over lines), three or more lines wrapped at the
# usual 64/76 columns, or a long unbroken run. The bare-run minimum is far above
# any hash, token or identifier.
_B64 = "[A-Za-z0-9+/]"
_FULL_LINE = rf"{_B64}{{64}}(?:{_B64}{{12}})?(?!{_B64})"
# The shorter last line of wrapped data. It must be complete base64 and fill its
# line (or end at a quote or bracket), so ordinary text below is not taken for it.
_LAST_LINE = (
    rf"\r?\n[ \t]*(?:(?:{_B64}{{4}})+(?:{_B64}{{2}}==|{_B64}{{3}}=)?|{_B64}{{2}}==|{_B64}{{3}}=)"
    r"(?=[ \t]*(?:\r?\n|\Z|[\"'`)>\\]))"
)
_BASE64_RE = re.compile(
    r"data:[\w.+/-]{0,100}(?:;[\w.+=-]{1,100}){0,5};base64,[A-Za-z0-9+/=_%-]*"
    rf"(?:(?<={_B64}{{20}})(?:\r?\n[ \t]*{_B64}{{40,}}(?=\r?\n))*(?:{_LAST_LINE})?)?"
    rf"|(?<!{_B64}){_FULL_LINE}(?:\r?\n[ \t]*{_FULL_LINE}){{2,}}(?:{_LAST_LINE})?"
    rf"|(?<!{_B64}){_B64}{{200,}}={{0,2}}",
    re.IGNORECASE,
)
_BASE64_PLACEHOLDER = "[base64 data removed]"

# Terminal colour codes, common in tracebacks and progress output.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# The language comes from the file, so only a plain name may reach the fence.
_LANGUAGE_RE = re.compile(r"[A-Za-z0-9+#._-]{1,30}")


def _invalid(reason: str) -> ApplicationError:
    """The same bytes fail the same way every time, so never retry."""
    return ApplicationError(
        f"Notebook extraction failed: {reason}. The file may be corrupt, "
        f"truncated, or not a Jupyter notebook.",
        type="NotebookParseFailed",
        non_retryable=True,
    )


def _text(value: Any) -> str:
    """Join a notebook text field, which is a string or a list of lines."""
    if value is None:
        return ""
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        value = "".join(value)
    if not isinstance(value, str):
        raise _invalid("a cell or output holds something other than text")
    # JSON can escape half a surrogate pair, which PostgreSQL cannot store.
    value = value.encode("utf-8", "replace").decode("utf-8")
    return _BASE64_RE.sub(_BASE64_PLACEHOLDER, value).strip("\r\n")


def _dicts(value: Any, what: str) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _invalid(f"{what} is not a list of objects")
    return value


def _cells(notebook: Any) -> list[dict]:
    if isinstance(notebook, dict):
        if "cells" in notebook:
            return _dicts(notebook["cells"], "'cells'")
        if "worksheets" in notebook:  # nbformat 2 and 3
            sheets = _dicts(notebook["worksheets"], "'worksheets'")
            return [cell for s in sheets for cell in _dicts(s.get("cells", []), "'cells'")]
    raise _invalid("it has neither 'cells' nor 'worksheets'")


def _language(notebook: dict) -> str:
    metadata = notebook.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    for section, key in (("language_info", "name"), ("kernelspec", "language")):
        info = metadata.get(section)
        name = info.get(key) if isinstance(info, dict) else None
        if name:
            return str(name)
    return ""


def _output_text(output: dict) -> str:
    """The plain-text form of one output, or "" when it has none."""
    if output.get("output_type") in ("error", "pyerr"):
        # The traceback repeats the source; the error itself is enough.
        text = f"{_text(output.get('ename'))}: {_text(output.get('evalue'))}"
    elif "data" in output:
        if not isinstance(output["data"], dict):
            raise _invalid("an output's 'data' is not an object")
        text = _text(output["data"].get("text/plain"))
    else:  # a stream, or any nbformat 3 output
        text = _text(output.get("text"))
    text = _ANSI_RE.sub("", text)
    if len(text) > _MAX_OUTPUT_CHARS:
        text = text[:_MAX_OUTPUT_CHARS] + "\n[output truncated]"
    return text


def extract_notebook_text(content: bytes) -> str:
    """Render a notebook as text with one "## " section per cell.

    The chunker splits "structured" text on "## " lines, so cells never share
    a chunk. A markdown cell that already opens with its own "## " heading
    keeps that heading instead of getting a "## Cell N" line above it.

    Raises:
        ApplicationError (non_retryable=True): not JSON, not a notebook, or a
            notebook with no text in it.
    """
    try:
        # RecursionError: deeply nested JSON. ValueError: bad syntax/encoding.
        notebook = json.loads(content)
    except (ValueError, RecursionError) as e:
        raise _invalid(f"it is not valid JSON ({e})") from e

    cells = _cells(notebook)
    default_language = _language(notebook)
    sections: list[str] = []
    for number, cell in enumerate(cells, start=1):
        kind = cell.get("cell_type")
        if not isinstance(kind, str) or not ("source" in cell or "input" in cell):
            raise _invalid(f"cell {number} has no type or no source")
        if kind != "code":
            text = _text(cell.get("source"))
            if not text.strip():
                continue
            if kind == "heading":  # nbformat 3
                text = f"## {text}"
            elif not text.startswith("## "):
                label = "markdown" if kind == "markdown" else "text"
                text = f"## Cell {number} ({label})\n{text}"
            sections.append(text)
            continue

        # nbformat 3 calls the source "input" and names the language per cell.
        code = _text(cell.get("source", cell.get("input")))
        outputs = [_output_text(o) for o in _dicts(cell.get("outputs", []), "'outputs'")]
        outputs = [text for text in outputs if text.strip()]
        if not code.strip() and not outputs:
            continue
        language = str(cell.get("language") or default_language)
        if not _LANGUAGE_RE.fullmatch(language):
            language = ""
        parts = [f"## Cell {number} (code)"]
        if code.strip():
            parts.append(f"```{language}\n{code}\n```")
        parts += [f"Output:\n{text}" for text in outputs]
        sections.append("\n".join(parts))

    if not sections:
        raise _invalid("it has no text in any cell")
    return "\n\n".join(sections)
