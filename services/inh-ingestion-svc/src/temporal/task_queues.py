"""Task-queue names shared by the ingestion workflow and the worker (#429, #446).

Audio transcription runs on its own task queue, ``<TEMPORAL_TASK_QUEUE>-asr``.
A transcription can take tens of minutes, so on the main queue a backlog of
audio uploads would hold the worker's activity slots
(``TEMPORAL_MAX_CONCURRENT_ACTIVITIES``) and stall every other document, and
the wait for the single ASR thread would count against the activity's
StartToClose timeout. On a separate queue, queued audio waits on the Temporal
server (schedule-to-start, no timeout) and the main queue keeps flowing.

Image OCR gets ``<TEMPORAL_TASK_QUEUE>-ocr`` for the same reasons (#446): only
``OCR_MAX_CONCURRENCY`` images are processed at once per worker process, and
images waiting for a slot used to time out and hold extraction threads.

The workflow derives the names from ``workflow.info().task_queue`` and the
worker from ``Settings.temporal_task_queue``; both use the functions below so
they cannot drift. Pure stdlib: safe to import inside the workflow sandbox.
"""

from __future__ import annotations

ASR_TASK_QUEUE_SUFFIX = "-asr"
OCR_TASK_QUEUE_SUFFIX = "-ocr"

# Transcriptions one worker process runs at once. Each one already uses
# several CPU threads, so more would only slow every file down; scale ASR by
# adding worker replicas instead. Matches the ASR thread pool in extract.py.
ASR_WORKER_MAX_CONCURRENT_ACTIVITIES = 1


def asr_task_queue(base_task_queue: str) -> str:
    """Return the ASR task queue paired with ``base_task_queue``."""
    return f"{base_task_queue}{ASR_TASK_QUEUE_SUFFIX}"


def ocr_task_queue(base_task_queue: str) -> str:
    """Return the image OCR task queue paired with ``base_task_queue``."""
    return f"{base_task_queue}{OCR_TASK_QUEUE_SUFFIX}"
