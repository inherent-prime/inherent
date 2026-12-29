# How audio ASR works (#128)

This page is for senior engineers reviewing optional speech-to-text for
MP3 / WAV / M4A. It covers **processing logic**, **why ASR is optional**,
**why `docker-compose.asr.yml` exists**, and a full **Added / Modified**
component table.

## 1. Scope

| Item | Value |
| --- | --- |
| Formats | `.mp3` → `audio/mpeg` + `audio/mp3`; `.wav` → `audio/wav` + `audio/x-wav`; `.m4a` → `audio/mp4` + `audio/x-m4a` |
| Surface | REST only — MCP rejects audio |
| Default behavior | Upload accepted; extract returns placeholder |
| Real STT | Opt-in: `inherent up --asr` / `INHERENT_ASR=1` (published `-asr` image, #430), Compose overlay (source build), or `uv sync --extra asr` |
| Engine | `faster-whisper` (CPU `base` / `int8` by default) |
| Size / duration | 50 MiB per-format cap (`AUDIO_MAX_SIZE_BYTES`, #431; see [size limits](file-types.md#size-limits)); `ASR_MAX_DURATION_SECONDS=7200` |

## 2. Processing logic

### Flow

```
POST /v1/documents (audio/*)
        │
        ▼
inh-public-api-svc
  · MIME allow-list + 50 MiB audio cap (spec max_size_bytes)
  · extension / MIME check
  · magic sniff (#117; MP3 skips ID3v2 tag → album-art PNG safe)
  · store object in S3
  · publish document.uploaded on MQ
  · HTTP 201, status=pending
        │
        ▼
inh-ingestion-svc (Temporal document_ingestion)
  · fetch bytes from S3
  · extract_text  (timeout 60 min if audio/*, else 5 min;
  ·                audio on task queue <queue>-asr, heartbeats, #429)
  ·   └── EXTRACTORS["audio_asr"] → _extract_audio_text
  · chunk (prose) → embed (TEI) → Postgres + Weaviate
  · status = processed | failed
```

### Step-by-step

| # | Stage | Where | What runs |
| --- | --- | --- | --- |
| 1 | Intake | `inh-public-api-svc` → `document_intake.py` + `inh_contracts.file_types.sniff_content_type` | Validate type/size; sniff bytes; store; enqueue. No Whisper here. |
| 2 | Workflow start | `inh-ingestion-svc` → Temporal `document_ingestion` | Consume MQ event; fetch audio; choose extract timeout via `_extract_timeout_for_content_type`. |
| 3 | Extract | `extract.py` → `_extract_audio_text` | See decision table below. |
| 4 | Index | chunk / store activities | Index transcript or placeholder like any text doc. |

### Extract decision table (`_extract_audio_text`)

| If… | Then… |
| --- | --- |
| `import faster_whisper` fails (extra not installed) | Return `[audio: <name>, transcription unavailable]`; doc continues to `processed` |
| Model load fails, `asr` extra installed | Raise retryable `AsrModelLoadFailed`; after retries, document `failed` (#428) |
| Transcription/decode fails (corrupt file) | Raise non-retryable `AudioTranscriptionFailed` → document `failed` with the cause (#428) |
| Transcript empty (e.g. silence) | Placeholder; doc continues to `processed` |
| Duration > `ASR_MAX_DURATION_SECONDS` (7200), `asr` extra installed | Raise non-retryable error → document `failed` |
| Any duration, `asr` extra absent | Placeholder (nothing decoded, so no cap needed) |
| `MemoryError` | Propagate (never wrap as placeholder) |
| Else | Lazy-load `WhisperModel` once per process; write temp file; PyAV duration probe; `transcribe`; join with `[t=MM:SS]` every ~30s |

### Task queue and heartbeat (#429)

| Item | Value |
| --- | --- |
| Queue | Audio `extract_text` runs on `<TEMPORAL_TASK_QUEUE>-asr` (default `document-ingestion-asr`) |
| Who polls it | A second Temporal worker inside every ingestion worker process; no extra container |
| Concurrency | 1 transcription per worker process; scale with worker replicas |
| Queued audio | Waits on the Temporal server; holds no slot of `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` and does not count against the 60-minute timeout |
| Heartbeat | Every ~15 s while queued in-process or transcribing; details `{phase, segments, audio_seconds}` |
| `heartbeat_timeout` | 2 minutes: a dead worker is detected and the activity retried elsewhere |

Workflows started before #429 replay with their original options (main queue,
no heartbeat timeout) via a `workflow.patched` marker. A hung Whisper call is
still bounded only by the 60-minute timeout: heartbeats come from the event
loop and prove the process is alive, not that decoding advances.

## 3. Why optional

| | Default image (OCR) | Opt-in ASR |
| --- | --- | --- |
| Python weight | Small | Large (`faster-whisper`, onnxruntime, …) |
| Model cache | None | ~148 MB (`base`) |
| CPU cost | Seconds | Minutes per file |

Product rule: audio is a first-class REST type for everyone; **real STT is
operator opt-in**. Same degradation shape as PNG OCR (placeholder only when the
extra is missing; a failure with the extra installed fails the document,
#428), different deploy shape (OCR baked in; ASR not).

## 4. Why `docker-compose.asr.yml`

Optional feature needs an optional **deploy switch**, not a second stack.

```bash
docker compose -f docker-compose.yml -f docker-compose.asr.yml up --build -d
```

Compose merges the overlay onto the base file. **Only `inh-ingestion-svc`
is overridden.**

| Concern | Without overlay | With overlay |
| --- | --- | --- |
| Ingestion build | `Dockerfile` (`--extra ocr`) | same `Dockerfile` with `WITH_ASR=1` (adds `--extra asr`) |
| `faster-whisper` present | No | Yes |
| Extract result | Placeholder | Real transcript |
| HF model volume | No | `asr_hf_cache` → `HF_HOME=/var/cache/huggingface` |
| Public API / Postgres / Weaviate / … | Unchanged | Unchanged |

Public API does not need the overlay — it already accepts audio and runs
sniff. Host equivalent of the overlay: `uv sync --extra asr` under
`services/inh-ingestion-svc`.

### Release installs (#430)

The overlay builds from source. Release installs use a published image
instead:

| Piece | What it does |
| --- | --- |
| `.github/workflows/publish.yml` | Builds and pushes `ingestion-svc:<tag>-asr` (same Dockerfile, `WITH_ASR=1`) next to the default image; `:latest-asr` moves on final releases only |
| `docker-compose.release.yml` | Ingestion image tag ends in `${INHERENT_ASR:+-asr}`; the worker gets the `ASR_*` variables and the `asr_hf_cache` volume |
| `inherent up --asr` | Sets `INHERENT_ASR=1`; without the flag the CLI sets it empty, so the default image runs |

`postgres-init` and `bootstrap` use the same tag as the worker, so an ASR
stack pulls one ingestion image. The public API image has no variant.

## 5. Components added or modified

### Added

| Path | Role |
| --- | --- |
| `docker-compose.asr.yml` | Opt-in Compose overlay (ASR image + env + HF cache) |
| `services/inh-ingestion-svc/tests/test_audio_asr.py` | ASR unit tests (placeholder, markers, duration, timeout) |
| `docs/reference/audio-asr.md` | This how-it-works page |
| `services/inh-ingestion-svc/src/temporal/task_queues.py` | ASR task-queue name shared by workflow and worker (#429) |
| `services/inh-public-api-svc/tests/integration/test_compose_audio.py` | Live upload-to-transcript E2E |

### Modified

| Path | Role |
| --- | --- |
| `services/inh-contracts/src/inh_contracts/file_types.py` | Register mp3/wav/m4a; `_id3v2_payload_offset`; ID3-aware cross-format sniff |
| `services/inh-contracts/tests/test_file_types.py` | Registry + ID3/APIC accept / PNG reject tests |
| `services/inh-ingestion-svc/src/temporal/activities/extract.py` | Wire `audio_asr`; `_extract_audio_text`; Whisper singleton; markers; duration guard |
| `services/inh-ingestion-svc/src/temporal/workflows/document_ingestion.py` | `_extract_timeout_for_content_type` — 60 min for `audio/*` |
| `services/inh-ingestion-svc/src/config/settings.py` | `ASR_MODEL_SIZE`, `ASR_DEVICE`, `ASR_COMPUTE_TYPE`, `ASR_MAX_DURATION_SECONDS` |
| `services/inh-ingestion-svc/Dockerfile` | `WITH_ASR` build arg; default image stays OCR only |
| `services/inh-ingestion-svc/pyproject.toml` | `[project.optional-dependencies] asr` |
| `services/inh-ingestion-svc/uv.lock` | Lock entries for `faster-whisper` stack |
| `services/inh-ingestion-svc/tests/test_temporal_activities.py` | Extractor / placeholder pins |
| `services/inh-ingestion-svc/Readme.md` | Enable ASR notes |
| `services/inh-public-api-svc/tests/unit/test_document_intake.py` | Audio 50 MiB cap holds even if the global cap is raised (#431) |
| `services/inh-public-api-svc/tests/contract/test_mcp_contract.py` | MCP rejects audio MIME types |
| `services/inh-public-api-svc/tests/unit/test_docs_sync.py` | Docs sync pins |
| `docs/reference/file-types.md` | Generated table + extras prose |
| `docs/reference/configuration.md` | ASR env table |
| `docs/getting-started/local.md` | Optional ASR enable section |
| `docs/examples/README.md` | Audio upload example |
| `docs/index.md` / `README.md` / `CHANGELOG.md` | Surface + Unreleased entry |
| `scripts/generate_supported_formats.py` | UTF-8 / newline stability for table regen |
| `mkdocs.yml` | Nav entry for this page (when linked) |

### Intentionally unchanged

| Path | Why |
| --- | --- |
| `services/inh-public-api-svc/src/services/document_intake.py` | Generic sniff path; ASR logic lives in contracts + ingestion extract |

## 6. Related links

- [Local enable / air-gap](../getting-started/local.md#optional-asr-speech-to-text-for-audio-uploads)
- [Configuration — Optional ASR](configuration.md#optional-asr-128)
- [Supported file types](file-types.md)
