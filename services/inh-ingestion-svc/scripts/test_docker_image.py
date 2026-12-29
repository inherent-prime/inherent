"""Check a built ingestion image from the inside, without network access.

docker run --rm --network none -i IMAGE python - [--asr] < scripts/test_docker_image.py
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from importlib.util import find_spec

import pytesseract
from PIL import Image, ImageDraw, ImageFont

from src.api.app import _service_version
from src.main import __version__
from src.services.migrations import _migrations_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asr", action="store_true", help="Expect the speech recognition image")
    args = parser.parse_args()

    if not __debug__:
        raise RuntimeError("Assertions are disabled. Unset PYTHONOPTIMIZE to run these checks.")
    assert os.getuid() != 0, "Service must run as a non-root user"
    assert not os.access("src/main.py", os.W_OK), "Service can modify its own code"
    assert shutil.which("uv") is None, "Build tooling leaked into the runtime image"
    assert __version__ == _service_version() == version("inh-ingestion-svc")
    assert any(_migrations_dir().glob("*.sql")), "No SQL migrations in the image"
    # The venv has its own copy of src, without the migrations. Run from another
    # directory to prove that Python still imports the one in /app.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from src.services.migrations import _migrations_dir; assert _migrations_dir().is_dir()",
        ],
        cwd=tempfile.gettempdir(),
        check=True,
    )
    with tempfile.TemporaryFile(dir=os.environ["HF_HOME"]) as cache_file:
        cache_file.write(b"cache probe")

    # Real OCR needs pytesseract, the tesseract binary and its English data.
    image = Image.new("RGB", (500, 100), "white")
    ImageDraw.Draw(image).text(
        (10, 10), "HELLO WORLD", font=ImageFont.load_default(size=50), fill="black"
    )
    assert pytesseract.image_to_string(image).strip() == "HELLO WORLD"

    if args.asr:
        # Importing loads the native libraries. No model is downloaded.
        from faster_whisper import WhisperModel

        assert callable(WhisperModel)
    else:
        assert find_spec("faster_whisper") is None, "Unexpected ASR dependency"
    print(f"Image smoke checks passed for {__version__} (ASR={args.asr})")


if __name__ == "__main__":
    main()
