# Testing

This repository is a monorepo of three Python packages, each with its own test
suite and `pytest` configuration, plus a small root-level suite for artifacts
that don't belong to any one package:

- `services/inh-public-api-svc` — customer-facing API + MCP server
- `services/inh-ingestion-svc` — document ingestion service
- `services/inh-contracts` — shared event + naming contracts
- `tests/` (repo root) — pins repo-level artifacts (e.g. `docker-compose.yml`'s
  Postgres init behavior, the initial migration in
  `services/inh-ingestion-svc/scripts/migrations/`). No project dependencies
  (stdlib only), so it isn't part of any service's `uv sync` — run it via
  `uvx 'pytest==9.0.2' tests/` or `make test` (#183).

Within `inh-public-api-svc`, don't confuse `tests/app_flows/` with
`tests/integration/`: `tests/app_flows/` (renamed from `tests/e2e/` — the old
name overclaimed) drives the FastAPI app in-process with `get_database` /
`get_search_service` / auth mocked via `AsyncMock`/`MagicMock`, never
touching a real dependency. Live end-to-end coverage — a real client against
a real booted stack — lives in `tests/integration/test_compose_*.py` and is
gated by the `compose` marker (see [Markers](#markers) below); a `smoke`
subset of those runs on every PR.

Every test command below assumes you have synced dev dependencies first:

```bash
make install      # syncs dev deps for all three Python packages (public-api, ingestion, inh-contracts)
# or, per service:
cd services/<svc> && uv sync --extra dev --group dev
```

Tool versions (pytest, pytest-asyncio, pytest-cov, ruff, black, mypy, bandit)
are normalized across all three services — see
[docs/developer/dependencies.md](developer/dependencies.md).

## Postgres and what a local run actually covers

`ci.yml` runs `service-checks` with a live Postgres service container. Locally,
without Postgres up, the ingestion suite **skips** (not fails) every test
that needs a database connection, with reason `PostgreSQL not available` — a
local `make test`/`make check` green does **not** mean the full offline suite
ran. Measured on a laptop with no Postgres: `inh-ingestion-svc` alone shows
**382 passed, 365 skipped** (357 of those skips are `PostgreSQL not
available`). To run the full suite locally (matching CI), give the tests their
own database on the Compose PostgreSQL. **Never point them at
`knowledge_base`:** the ingestion tests delete `test_*` workspaces and their
API keys and audit records.

```bash
docker compose up -d --wait postgres
make test-db        # (re)creates the database inherent_test, applies all migrations
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:15432/inherent_test
export DATABASE_URL=$TEST_DATABASE_URL   # read by the public-api tests, which fail without it
make test
```

`make test` prints how many tests ran and skipped per suite, and fails when a
suite runs fewer than its floor. `make release-check` is strict: it runs
`make test-db` itself and always uses that database, fails without PostgreSQL,
and fails when a service or CLI suite skips more than 5% of its tests (#375).
Root `tests/` may skip up to 30%: its skips are parametrized cases that do not
apply to a given workflow job.

## Expected runtime

`make test` takes **~6m10s** wall time (measured with no Postgres up):
`inh-ingestion-svc` 24.8s (382 passed, 365 skipped), `inh-public-api-svc`
5m37s (864 passed), `inh-contracts` 0.4s (154 passed), root `tests/` <0.1s (2
passed) — public-api dominates the wall time. If your shell or agent harness
defaults to a ~2-minute command timeout, raise it or run `make test` in the
background before invoking it; it will not finish inside a default timeout.

## Default behavior

Both services default to **excluding Compose-backed tests** via `addopts`
(`-m 'not compose'`), so a bare `uv run pytest` is safe to run on a laptop with
no Docker stack up. Coverage (`--cov`) is on by default in both services.

**Footgun (#209): a command-line `-m` REPLACES `addopts`, it does not
intersect with it.** `pytest -m benchmark` or `pytest -m retrieval_eval` does
**not** mean "the offline default, narrowed to benchmark/retrieval_eval
tests" — it means "ignore the `-m 'not compose'` default entirely and select
only tests carrying that marker", which for both `benchmark` and
`retrieval_eval` are *exactly* the Compose-marked tests the default exists to
exclude. Each of those then skips itself individually at fixture setup when
it can't reach the stack, and an all-skipped pytest run still exits **0** —
so running either command on a laptop with no stack up reports success
having run nothing. Always include `compose` explicitly when you mean to run
against a live stack: `pytest -m 'compose and benchmark'` / `pytest -m
'compose and retrieval_eval'` — or use the guarded Make targets below, which
pass the correct expression for you and fail loudly if the stack isn't up.

## Test profiles

Run these from the relevant service directory (`cd services/<svc>`).

### Fast unit (innermost loop)

Skips Compose, slow, and benchmark tests. In `inh-public-api-svc` this marker
filter excludes almost nothing — measured, `make test-fast` runs the
**identical 864 tests** as the default profile there and finishes in
**~5m44s**, only ~26s faster than `make test`'s 6m10s. Despite the name, this
is not a quick local loop; treat the timeout guidance in
[Expected runtime](#expected-runtime) the same way you would for `make test`.
Coverage collection (on by default) is the actual cost, not the marker
filter: `uv run pytest --no-cov` measured at **2m56s** for public-api versus
**5m37s** with coverage on — pass `--no-cov` yourself for a fast inner loop;
no Make target does this for you today.

```bash
uv run pytest -m 'not compose and not slow and not benchmark'
```

Repo-wide shortcut:

```bash
make test-fast         # runs the fast profile across both services, inh-contracts, and root tests/
                        # -- NOT meaningfully faster than `make test`; see above
```

### Default (offline)

The full offline suite for a service (Compose tests already excluded by
`addopts`):

```bash
uv run pytest                 # uses each service's default -m 'not compose'
# explicit equivalent:
uv run pytest -m 'not compose'
```

Repo-wide shortcut:

```bash
make test             # pytest for both services, inh-contracts, and root tests/
```

### End-to-end / Compose

Requires a running local stack (`make dev` or `docker compose up`). These hit
real Postgres / Weaviate / Redis / S3 and are the release e2e gate:

```bash
uv run pytest -m compose
```

**Failure mode if the stack is not up (#209):** a raw `uv run pytest -m
compose` does **not** fail when the stack is down — every compose-marked
test skips itself at fixture setup ("public API not reachable at
http://localhost:18000: ..."), and an all-skipped pytest run exits **0**.
Nothing distinguishes that from "the gate passed" unless you read the test
names in the output. Use the guarded Make targets instead of raw `pytest -m`
whenever you want a real pass/fail signal:

```bash
make test-integration     # public-api compose suite (stack must be up)
make test-benchmark       # compose+benchmark tests, both services
make test-retrieval-eval  # compose+retrieval_eval tests (public-api)
```

Each of these:

1. Runs `scripts/dev/require-stack.sh` first (a Makefile prerequisite),
   which reuses `doctor.sh`'s own health probes against every service the
   stack should expose. If anything is unreachable, the target **fails with
   a non-zero exit and an actionable message** ("Run `make dev` first")
   *before* pytest ever starts.
2. Even once the stack passes that check, wraps the pytest invocation via
   `scripts/dev/run-compose-suite.sh` (built on `run-suite.sh`), which reads pytest's own JUnit report
   and fails the target if it executed **zero** tests — i.e. every selected
   test skipped for some other reason (a partially-up stack, a marker
   expression that matched nothing, a fixture skip unrelated to
   reachability). This closes the all-skipped-exits-0 case even when the
   stack looks healthy but the suite still verified nothing.

A raw `cd services/<svc> && uv run pytest -m compose` still works and is
still the command CI runs — the Make targets exist because the raw form
gives no distinguishable signal locally when the stack isn't up; CI's
`integration.yml` avoids the failure mode a different way (it boots the
stack and waits for `/health` before running pytest at all, so `-m compose`
never runs with nothing to talk to).

**Local compose CI:** `.github/workflows/integration.yml` (or `make test-integration`
against a laptop stack). Runs on push to `main`, nightly cron, and manual
dispatch — not on pull requests, since it runs the full Compose suite plus
the retrieval-eval hard gate and both services' benchmarks. See the
[retrieval-eval gate](#retrieval-eval-gate-baseline-ratchet-and-trend-history-139)
section below.

**Real OCR and ASR lanes (#433):** a skipped test is a green check, so these
lanes fail on any skip (they grep pytest's `-rs` report for `SKIPPED`).

| Lane | Where | Installs | Runs |
| --- | --- | --- | --- |
| Real OCR | `ci.yml`, ingestion row (every PR) | `ocr` extra + `tesseract-ocr` (~20-30 s) | `tests/test_image_ocr.py` |
| Real ASR | `integration.yml` `asr-integration` (main, nightly, dispatch) | `asr` extra, Whisper `tiny` (cached), stack with `docker-compose.asr.yml` | `TestRealWhisperTranscription`, then `test_compose_audio.py` with `INTEGRATION_EXPECT_ASR=1` |

Locally: `uv sync --extra dev --extra ocr --extra asr --group dev` in
`services/inh-ingestion-svc`, then
`uv run pytest tests/test_image_ocr.py tests/test_audio_asr.py --no-cov -rs`.

**Live rate-limit lane (#264):** the Compose lanes run with
`RATE_LIMIT_ENABLED=false`, because their benchmarks exceed the limit. `ci.yml`
(public-api row, every PR that changes more than docs) therefore runs
`tests/integration/test_rate_limit_live.py`: it starts the real API process with
tiny limits against real Valkey and PostgreSQL. It also fails on any skip.
Locally, from `services/inh-public-api-svc`; it creates and drops its own
database:

```bash
docker run -d --rm --name rate-limit-valkey -p 127.0.0.1:6399:6379 valkey/valkey:8-alpine
RATE_LIMIT_E2E_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres \
RATE_LIMIT_E2E_REDIS_URL=redis://localhost:6399 \
  uv run pytest tests/integration/test_rate_limit_live.py --no-cov -rs
```

**PR-blocking smoke lane:** `.github/workflows/e2e-smoke.yml` — the `E2E
smoke` required check, and the only live end-to-end signal a PR gets before
merge. It boots the identical Compose stack `integration.yml` does, then runs
only tests tagged with the `smoke` marker via `-m "smoke and compose"`
(`--no-cov`; coverage is the fast lane's job). Today that is 6 tests, all in
`inh-public-api-svc` (ingestion has none yet — the step tolerates pytest's
"no tests collected" exit code so an empty selection doesn't fail the gate),
covering the ingest → search roundtrip, PDF extraction, cross-workspace
isolation, the MCP tool-surface pin plus an MCP search roundtrip, and
`event_id` usability, and they take ~25s against a booted stack; the job's
own timeout is 40 minutes to absorb stack boot/bootstrap time. MCP's
upload → poll → delete round trip is not smoke-tagged — it stays
`compose`-only, post-merge. The retrieval-eval hard gate is deliberately
excluded from `smoke` — its baseline only ratchets on `main` runs, so gating
it per-PR would block merges on drift unrelated to the PR — and the bulk of
the slower live E2E suites (tenancy, lifecycle, event-durability) remains
`compose`-only, one canary test from each promoted to `smoke` and the rest
running in the post-merge lane; dead-letter recovery is the one suite that
is entirely post-merge, none of it in `smoke`.

**Published images:** the lanes above build from source. The pushed GHCR images
and `docker-compose.release.yml` are smoke-tested together by the
`verify-published` job in `publish.yml`, on every release and candidate, before
the GitHub Release goes public. Not covered anywhere: the arm64 images, the
`-asr` image and real-VM behaviour (see
[releasing](maintainers/releasing.md#cutting-an-image-release)).

The stdio MCP test builds the server in-process and needs direct datastore
access (`localhost:15432` / `:27018` / `:18080`), so it runs against dev
compose only; release compose keeps datastores on `127.0.0.1` of the host.
`scripts/dev/bootstrap.sh` seeds the second tenancy principal only when
`SEED_PRINCIPAL_B=1` or `API_KEY` is the local dev default, so any lane using a
per-run key must set that flag or the cross-workspace isolation tests 401
instead of verifying anything.

## Markers

Markers are declared in each service's `[tool.pytest.ini_options].markers`.
Combine them with `-m` expressions (e.g. `-m 'security or contract'`).

| Marker             | Meaning                                                            | Services |
| ------------------ | ----------------------------------------------------------------- | -------- |
| `unit`             | Fast, isolated unit tests                                          | all      |
| `integration`      | Exercises real service dependencies                               | public-api, ingestion |
| `compose`          | Requires a running docker-compose stack (deselected by default)   | public-api, ingestion |
| `smoke`            | PR-blocking subset of `compose`; run via `-m "smoke and compose"` in `e2e-smoke.yml` | public-api (ingestion: none yet) |
| `slow`             | Slow-running tests                                                 | public-api, ingestion |
| `benchmark`        | Latency/throughput benchmarks (loose SLO regression guards)       | public-api, ingestion |
| `security`         | Auth/tenancy security regression tests (offline)                  | public-api, ingestion |
| `contract`         | REST/MCP/schema contract regression (shapes, permissions, codes)  | all      |
| `retrieval_eval`   | Retrieval quality and ranking regression benchmarks               | public-api |
| `eval`             | Fixture-backed extraction/chunking quality evaluations            | ingestion |
| `failure_injection`| Intentional dependency-failure tests                              | ingestion |

### Specialized examples

```bash
# Security regressions (offline)
cd services/inh-public-api-svc && uv run pytest -m security

# REST/MCP contract regressions
cd services/inh-public-api-svc && uv run pytest -m contract

# Ingestion extraction/chunking evaluations
cd services/inh-ingestion-svc && uv run pytest -m eval

# Ingestion dependency-failure injection
cd services/inh-ingestion-svc && uv run pytest -m failure_injection
```

`retrieval_eval` and `benchmark` are both **also** `compose`-marked (see the
table above), so — unlike the offline markers above — a bare `-m
retrieval_eval` / `-m benchmark` hits the #209 footgun described under
[Default behavior](#default-behavior): it replaces the `-m 'not compose'`
default rather than narrowing it, silently selecting only the Compose tests
and all-skipping to a false pass with no stack up. Require the stack
explicitly and prefer the guarded Make targets:

```bash
# Retrieval quality benchmarks -- requires a running stack
make test-retrieval-eval
# equivalent raw form:
cd services/inh-public-api-svc && uv run pytest -m 'compose and retrieval_eval'

# Latency/throughput benchmarks (both services) -- requires a running stack
make test-benchmark
# equivalent raw form:
cd services/<svc> && uv run pytest -m 'compose and benchmark'
```

## Retrieval-eval gate, baseline ratchet, and trend history (#139)

`test_compose_retrieval_regression.py` (`retrieval_eval` + `compose`) hard-gates
on regression, not just reporting: any per-mode metric (recall@5/MRR/nDCG@5/answer@5)
that drops more than its **effective tolerance** below the committed
`corpus/retrieval_baseline.json` fails the build, via
`tests/evals/eval_gate.py`. An absolute-floor backstop
(`RETRIEVAL_MIN_RECALL5`, default `0.15`) still applies underneath it.

### Current baseline (#153)

These are the enforced per-mode floors — the same numbers the compose gate
compares against. They are generated from the committed
`corpus/retrieval_baseline.json` by `tests/evals/render_baseline_table.py` and
regenerated by `eval-baseline-ratchet` whenever a green run on `main` raises a
metric. Do not edit them by hand. The baseline is a per-metric `max()` across
runs, so a value may originate on a different commit than its neighbours.

--8<-- "docs/_generated/retrieval-baseline.md"

### Tolerance is derived from corpus resolution (#236)

`EVAL_GATE_TOLERANCE` (default `0.02`) is a **floor**, not the tolerance
itself. The actual per-metric tolerance the gate uses is:

```
effective_tolerance(metric, n) = max(EVAL_GATE_TOLERANCE, min_detectable_delta(metric, n))
```

where `n` is the number of gated golden queries (every query in
`corpus/qrels.jsonl` except `category == "abstention"`, matching the same
exclusion the pooled recall/MRR/nDCG averages already apply — abstention
queries have no relevant document by construction, so they score a
structural `0.0` regardless of ranking quality) and
`min_detectable_delta(metric, n)` is the smallest possible move a *single*
query's rank change can produce in that metric's pooled average:

| Metric family | Smallest single-query step | Formula |
|---|---|---|
| `mrr` | rank 1 → rank 2 | `0.5 / n` |
| `recall@k` | gaining/losing one relevant doc | `1 / n` |
| `ndcg@k` | top-2 positions swap | `(1 - 1/log2(3)) / n` |
| `answer@k` | answer text gained or lost for one query | `1 / n_answer` (only the queries that name an `answer`) |

**Why:** a fixed absolute tolerance can be finer than what a small corpus can
actually resolve. With `n = 13` gated queries (the corpus size as of
2026-08-12), the smallest possible MRR move is `0.5 / 13 ≈ 0.0385`, which
already exceeds the `0.02` floor — so *any* single query slipping one rank
position hard-failed the gate even when every other metric improved (#236,
first hit in #237, which blocked `main` for three days on a net-positive
change). `effective_tolerance` makes the gate's resolution match the
corpus's: below `min_detectable_delta`, the gate cannot distinguish "one
document moved one rank" from "retrieval regressed" — those two produce
overlapping numbers — so it must not fail on the difference. Raising
`EVAL_GATE_TOLERANCE` still works as a floor for a larger/noisier corpus; it
just can no longer be set *below* what the corpus can resolve.

**The honest trade-off:** widening the tolerance to match resolution also
widens what counts as "not a regression." At `n = 13`, `recall@5`'s derived
tolerance is `1 / 13 ≈ 0.0769` — a real recall regression up to ~7.7
percentage points on a single query can now pass the gate silently, over 3.5x
the old fixed `0.02` (2 percentage points). This is the same
one-rank-slip-shaped noise the fix is closing for `mrr`/`ndcg@5`, applied to
`recall@5`'s coarser (binary hit/miss, not rank-weighted) step size, so it
isn't a new risk the fix introduces so much as the existing risk's exact size
made visible. `min_detectable_delta` shrinks as `1/n`, so growing the golden
corpus's gated-query count is the direct lever to tighten it back down — e.g.
doubling `n` to 26 halves every metric's derived tolerance. This is a
standing incentive to keep expanding `corpus/qrels.jsonl`, not a one-time
trade to forget about.

### Blind-spot size after the 2026-08-19 corpus growth (#265)

The corpus grew from **13 to 50 gated queries** — the prior 13 (q1–q12,
q14) plus 37 new gated ones among `qrels.jsonl` q15–q53 (that range spans 39
ids, of which q25/q26 are `abstention` and so do not count toward `n`) —
which closes the window described above:

| | `n = 13` (2026-08-12) | `n = 50` (2026-08-19) |
|---|---|---|
| `recall@5` tolerance | `1/13 ≈ 0.0769` | **`0.0200`** (floor) |
| `mrr` tolerance | `0.5/13 ≈ 0.0385` | **`0.0200`** (floor) |
| `ndcg@5` tolerance | `(1-1/log2(3))/13 ≈ 0.0284` | **`0.0200`** (floor) |
| binding term | `1/n` on all three | `EVAL_GATE_TOLERANCE` on all three |
| silent-pass window | ~7.7 percentage points | **~2 percentage points** |

**`n = 50` is where growth stops paying.** At 50 gated queries every metric's
derived `min_detectable_delta` has dropped to or below the `0.02`
`EVAL_GATE_TOLERANCE` floor, so the floor — not corpus resolution — is what
sets the tolerance. Adding a 51st query still costs labeling effort but buys
**zero** additional gate sensitivity; the next lever is lowering
`EVAL_GATE_TOLERANCE` itself, which is only safe once the corpus is large
enough to resolve the finer value (`recall@5` needs `n > 1/tolerance`, so a
`0.01` floor would require `n > 100`).

Because pooled metrics are means over the query set, the `n = 50` baseline
numbers are **not comparable** to the `n = 13` ones they replace — they
average a different, larger set of queries. The re-seed is documented in
`corpus/retrieval_baseline.json`'s `_comment`; two of nine metrics moved
down on composition alone (`keyword.recall@5` `0.8846 → 0.8600` and
`semantic.recall@5` `0.8846 → 0.8800` — the other seven rose), which the
automated ratchet cannot do by construction, so it landed as a reviewed
baseline edit.

Corpus composition at `n = 50` (abstention excluded from `n`): `general` 30,
`exact_id` 8, `paraphrase` 6, `stale_version` 3, `multi_doc_crowding` 3,
`abstention` 3 (ungated). The growth also widened the document set the corpus
exercises from 9 to 20 fixtures, pulling in the tabular (`.xlsx`, `.csv`),
binary-document (`.pdf`, `.docx`), subtitle (`.srt`, `.vtt`) and config
(`.yaml`, `.toml`) extraction paths that the 13-query corpus never touched.

`min_detectable_delta` and `effective_tolerance` live in `tests/evals/eval_gate.py`
and are unit-tested (hand-computed values) in `tests/evals/test_eval_gate.py`.
The compose test derives `n` from the same in-memory query/category mapping it
already uses to compute the pooled averages, so the tolerance is always
derived from the exact pool a given run measured over — not a hardcoded
constant that could drift from the corpus.

The `check` CLI subcommand also supports deriving `n`, for anyone invoking the
gate outside of pytest: pass `--num-queries N` directly, or `--qrels
path/to/qrels.jsonl` to have it counted (same abstention exclusion). Passing
neither preserves the pre-#236 behavior — `--tolerance` is used as a flat
value for every metric. **Precedence:** `.github/workflows/integration.yml`
does not invoke the `check` CLI at all today — the gate runs entirely inside
`test_compose_retrieval_regression.py`'s pytest assertion, which always
derives per-metric tolerance from the live corpus, using `EVAL_GATE_TOLERANCE`
only as the floor. If a caller ever does invoke `check` with an explicit
`--tolerance` alongside `--num-queries`/`--qrels`, derivation wins:
`--tolerance` is the floor under the derived value, never a way to force a
flatter (and possibly under-resolved) tolerance back on.

On a green gate on `main`, `.github/workflows/integration.yml`'s
`eval-baseline-ratchet` job ratchets the baseline up to
`max(current, baseline)` per mode/metric (never down), appends a line to
`corpus/retrieval_history.jsonl` — a durable, checked-in trend log of every
main-branch run's scores, each line written as `{sha, date, n, metrics}`
since #265 (lines appended before that carry no `n`; see
[below](#n-on-a-history-line-and-why-two-lines-may-not-be-comparable-265)) —
regenerates the baseline table published in
`README.md` and `docs/_generated/retrieval-baseline.md` (see
[below](#publishing-the-baseline)), and opens (or updates) a pull request
carrying those changes, rather than pushing to `main` directly: branch
protection rejects
direct `github-actions[bot]` pushes, so a push-based ratchet silently fails
every run (this is what left the baseline seeded at zeros for the entire time
#139 was live — see the history log's first entry for the real numbers it was
seeded with instead). The job reuses one branch
(`chore/ratchet-retrieval-baseline`) across runs; it checks for an **open** PR
specifically (`gh pr list --state open`, not `gh pr view`, which also matches
an already-merged PR on the same branch and would otherwise skip
`gh pr create` forever after the first merge) and, if one is open, pulls that
PR's own baseline/history forward before recomputing rather than resetting to
`main`'s older copy, so a not-yet-merged rise is never silently dropped. The
PR is opened with auto-merge requested so a clean ratchet still needs no human
action, but falls back to a normal maintainer-merged PR if auto-merge isn't
enabled on the repo — the same fallback applies if the optional
`RATCHET_PR_TOKEN` repo secret (a PAT or GitHub App token with
`contents:write`+`pull-requests:write`) isn't configured, since the default
`GITHUB_TOKEN` is excluded from triggering other workflow runs on the push/PR
it creates and the PR's required check (`ci.yml`) won't fire on its own
without it. On gate failure (push-to-main or nightly), the
`eval-regression-alert` job files or updates an issue labeled
`retrieval-eval-regression`. This does **not** gate PRs — the full Compose
stack stays too slow/expensive to run on every PR (see the note at the top of
`integration.yml`); regressions are caught post-merge, same as the rest of
this workflow.

The golden corpus (`corpus/qrels.jsonl`) tags each judgment with an optional
`category`: `general`, `exact_id`, `stale_version`, `paraphrase`, `abstention`
(a query with no relevant document — the correct signal is zero recall/MRR/
nDCG, not a fabricated match), `tabular` / `email` / `slides`
([below](#tabular-email-and-slide-fixtures-199)), or `multi_doc_crowding` (a query with 2+
genuinely relevant documents where one has many more chunks than the other —
`q14`, `rate-limiting-deep-dive.txt` (5 chunks) vs.
`rate-limit-quick-reference.txt` (1 chunk) — exercising the scenario
per-document diversification, #146, exists to fix: a naive score-sorted
top-k can crowd the shorter document out entirely). Per-category scores are
printed and written to the eval report (`_by_category`) for visibility; only
the per-mode pooled averages are gated, and `abstention` queries are excluded
from that pool since they can never contribute a positive score by
construction. Permission/tenancy boundaries are deliberately not a category
here — that's owned by the `security` marker suite, not this ranking-quality
corpus.

### Tabular, email and slide fixtures (#199)

The corpus holds multi-chunk CSV, XLSX, EML and PPTX fixtures with 22 judged
queries. Each of those queries also names an `answer`: text that a returned
chunk must contain (a list means any one of them). It must be the fact asked for,
not words the query already has. `answer@5` is the share of them whose answer text is in the
top five chunks, and it is gated like the other metrics.

`answer@5` exists because document-level metrics cannot see a tabular chunking
regression. Re-ingesting the CSV and XLSX fixtures with
`chunking_strategy=sentences` instead of row-based chunking left semantic
recall@5, MRR and nDCG@5 unchanged, while semantic `answer@5` dropped by two
queries.

This took the corpus from 50 to 72 gated queries, so the baseline was re-seeded:

| Mode | Metric | Old baseline (n = 50) | Same 50 queries, 2026-12-24 | New baseline (n = 72) |
|---|---|---|---|---|
| semantic | recall@5 / MRR / nDCG@5 | 0.880 / 0.798 / 0.768 | 0.900 / 0.856 / 0.803 | 0.931 / 0.900 / 0.862 |
| hybrid | recall@5 / MRR / nDCG@5 | 0.910 / 0.885 / 0.844 | 0.920 / 0.915 / 0.854 | 0.944 / 0.936 / 0.894 |
| keyword | recall@5 / MRR / nDCG@5 | 0.860 / 0.841 / 0.796 | 0.860 / 0.854 / 0.798 | 0.903 / 0.889 / 0.855 |

The step from the third to the fourth column is not better retrieval. The new
documents each have their own topic, so all 22 new queries find the right
document first and lift the average.

Queries marked `"off_topic": true` ask about something the corpus does not cover
at all. The other `abstention` queries ask for a missing fact about a subject it
does cover.

### Publishing the baseline

`tests/evals/render_baseline_table.py` renders `corpus/retrieval_baseline.json`
into two surfaces from the same table: the marker-delimited block in
`README.md` (#158), and `docs/_generated/retrieval-baseline.md`, which this
page includes via `pymdownx.snippets` so the MkDocs site shows the live
numbers (#153). `README.md` is excluded from the docs site (it would collide
with `docs/index.md`), so the snippet is the site-visible copy.

```bash
# from services/inh-public-api-svc
uv run python -m tests.evals.render_baseline_table \
  --baseline tests/evals/corpus/retrieval_baseline.json \
  --readme ../../README.md \
  --docs-snippet ../../docs/_generated/retrieval-baseline.md
```

Invoke it as `python -m` from the service directory, not as a bare script path
from the repo root: it imports `load_metrics` from `eval_gate` rather than
keeping a second copy of the doc-key-dropping parse, and only `-m` puts the
`tests` package on `sys.path`. At least one of `--readme` / `--docs-snippet`
is required.

The README rewrite touches only the text between
`<!-- retrieval-baseline:start -->` and `<!-- retrieval-baseline:end -->`, and
fails (exit 1) if that marker pair is missing rather than silently leaving the
README stale. Output is a pure function of the baseline, so re-running against
an unchanged baseline is a no-op — the `eval-baseline-ratchet` job relies on
that to keep `README.md` and the docs snippet out of its commit unless the
numbers actually moved.

### `n` on a history line, and why two lines may not be comparable (#265)

Every history line carries `n`, the gated golden-query count that produced
it, read from `qrels.jsonl` by the same `load_qrels_query_count` helper the
gate derives its tolerance from — so the recorded `n` can never disagree with
the one the gate actually used.

It is there because **a history line is a pooled mean over the corpus, so two
lines are only comparable when `n` matches.** The 2026-08-19 growth from 13 to
50 gated queries moved every metric for reasons that have nothing to do with
retrieval quality — a larger, differently-composed question set, not better or
worse search. Without `n` on the line, that discontinuity is invisible and the
log reads as one continuous trend spanning two different corpora, which is how
a composition change gets misread as a quality regression (or a quality
regression gets excused as a composition change).

Lines written before the field existed have **no** `n` key. They are not
assumed to be any particular size: the corpus also grew during #139, so
backfilling a single value across the pre-#265 log would have invented
precision the log never had. Treat a missing `n` as unknown, and do not
compare such a line against one that has it.

It renders the **baseline**, not `retrieval_history.jsonl`, deliberately: a
history line is appended on every main-branch run (each with a fresh
timestamp, so never a no-op), so rendering history would rewrite `README.md`
and the docs snippet on every run. The baseline moves only on a real
improvement. The baseline is also a per-metric `max()` across runs, so the
block reports it as a floor and carries no single commit SHA — stamping one
would misattribute values that came from different commits.

Because the ratchet job commits `README.md` and
`docs/_generated/retrieval-baseline.md`, both are in the workflow's
`paths-ignore`; without that, merging a ratchet PR would re-trigger
`integration.yml` and recreate the unbounded ratchet loop that the
`retrieval_baseline.json`/`retrieval_history.jsonl` exclusions already prevent.

## Benchmark JSON report artifacts (REQ-EVL-3)

The live Compose benchmarks (`benchmark` + `compose`, both services) each
write a JSON summary alongside printing to stdout, so a run's numbers survive
past the CI log — same principle as the retrieval-eval report above, not just
for retrieval:

- **public-api search benchmarks** (`test_search_latency_throughput.py`) write
  `search-benchmark-report.json` with `search_latency` (p50/p95/p99/min/max
  ms) and `search_throughput` (QPS) keys, each carrying the commit SHA the run
  measured. `tests/benchmark/run_search_benchmark.py::write_benchmark_report`
  merges rather than overwrites, since both tests share one file within a run;
  the standalone CLI (`run_search_benchmark.py`) writes the same shape under a
  `cli_search` key via its own `--report` flag.
- **public-api MCP round-trip benchmark** (`test_mcp_round_trip.py`, #396)
  writes the same p50/p95/p99/min/max shape under `mcp_search_documents_latency`,
  `mcp_tool_profile_latency` (when a pack is bound, see below), and
  `mcp_search_documents_latency_oauth` (when a real bearer token is supplied)
  to the SAME `search-benchmark-report.json` — see
  [MCP retrieval latency](#mcp-retrieval-latency-396) below.
- **ingestion throughput benchmark** (`test_ingestion_throughput.py`) writes
  `ingestion-benchmark-report.json` with an `ingestion_throughput` key
  (`docs_per_sec`, `elapsed_s`, `batch_size`, commit SHA), via the sibling
  `tests/benchmark/benchmark_report.py` helper (duplicated rather than shared
  across services — separate Python packages, no common dependency between
  them).

Both are uploaded as CI artifacts (`search-benchmark-report`,
`ingestion-benchmark-report`) by `integration.yml`'s `compose-integration` job,
`if: always()` so a benchmark failure still leaves the partial numbers
retrievable. Override the output path locally with the `BENCHMARK_REPORT` env
var. These are visibility only — no CI gate reads them back; the loose
SLO assertions already in the tests are what fails the build on a gross
regression.

## MCP retrieval latency (#396)

#396 sets a p95 < 3000ms target for end-to-end retrieval **via MCP**
specifically (as opposed to REST's `/v1/search`, already covered by
[the benchmarks above](#benchmark-json-report-artifacts-req-evl-3)). Two
tests, at two different layers:

- **Live round trip** (`tests/benchmark/test_mcp_round_trip.py`, `compose` +
  `benchmark`): opens a real Streamable-HTTP MCP session against a booted
  stack and sends real `tools/call` JSON-RPC requests for `search_documents`
  and (when the benchmark workspace has one bound) a vertical-pack tool-profile
  tool (#392) -- network, auth, the real search backend, everything. Asserts
  p95 < `MCP_P95_LATENCY_SLO_MS` (default 3000, #396's own target; raise it
  for a demonstrably slower CI runner, same escape hatch the REST benchmark
  uses). Run it with:

  ```bash
  make dev
  cd services/inh-public-api-svc
  uv run pytest tests/benchmark/test_mcp_round_trip.py -m 'benchmark and compose' -v --no-cov
  ```

  The tool-profile case skips (doesn't fail) unless the stack's benchmark
  workspace (`INTEGRATION_WORKSPACE_ID`, default `ws_local_001`) has a
  vertical pack bound via `WORKSPACE_VERTICAL_PACKS` / `VERTICAL_PACKS_DIR`
  (see `src/services/workspace_pack.py`) -- neither `make dev`'s default
  compose config nor `integration.yml`'s CI job sets either today. The OAuth
  case skips unless `INTEGRATION_OAUTH_TOKEN` (a bearer token from a real
  authorization server pointed at the stack) is set -- the compose stack has
  no IdP to mint one against, the same limit
  `test_compose_mcp_oauth.py` documents for the discovery handshake.

- **Offline dispatch-overhead micro-benchmark**
  (`tests/benchmark/test_mcp_dispatch_overhead.py`, no marker -- runs in the
  default suite, including in an environment with no Compose stack at all):
  the search **backend is mocked** (`SearchService.search` returns instantly),
  isolating OUR OWN per-call cost -- API-key/permission checks, tool-profile
  resolution (workspace-pack lookup + caching, #392), audit-event construction
  (#393), and JSON-serializing the structured response -- from network/DB/
  vector-store latency. Runs both the built-in `search_documents` (stdio) and
  a tool-profile tool (`search_sections`, over the real Streamable HTTP
  dispatcher) through a warm-up pass, then 200 measured calls each, and
  asserts p95 < `MCP_DISPATCH_P95_MS` (default 50ms -- ~1/60th of #396's
  budget, loose on purpose so it never flakes; see the file's own docstring).

  Measured on this sandbox (mocked DB/search, no Compose stack, 200 calls after
  20 warm-up):

  | path                                   | p50     | p95     | max     |
  |-----------------------------------------|---------|---------|---------|
  | `search_documents` (stdio)              | 3.65ms  | 5.44ms  | 8.73ms  |
  | `search_sections` tool profile (HTTP)   | 1.70ms  | 2.57ms  | 5.57ms  |

  Both are far inside the 50ms ceiling and negligible against the 3000ms
  end-to-end budget. Profiling (`cProfile` over 500 warm calls) found that
  ~90% of `search_documents`'s dispatch time is the `mcp` SDK's own
  `jsonschema.validate(instance, schema)` call in
  `mcp.server.lowlevel.server.Server.call_tool`'s wrapper -- `validate()` is
  the convenience function that re-runs `Validator.check_schema(schema)` (full
  meta-schema validation of the STATIC tool schema) on every single call, a
  cost `jsonschema`'s own docs call out ("if you intend to validate multiple
  instances with the same schema, you likely would prefer using the
  `Validator.validate` method directly on a specific validator"). This lives
  inside the pinned third-party `mcp` dependency, not this codebase, and even
  at ~4-8ms/call it is nowhere near #396's 3000ms budget (network + DB +
  vector-search latency dominates any real deployment by orders of magnitude),
  so it was left as a documented finding rather than papered over with a
  monkeypatch of vendored SDK internals -- see the tracked follow-up.

  Every other hotspot #396 named was already handled as of this issue's HEAD
  (`bce690b`), confirmed here by the same profiling pass rather than assumed:
  - `resolve_workspace_pack` / `discover_all_packs` (`src/services/workspace_pack.py`):
    `lru_cache`d by `packs_dir` (#390) -- a pack's YAML is parsed once per
    worker process, not per call.
  - JWKS fetch (`src/services/auth.py::_get_jwks_client`): a process-wide
    cached `PyJWKClient` with `lifespan=settings.oauth_jwks_cache_seconds`,
    not refetched per call (#295).
  - `list_tools` rebuilding tool-profile `ToolDef`s per call
    (`tool_profiles.resolve_profile_tools`): necessarily per-call (a caller's
    bound pack can change between calls, and workspace authorization must be
    re-checked every time -- #180's "re-validate on every call" posture), but
    the pack lookup it calls into is the same cached `resolve_workspace_pack`
    above, so this profiled at ~1-2ms of the ~2.6ms p95 measured for the
    tool-profile path.
  - Per-call DB lookups (`validate_api_key`, `get_authorized_workspace_ids`):
    deliberately NOT cached -- re-checked on every call so key revocation and
    workspace-membership changes take effect immediately (see #180's and
    #138's comments in `src/services/auth.py`); caching these would trade a
    few milliseconds for a real security regression, so they were left alone.
  - The MCP SDK re-calling `list_tools` on a `call_tool` cache MISS
    (`mcp.server.lowlevel.server.Server._get_cached_tool_definition`): the
    SDK caches by tool name for the `Server` instance's whole process
    lifetime (`src/main.py` builds it once, not per request), so this cost is
    paid once per unique tool name for the life of the process, not per call.

## Pilot-flow E2E (vertical pack, #390-#395)

`services/inh-public-api-svc/tests/integration/test_compose_pilot_flow.py`
(`compose`) proves the whole pilot path against a booted stack, one ordered step
each: (a) a synthetic `.docx` (numbered sections, `1` / `1.1` / `(a)` outline
numbering, a table) is ingested with a `source_url`; (b) chunks split at the
numbered sections with the parent heading and the pack's rule tags; (c) over MCP
Streamable HTTP `tools/list` shows the pack's profile tool and a filtered call
returns text, tags, section heading and `source_url`; (d) that call is in Mongo
`audit_logs` with principal, surface, tool name and returned chunk ids; (e) a
second document repeating a section bumps the older chunk's `reuse_count`; (f) a
`viewer` member can search the owner's documents but not upload, and loses access
when removed; (g) `POST /admin/workspaces/{id}/purge` verifies zero residue.

It reads the pack from `E2E_VERTICAL_PACK_DIR` (any directory with a top-level
`vertical.yaml`) and derives tool, filter and tag triggers from the pack's own
files, so it holds no domain terms; it skips when the variable is unset. The
stack must be booted with that pack mounted and the workspace bound, which
`docker-compose.pilot-e2e.yml` does (default pack: the generic
`tests/fixtures/handbook_pack`):

```bash
export E2E_VERTICAL_PACK_DIR=$PWD/services/inh-public-api-svc/tests/fixtures/handbook_pack
docker compose -f docker-compose.yml -f docker-compose.pilot-e2e.yml up -d --build --wait
make bootstrap
cd services/inh-public-api-svc
uv run pytest tests/integration/test_compose_pilot_flow.py -m compose --no-cov
```

For another pack also export `E2E_VERTICAL_PACK_NAME=<name in its vertical.yaml>`
before `docker compose up`. A purge is terminal for a workspace id (the engine
then refuses new ingest), so the test lifts that marker on start and purges
again at the end -- always run it against a throwaway stack, never a workspace
you care about. Binding the same override to the benchmark workspace
(`E2E_PILOT_WORKSPACE_ID=ws_local_001`) also enables the tool-profile case of
the [MCP round-trip benchmark](#mcp-retrieval-latency-396).

## Coverage

Coverage is enabled by default (`--cov=src --cov-report=term-missing`). To run
without it (faster, or to avoid coverage gates while iterating):

```bash
uv run pytest --no-cov
```

## Release gate

The suites that must pass before tagging — and how to run them in one shot via
`make release-check` — are documented in
[docs/maintainers/release_acceptance_matrix.md](maintainers/release_acceptance_matrix.md).
