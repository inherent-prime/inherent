---
search:
  exclude: true
---

# Image scanning

[`image-scan.yml`](https://github.com/inherent-prime/inherent/blob/main/.github/workflows/image-scan.yml)
scans the `ingestion`, `ingestion-asr` and `public-api` images with Trivy. It
fails on **critical vulnerabilities that have a fixed version**. Highs, and
anything without a fix, are counted in the job summary but do not fail it.

| Runs | On failure |
|---|---|
| Daily and on demand, on `main` | Opens or updates one issue labelled `image-vulnerability` |
| Pull requests that change what goes into an image | Red check and one comment with the findings, updated by later scans. It is not a required check |

Only `linux/amd64` is scanned.

## When a scan fails

- **A package is listed:** upgrade it to the "Fixed in" version, for example
  `uv lock -P <package>` in the service folder. Run the service's tests, then
  scan again. Rust packages such as `zip` come from inside a Python package
  (`temporalio`), so upgrade that one.
- **"Scan broken":** the image was not checked. Open the run and look for a
  failed build, download or Trivy error. Re-run the workflow if it was a network
  problem.
- **A pull request fails on a package it did not touch:** the scan covers the
  whole image, not only the change. `main` has the same problem, so fix it
  in a separate pull request.

The issue gets a comment only when the result changes. Close it once a scan of
`main` passes. If a later scan fails, a new issue opens.

## Scan locally

```bash
docker build -f services/inh-ingestion-svc/Dockerfile -t scan:ingestion .
python3 scripts/scan_image.py scan scan:ingestion --name ingestion --output /tmp/ingestion.json
```

Exit codes: `0` clean, `1` fixable critical found, `2` scan broken. For the ASR
image, build with `--build-arg WITH_ASR=1`.

## Exceptions

Use one only when a fix exists but cannot be used yet. Add it to
[`.github/image-scan-exceptions.json`](https://github.com/inherent-prime/inherent/blob/main/.github/image-scan-exceptions.json):

```json
[
  {
    "image": "ingestion",
    "id": "CVE-2026-0000",
    "package": "zip",
    "path": "opt/venv/lib/python3.11/site-packages/example/Cargo.lock",
    "expires": "2027-01-31",
    "reason": "No release of example ships the fix yet. Upstream issue: <link>"
  }
]
```

Copy the package, ID and path from the job summary or the issue. An exception
covers one path in one image, so the ASR image needs its own entry. All fields
are required, and `expires` can be at most 30 days ahead. A malformed entry breaks
the scan. After the date, the finding fails the scan again.

Trivy's own `.trivyignore` and `trivy.yaml` files are not read.

## Upgrade Trivy

Change `TRIVY_VERSION` and `TRIVY_SHA256` together. Take the checksum from the
release's `checksums.txt` and compare it with the file you downloaded yourself.
