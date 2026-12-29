"""Guards for the generic production checklist (docs/deploy/production.md).

Split out of the Azure stack guards when the cloud recipes left this repo:
the checklist stays, so its storage-backend honesty pin (#51) stays with it.
"""

from pathlib import Path

PRODUCTION_MD = Path(__file__).resolve().parents[1] / "docs" / "deploy" / "production.md"


def test_production_docs_no_longer_claims_gcs_azure_implemented() -> None:
    text = PRODUCTION_MD.read_text()
    assert "gcs" in text and "azure" in text.lower(), (
        "expected docs/deploy/production.md to still discuss the gcs/azure "
        "storage-backend enum values -- if that section moved, move this test"
    )
    assert "neither has a client implementation" in text, (
        "expected production.md to state plainly that gcs/azure are enum "
        "values with no client implementation"
    )
    assert "fails at runtime" in text, (
        "expected production.md to warn that STORAGE_BACKEND=gcs/azure fails "
        "at runtime, not silently degrade"
    )
