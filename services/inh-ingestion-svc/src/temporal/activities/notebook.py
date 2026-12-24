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
# markdown image, an encoded string in code, or a printed payload. This matches
# a data URI or a long unbroken run (far above any hash, token or identifier) on
# one line; `_drop_wrapped_base64` handles data wrapped over lines.
_BASE64_RE = re.compile(
    r"data:[\w.+/-]{0,100}(?:;[\w.+=-]{1,100}){0,5};base64,[A-Za-z0-9+/=_%-]*"
    r"|(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{200,}={0,2}",
    re.IGNORECASE,
)
# The usual line widths of wrapped base64 (PEM and MIME).
_WRAP_WIDTHS = (64, 76)
# A line that ends in a data URI, or in a run of exactly one of those widths.
_WRAP_START_RE = re.compile(
    r"(?:;base64,(?P<uri>[A-Za-z0-9+/_%-]+)"
    r"|(?<![A-Za-z0-9+/])(?P<bare>[A-Za-z0-9+/]{64}(?:[A-Za-z0-9+/]{12})?))(?=[ \t]*\r?\n)",
    re.IGNORECASE,
)
_WRAPPED_LINE_RE = re.compile(r"[ \t]*([A-Za-z0-9+/]+={0,2})(?:(?=[\"'`)>\\])|[ \t]*(?=\r?\n|\Z))")
# A SHA-256 digest is as wide as a line of base64.
_HEX_RE = re.compile(r"(?=.*[0-9])(?:[0-9a-f]+|[0-9A-F]+)")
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


def _looks_encoded(line: str) -> bool:
    """Whether a short last line is surely base64, and not a word, year or hash."""
    return len(line) % 4 == 0 and (
        line.endswith("=")
        or (len(line) >= 24 and all(re.search(c, line) for c in ("[a-z]", "[A-Z]", "[0-9]")))
    )


def _drop_wrapped_base64(value: str) -> str:
    """Remove base64 that is wrapped over lines.

    Data starts with a data URI, or with three lines of the same usual width.
    Only lines as wide as the one before continue it, plus a shorter last line.
    When a line could also be ordinary text, it is kept: a leftover scrap of
    base64 does less harm than a lost word.
    """
    kept: list[str] = []
    done = pos = 0
    while start := _WRAP_START_RE.search(value, pos):
        pos = start.end()
        first = start["uri"] or start["bare"]
        # The first line of a URI may be wrapped counting the text before the data.
        line_start = value.rfind("\n", 0, start.start()) + 1
        widths = {len(first)} | ({start.end() - line_start} if start["uri"] else set())
        full_lines = 0 if start["bare"] and _HEX_RE.fullmatch(first) else 1
        end = pos
        while full_lines and (newline := value.find("\n", end)) != -1:
            line = _WRAPPED_LINE_RE.match(value, newline + 1)
            if not line:
                break
            data = line[1]
            closed = value[line.end() : line.end() + 1] in tuple("\"'`)>\\")
            closes_uri = closed and bool(start["uri"])
            if len(data) in widths and len(data) >= 40 and not _HEX_RE.fullmatch(data):
                widths = {len(data)}
                full_lines += 1
                end = line.end()
                if data.endswith("=") or closed:
                    break
                continue
            wrapped = full_lines > 1 or any(width in _WRAP_WIDTHS for width in widths)
            if wrapped and len(data) < max(widths):
                if _looks_encoded(data) or (closes_uri and len(data) % 4 == 0):
                    end = line.end()
            break
        if end > pos and (start["uri"] or full_lines >= 3):
            # A URI's first line stays for `_BASE64_RE` to replace.
            kept.append(value[done : pos if start["uri"] else start.start()])
            if start["bare"]:
                kept.append(_BASE64_PLACEHOLDER)
            done = end
        pos = end
    return "".join(kept) + value[done:]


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
    return _BASE64_RE.sub(_BASE64_PLACEHOLDER, _drop_wrapped_base64(value)).strip("\r\n")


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
