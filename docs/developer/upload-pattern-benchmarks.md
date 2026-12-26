---
search:
  exclude: true
---

# Upload pattern benchmarks

What each upload pattern saves, measured on the local Compose stack.
Measured 2026-12-26 at `04d4d30` (v0.10.0). Re-measure after changing the
embedder, chunking, dedup or the message queue.

## Setup

- CPU: Ryzen 7 4800H (16 threads), TEI `cpu-1.6`, `bge-small-en-v1.5`. Compose defaults, rate limiting off.
- GPU: RTX 3050 Laptop (4 GB), the same model at f16 on `llama-server` through `EMBEDDING_PROVIDER=openai_compatible`.
- Files: random English-like plain text.
- "Done" means the `stats_updated` event exists for the newest run. Do not time
  against `status=processed`: it is set before the vectors are stored.
- Other desktop load was present during the CPU runs. In one check it cut
  embedding speed by up to about half. Treat CPU times as approximate.
- Storage was s3rver on the same machine. Real S3 adds network time.

## Idempotency: repeating the same upload

Median time until the document is done. "No dedup" clears the stored
`content_hash` first, so the same bytes take the full path.

| File | Chunks | CPU, no dedup | GPU, no dedup | Dedup hit | Runs (CPU / GPU) |
|---|---|---|---|---|---|
| 2 KB | 3 | 1.56 s | 1.54 s | 16 ms | 8 / 4 |
| 100 KB | 155 | 8.78 s | 2.80 s | 15 ms | 4 / 4 |
| 1 MB | ~1,546 | 71.6 s | 15.5 s | 19 ms | 1 / 2 |

- The saving is embedding time: the vector stage is over 99% of a 1 MB run on CPU.
- A GPU does not help tiny files. About 1 s of the vector stage is not embedding.
- The check costs under 1 ms at these sizes: SHA-256 of 1 MB takes 0.5 ms, an
  indexed lookup in 1M synthetic rows takes 0.2 ms.
- Dedup works on whole files. A one-byte edit reprocesses everything.
- A redelivered queue message also reprocesses everything. The Postgres chunk
  count stays correct.

## Embedding throughput

256 chunks of 800 characters, batches of 32, 2 in flight.

| Server | Chunks/s |
|---|---|
| `llama-server`, GPU | 122 |
| `llama-server`, CPU | 21–23 |
| TEI, CPU (default) | 20–22 |

Compare the two `llama-server` rows for the hardware difference (about 5x).

## Dedup under concurrency

Documents created when identical content is uploaded at the same time. The
correct answer is 1. The lookup and the insert are separate steps, so
simultaneous uploads can all miss.

| Simultaneous uploads | Documents created, 5 trials |
|---|---|
| 2 | 1, 2, 2, 2, 2 |
| 5 | 5, 5, 5, 5, 5 |
| 20 | 8, 8, 11, 13, 7 |
| 2, sent 30 ms apart | 1, 1, 1, 1, 1 |

## Fail Fast

| File | Time to fail | Rejected at upload |
|---|---|---|
| Wrong type, wrong extension, empty, fake PDF | 10–16 ms | Yes |
| 200 MB (limit 50 MB) | 926 ms | Yes, after the full body is read |
| Corrupt PDF, DOCX or JSON | 0.3–0.7 s (one run each) | No, fails in extraction |

Corrupt files fail before embedding, so they cost little compute.

## Claim Check: S3 reference or file in the message

An isolated Valkey with the Compose flags (`128mb`, `allkeys-lru`).

| File | S3 + reference | Inline | Inline messages before failure |
|---|---|---|---|
| 2 KB | 4.4 ms | 0.4 ms | not measured |
| 1 MB | 10.4 ms | 6.7 ms | 83 |
| 10 MB | 62 ms | 76 ms | not measured |
| 50 MB | 273 ms (one run) | out of memory | 0 |

- The benefit is capacity, not speed. About 165,000 references fit.
- Processed messages count towards that limit, because the stream is never
  trimmed. At the limit Valkey evicts the whole stream. See
  [Production hardening](../deploy/production.md).
- Temporal rejected a 2.2 MB payload, so inline files could not reach a workflow either.

## Producer–Consumer

CPU only.

| Test | Result |
|---|---|
| 1 MB upload | Response in 46 ms, done in 72 s |
| 50 uploads of 20 KB at once | All accepted in 1.4 s, all done in 138 s |
| Worker stopped during 10 uploads | 10 of 10 recovered |
| Worker killed during a 1 MB file | Recovered, done after 271 s |

The queue absorbs bursts. It does not add throughput.

## Related issues

- [#482](https://github.com/inherent-prime/inherent/issues/482): a lost upload cannot be retried
- [#483](https://github.com/inherent-prime/inherent/issues/483): an edit that matches another document is dropped
- [#484](https://github.com/inherent-prime/inherent/issues/484): Valkey can evict the whole queue
- [#485](https://github.com/inherent-prime/inherent/issues/485): `processed` is set before the document is searchable
- [#486](https://github.com/inherent-prime/inherent/issues/486): simultaneous identical uploads create duplicates
- [#487](https://github.com/inherent-prime/inherent/issues/487): the size limit is checked after the full read
- [#488](https://github.com/inherent-prime/inherent/issues/488): replaced files stay in S3
