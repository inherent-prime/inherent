"""configure_logging must reach loggers created at import time (#264).

Every module does `logger = get_logger(__name__)` before main() configures
logging. Run in a child process: structlog's configuration is global.
"""

import json
import os
import subprocess
import sys

_SCRIPT = """
from src.utils.logger import configure_logging, get_logger

logger = get_logger("some.module")
configure_logging("WARNING", json_format={json_format})
logger.info("below the level")


def check(api_key):
    raise RuntimeError("database down")


try:
    check("ink_" + "secret")
except RuntimeError:
    logger.warning("lookup failed", exc_info=True)
"""


def _run(json_format: bool) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT.format(json_format=json_format)],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_production_logs_are_json_with_level_and_traceback():
    lines = _run(json_format=True).splitlines()

    assert len(lines) == 1, lines  # the info line is below LOG_LEVEL
    entry = json.loads(lines[0])
    assert entry["message"] == "lookup failed"
    assert entry["severity"] == "WARNING"
    assert entry["logger"] == "some.module"
    assert "RuntimeError: database down" in entry["exception"]


def test_console_tracebacks_do_not_print_local_variables():
    output = _run(json_format=False)

    assert "below the level" not in output
    assert "some.module" in output
    assert "RuntimeError: database down" in output
    assert "ink_secret" not in output


def test_production_library_logs_are_json_too():
    """Uvicorn logs through the standard library, including unhandled errors."""
    script = """
import logging
from fastapi import FastAPI
from src.main import uvicorn_config
from src.utils.logger import configure_logging

configure_logging("INFO", json_format=True)
uvicorn_config(FastAPI())  # installs uvicorn's log handlers, if it has any
logging.getLogger("uvicorn.error").info("Started server process [%d]", 7)
try:
    raise RuntimeError("boom")
except RuntimeError:
    logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=os.environ | {"ENVIRONMENT": "production"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Started server process" not in result.stderr  # uvicorn's text goes there
    started, failed = map(json.loads, result.stdout.splitlines())

    assert (started["message"], started["severity"]) == ("Started server process [7]", "INFO")
    assert started["logger"] == "uvicorn.error"
    assert failed["severity"] == "ERROR"
    assert "RuntimeError: boom" in failed["exception"]
