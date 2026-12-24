---
search:
  exclude: true
---

# Release Acceptance Matrix

The suites that must pass before tagging a release, why each exists, and the
README/product claims they cover. Run the offline suites with a single
`make release-check`; the Compose e2e gate runs in CI via `integration.yml`.

See also: [docs/testing.md](../testing.md) (profiles + markers) and
[releasing.md](releasing.md) (the release checklist).

## Acceptance suites

### Offline suites (run via `make release-check`)

| # | Service        | Suite                       | Command                                                        | Why it gates a release |
| - | -------------- | --------------------------- | ------------------------------------------------------------- | ---------------------- |
| 1 | both           | Lint / format / type / sec  | `make check` *(validate + lint + format-check + type-check + security-check + test)* | Toolchain + offline test baseline must be green. |
| 2 | inh-public-api | Unit + integration          | `uv run pytest -m 'not compose'`                              | Core REST/MCP behavior, default offline run. |
| 3 | inh-public-api | Contract                    | `uv run pytest -m contract`                                   | REST/MCP response shapes, permissions, error codes don't regress. |
| 4 | inh-public-api | Security                    | `uv run pytest -m security`                                   | Auth/tenancy isolation regressions (offline). |
| 5 | inh-ingestion  | Unit + integration          | `uv run pytest -m 'not compose'`                              | Core ingestion/extraction/chunking, default offline run. |
| 6 | inh-ingestion  | Eval                        | `uv run pytest -m eval`                                       | Extraction/chunking quality stays within fixtures. |
| 7 | inh-ingestion  | Failure injection           | `uv run pytest -m failure_injection`                         | Graceful degradation under dependency failure. |
| 8 | inh-contracts  | Contract/schema             | `uv run pytest`                                               | Shared event + naming contracts remain stable. |

`make release-check` first recreates a throwaway, fully migrated database
(`inherent_test`, `scripts/dev/prepare-test-db.sh`) and stops without
PostgreSQL; before #375 it passed with hundreds of tests skipped. It never uses
the `make dev` data. Every suite runs through `scripts/dev/run-suite.sh`, which
reads pytest's JUnit report and fails when fewer tests executed than the suite's
floor in the `Makefile`, or when more than 5% skipped. The remaining skips are
the optional OCR and ASR extras, which have their own CI lanes. Root `tests/`
may skip 30%: those are parametrized cases that do not apply to a workflow job.

> `make check` (#1) already runs each service's default `pytest`
> (`-m 'not compose'`, with coverage), so #2 and #5 are covered by it; they are
> listed explicitly because they are also the things release notes speak to.

### Coverage floors

Coverage is enforced in CI (`.github/workflows/ci.yml`), not by
`make release-check`. The overall per-service floors a release must not regress
below:

| Service        | Overall floor (`--cov-fail-under`) |
| -------------- | ---------------------------------- |
| inh-ingestion  | 40                                 |
| inh-public-api | 45                                 |

Per-core-module risk-based floors are also enforced in the CI "Enforce
per-core-module coverage floors" step. Both sets are intentionally conservative
and should ratchet **up** over time — never down to make a release pass.

### Compose e2e (the gate — runs in CI, not in `make release-check`)

The full ingestion-to-search end-to-end path runs against a real Compose stack
(Postgres / Weaviate / Redis / S3) in `.github/workflows/integration.yml`. It
is **not** part of `make release-check` because it needs the stack up; treat a
green `integration.yml` run as the final release gate.

| Service        | Suite                                          | Command (CI)             |
| -------------- | ---------------------------------------------- | ------------------------ |
| inh-public-api | Compose: integration + retrieval evals + bench | `uv run pytest -m compose` |
| inh-ingestion  | Compose: benchmarks                            | `uv run pytest -m compose` |

Locally you can reproduce it with `make dev` (stack up) followed by
`make test-integration` (public-api) and `make test-benchmark` /
`make test-retrieval-eval` for the benchmark and retrieval-eval rows above.

**Do not treat exit 0 from these commands as proof they ran (#209).** All
three targets now fail fast with a non-zero exit and an actionable message
if the stack isn't up (`scripts/dev/require-stack.sh`, wired as a Makefile
prerequisite), and separately fail if the suite executed zero tests even
though the stack looked healthy (`scripts/dev/run-compose-suite.sh`, a wrapper
around `run-suite.sh` that checks pytest's own JUnit report rather than trusting `$?` — an all-skipped
pytest run exits 0). Before this fix, `make test-integration` printed "N
skipped" and exited 0 with no stack up at all — indistinguishable from a
real pass to anyone who only checks the exit code, exactly the failure mode
that made the removed Hetzner e2e lane's skip-reports-success bug possible
(see [docs/testing.md § End-to-end / Compose](../testing.md#end-to-end-compose)
and the CHANGELOG's Hetzner-e2e "Removed" entry). If you invoke `pytest -m
compose` (or `-m benchmark` / `-m retrieval_eval`) directly instead of
through these Make targets, that protection does not apply — see
[docs/testing.md § Default behavior](../testing.md#default-behavior) for the
`-m` footgun those raw commands hit.

The retrieval-eval suite is a **hard gate**, not reporting-only (#139): it
fails on any per-mode metric regression vs. the committed
`corpus/retrieval_baseline.json` beyond `EVAL_GATE_TOLERANCE`. A green run on
`main` ratchets the baseline up (never down) and appends to
`corpus/retrieval_history.jsonl`; see
[docs/testing.md § Retrieval-eval gate](../testing.md#retrieval-eval-gate-baseline-ratchet-and-trend-history-139).
The golden corpus permanently includes a `multi_doc_crowding` category (#146)
so future chunking/scoring/diversification changes are measured against it.

The same Compose runs also upload `search-benchmark-report.json` /
`ingestion-benchmark-report.json` (REQ-EVL-3) — visibility only, not a gate;
see [docs/testing.md § Benchmark JSON report artifacts](../testing.md#benchmark-json-report-artifacts-req-evl-3).

### Published artifact (runs in `publish.yml`, after the push)

The suites above test source. These jobs test what consumers get, and the
GitHub Release is published only after the first one passes:

| Job                   | Checks |
| --------------------- | ------ |
| `verify-published`    | The pushed images, pulled anonymously, boot with `docker-compose.release.yml`, report the released version, and pass `-m "smoke and compose"` for both services with zero skips |
| `github-release`      | The draft Release exists and its Upgrade section lists every migration new since the last published release; then publishes it |
| `release-consistency` | Tag, `CHANGELOG.md` section, published Release and both images exist and agree, and the images were built from the tagged commit; also daily and on manually published Releases |

## README claim → covering tests

| README / product claim                                              | Covering suite(s) |
| ------------------------------------------------------------------- | ----------------- |
| Multi-format ingestion (text, Markdown, PDF, DOCX, source code, and more — see the full [supported file types](../reference/file-types.md) list) | ingestion unit + `eval` (#5, #6) |
| Chunking + embedding generation for semantic retrieval             | ingestion unit + `eval` (#5, #6); compose retrieval evals |
| Background processing survives dependency hiccups                   | ingestion `failure_injection` (#7) |
| REST API: search, document listing, chunk access, context retrieval | public-api unit + `contract` (#2, #3) |
| MCP-friendly retrieval patterns                                     | public-api `contract` (#3) |
| Per-tenant isolation / auth on every call                          | public-api `security` (#4) |
| Stable shared event + naming contracts between services            | contracts suite (#8) |
| Vector-backed similarity search returns relevant passages          | compose e2e (ingestion-to-search) |
| End-to-end: upload → process → searchable                          | compose e2e (`integration.yml`) |
| Traffic-mined retrieval evals (feedback capture, scorecard, mode-comparison runs) | public-api `contract` (#3); compose e2e flywheel (`integration.yml`) |

## Pre-tag flow

1. `make release-check` — all offline acceptance suites green.
2. Confirm the latest `integration.yml` run (Compose e2e gate) is green.
3. Confirm coverage floors held in the latest CI run.
4. Follow the [release checklist](releasing.md). After the tag, `publish.yml`
   verifies the published images before the GitHub Release goes public.
