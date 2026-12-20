"""ledger_key keeps the composite flush key out of lineage events (#381)."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.temporal.activities.tenant import update_workspace_stats
from src.temporal.models import UpdateStatsInput


async def _run(inp: UpdateStatsInput):
    db = MagicMock()
    db.record_ingestion_event = AsyncMock()
    tm = MagicMock()
    tm.update_workspace_stats = AsyncMock(return_value=True)
    with (
        patch("src.temporal.shared_services.get_db_service", return_value=db),
        patch("src.config.settings.get_settings", return_value=MagicMock()),
        patch("src.services.tenant_manager.TenantManager", return_value=tm),
    ):
        await update_workspace_stats(inp)
    return tm, db


async def test_workflow_run_id_is_ledger_key_lineage_run_id_for_events():
    inp = UpdateStatsInput(
        "ws", 1, 2, 3, workflow_run_id="run:flush-2", document_id="d", lineage_run_id="run"
    )
    tm, db = await _run(inp)
    assert tm.update_workspace_stats.call_args.kwargs["workflow_run_id"] == "run:flush-2"
    assert db.record_ingestion_event.call_args.kwargs["workflow_run_id"] == "run"


async def test_lineage_run_id_defaults_to_workflow_run_id():
    inp = UpdateStatsInput("ws", 1, 2, 3, workflow_run_id="run", document_id="d")
    tm, db = await _run(inp)
    assert tm.update_workspace_stats.call_args.kwargs["workflow_run_id"] == "run"
    assert db.record_ingestion_event.call_args.kwargs["workflow_run_id"] == "run"
