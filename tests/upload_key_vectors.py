"""Frozen vector table for the storage keys of uploads.

public-api names every upload; a workspace purge in ingestion deletes the files
whose key has that form. A purge cannot be undone, so both services must match
these literals. A one-sided change fails that service's CI.
"""

from __future__ import annotations

UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"

# (file name as uploaded, last part of the key)
FILE_NAMES: list[tuple[str, str]] = [
    ("report.pdf", "report.pdf"),
    ("safe-file_v2.CSV", "safe-file_v2.CSV"),
    ("Q1 report.pdf", "Q1_report.pdf"),
    ("a/b\\c.txt", "a_b_c.txt"),
    ("r\u00e9sum\u00e9\n.txt", "r_sum__.txt"),
    # What the upload route uses when the client sends no name.
    ("unnamed", "unnamed"),
    ("a" * 300 + ".txt", "a" * 255),
]

# What follows `<workspace_id>/` in keys that public-api never writes.
FOREIGN_KEYS: list[str] = [
    "report.pdf",
    f"{UUID}/Q1 report.pdf",
    f"{UUID}/r\u00e9sum\u00e9.txt",
    f"{UUID}/report.pdf\n",
    f"{UUID}/{'a' * 256}",
    f"{UUID}/",
    f"{UUID}/a/b.txt",
    f"{UUID.upper()}/report.pdf",
    f"2/{UUID}/report.pdf",
]
