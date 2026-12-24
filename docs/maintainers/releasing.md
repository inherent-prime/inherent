---
search:
  exclude: true
---

# Releasing

A maintainer starts every release and approves the publish. The checks after
that are automated and fail closed: a check that cannot run fails or shows as
skipped, it never passes.

## Versioning

Versions follow [SemVer](https://semver.org/). Pick the bump by the most
significant change in the release unit:

| Bump | When | Examples |
| --- | --- | --- |
| patch | Backward-compatible fix; no new surface | Fix a wrong status code; correct a metrics label; repair a migration bug |
| minor | Backward-compatible addition or behavior change | New REST route or CLI command; new optional setting; new accepted file type |
| major | Breaking change to a documented surface | Remove or rename a route, CLI flag or env var; incompatible message-schema change |

**Pre-1.0 policy.** `0.x` packages may include breaking changes in a minor
bump. Call them out in `CHANGELOG.md` under Breaking with an **Upgrade:**
note. Use patch only for fixes.

**Per-package rules.**

- **Services and CLI** (`inh-ingestion-svc`, `inh-public-api-svc`, `inh-cli`)
  move together: they share ONE version, which every release bumps in all
  three `pyproject.toml` files (and `uv.lock`) even if one package did not
  change. `/health/ready` reports this version, so a stale one misleads
  operators (#410). `scripts/check_release.py versions` requires the three
  versions, their `uv.lock` entries and the newest `CHANGELOG.md` release to be
  equal. It runs in every CI run (`tests/test_package_versions.py`) and, with
  the pushed tag, as the first job of `publish.yml`.
- **Contracts** (`inh-contracts`) keeps its own independent SemVer, because it
  is the wire/schema contract that consumers pin: a breaking schema change is a
  major bump even when the services stay at `0.x`.
- The git tag `vX.Y.Z` must equal the shared version (see
  [Image tags and service versions](#image-tags-and-service-versions)).

## Release Checklist

0. Bump the shared `version` in the ingestion, public-api and cli
   `pyproject.toml` files (see [Versioning](#versioning)), then regenerate each
   `uv.lock` (`uv lock --project services/<svc>`) — the lock pins the version
   and the images build from it (#226). Bump `inh-contracts` only when its
   schemas changed. Do this in the same change that cuts the changelog
   (step 4); CI fails when only one of the two is done. Check before tagging:
   ```bash
   python3 scripts/check_release.py versions --tag vX.Y.Z
   ```
1. Confirm README and service docs match the shipped behavior.
2. Run the offline release-acceptance suites in one shot:
   ```bash
   make release-check
   ```
   This runs `make check` plus the public-api `contract` + `security` suites and
   the ingestion `eval` + `failure_injection` suites. It needs PostgreSQL
   (`docker compose up -d --wait postgres`) and runs in its own throwaway
   database there, not in your dev data. It fails without PostgreSQL, when a
   suite runs fewer tests than its floor, or when a service or CLI suite skips
   more than 5% (root `tests/`: 30%). The slow Compose e2e gate
   is **not** part of this target — it runs in CI via `integration.yml` (or
   locally via `make dev` + `make test-integration`).
3. Confirm the latest `integration.yml` (Compose e2e gate) and coverage floors
   are green in CI.
4. Cut the changelog: rename `[Unreleased]` in `CHANGELOG.md` to
   `[X.Y.Z] — YYYY-MM-DD` (bare version + date — no codename or theme) and
   add a fresh empty `[Unreleased]` above it. Thanks to the CLAUDE.md
   release-tagging rule, every shipped change is already listed — do not
   reconstruct history at release time.
5. Tag from a clean commit history that does not include unpublished or private planning artifacts (`docs/superpowers/` specs and plans are public by policy).
6. Write the GitHub Release as a **draft** right after pushing the final tag:
   ```bash
   gh release create vX.Y.Z --verify-tag --draft \
     --title "vX.Y.Z" \
     --notes-file <notes.md>
   ```
   Do not publish it yourself: `publish.yml` does, once the published images
   pass their checks (see [Cutting an image release](#cutting-an-image-release)).
   The title is the bare tag — no codename, no theme, no ` — <name>` suffix.
   The notes body is the changelog section condensed to one-line bullets:
   lead with a package-versions line, then Added/Changed/Fixed/Security/
   Breaking/Upgrade category headings (each bullet ending `(#PR)`), and close
   with a link to `CHANGELOG.md`. No prose intro, no TL;DR, no emoji beyond
   `⚠️` on breaking bullets — an agent should be able to scan it.
   The **Upgrade** section must name every migration new since the last
   **published** release by number (`026`, or a range such as `022–025`). Skip
   versions whose release failed: users never upgraded through them.
   ```bash
   git diff --name-only --diff-filter=A v<last published> vX.Y.Z -- '*/migrations/*.sql'
   ```
   When deployment files changed, also add the result of the
   [manual VM check](#manual-vm-check).
7. Verify the `Docs` workflow deployed green on `main` and the site's
   Release Notes page shows the new version.

The full set of gating suites, coverage floors, and the README-claim → test
mapping is in the
[release acceptance matrix](release_acceptance_matrix.md).

## Publishing Images

The two custom services are published to the GitHub Container Registry so users
can run the stack without building:

- `ghcr.io/inherent-prime/ingestion-svc`
- `ghcr.io/inherent-prime/public-api-svc`

The other eight services in the stack are upstream OSS images and are **not**
republished — `docker-compose.release.yml` pulls them from their own public
registries. Consumers run the stack with that file (see the README
"Run from published images" section).

### Image tags and service versions

The published image tag comes from the pushed git tag. One release publishes
**both** images under it, and `docker-compose.release.yml` selects them with one
`INHERENT_VERSION`. `/health/ready`, `whoami` and the ingestion `/health` report
the shared package version, so the two must be equal: `publish.yml` refuses a
`vX.Y.Z` tag before building anything when they differ. A `vX.Y.Z-rcN` tag may
carry the final version `X.Y.Z` (candidate and final are usually the same
commit) or `X.Y.ZrcN`.

### Approval gate (required, one-time setup)

`.github/workflows/publish.yml` builds both images, plus the
`ingestion-svc:<tag>-asr` speech-to-text variant (#430), on a `v*` tag, then the push
job is bound to the **`release-publish`** GitHub Environment. To make publishing
require human sign-off, configure that environment once in
**Settings → Environments → `release-publish` → Required reviewers** (add the
maintainers who may approve a publish). Until reviewers are configured the push
job runs without pausing.

### Cutting an image release

1. Complete the [Release Checklist](#release-checklist) above and merge the
   release commit to `main`.
2. Push a release-candidate tag, let CI build, then approve to publish:
   ```bash
   git tag vX.Y.Z-rc1 && git push origin vX.Y.Z-rc1   # candidate
   ```
   A `-rcN` tag publishes `:X.Y.Z-rcN` only — it never moves `:latest`.
3. When the candidate is accepted (including the
   [manual VM check](#manual-vm-check), if this release needs it), push the final
   tag:
   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z           # final
   ```
   A final (non-`rc`) tag publishes `:X.Y.Z`, `:X.Y`, and moves `:latest`.
4. In both cases, the workflow pauses on the `release-publish` environment until
   a reviewer approves the run in the **Actions** tab. Nothing is pushed to GHCR
   without that approval.
5. After the push, `verify-published` pulls the exact images just published
   (anonymously, as a consumer does), boots `docker-compose.release.yml` with
   them, checks that both services report the released version, and runs the
   `smoke and compose` suites with no skips allowed. It runs for candidates too.
   If it fails, do not announce the version: fix on `main` and release the next
   patch or candidate. The push has already moved `:latest` on a final tag, so
   always get a candidate through this job first.
6. On a final tag, `github-release` then checks the draft from step 6 of the
   [Release Checklist](#release-checklist) and publishes it. It fails when the
   draft is missing or its Upgrade section misses a migration: fix the draft and
   re-run the failed job.
7. `release-consistency` confirms the result: tag, `CHANGELOG.md` section,
   published Release, both images (every platform built from the tagged commit)
   and the migration list. The same check runs daily for the newest `CHANGELOG.md` release, so a changelog cut without a tag
   or Release turns red the next day, and also when someone publishes a Release
   by hand. Run it yourself:
   ```bash
   python3 scripts/check_release.py published --tag vX.Y.Z
   ```

Candidates get no GitHub Release from the workflow. If you want one, create it
with `--prerelease` after `verify-published` passed.

**Not covered by these jobs:** the arm64 images and the
`ingestion-svc:<tag>-asr` variant are published but not booted, and nothing runs
on a real VM. That is what the check below is for.

`make release-images` prints these steps.

### Manual VM check

Run this on the release candidate when deployment files changed since the last
published release:

```bash
git diff --name-only v<last published> vX.Y.Z-rcN -- docker-compose.release.yml \
  '*Dockerfile' services/inh-cli/src/inh_cli/stack.py docs/deploy/
```

No output: skip it. Otherwise use a fresh VM set up as in
[docs/deploy/production.md](../deploy/production.md), with the candidate's
images, one uploaded document and a TLS reverse proxy:

- [ ] **Reboot:** `sudo reboot`, then without touching the stack:
  `docker ps` shows the services healthy and search still finds the document.
- [ ] **Exposed ports:** `nmap -Pn -p- <vm-ip>` from another machine shows only
  SSH, the proxy (80/443), and `18000` if the firewall does not block it.
  Databases, Temporal, ingestion and metrics must not appear.
- [ ] **TLS:** `curl -fsS https://<host>/health` works without `-k`, and plain
  HTTP redirects or is refused.
- [ ] **Full disk:** fill it (`fallocate -l <free space> /var/tmp/fill`) and
  upload a document. It must be rejected or end as `failed`, never `processed`
  without being searchable. Delete the file, restart the stack if needed: a new
  upload becomes searchable and the old document is still found.

Record the outcome under **Upgrade** in the GitHub Release, for example
`- VM check on v0.10.0-rc1: reboot, ports, TLS, full disk passed`. If an item
failed or was skipped, say so there with the reason.

### Republishing images

Run the publish workflow via `workflow_dispatch` on the tag. It rebuilds and
pushes all images, needs the `release-publish` approval, and runs
`verify-published` again. On a branch it pushes `branch-<name>` and
`sha-<commit>` tags and verifies the `sha-<commit>` ones.

## Publishing Python packages

`publish.yml` also builds `inh-contracts` and `inherent`. The CLI wheel pins
`inh-contracts>=2.2,<3`; publishing both keeps an installed CLI independent of
the repository checkout.

The environment is **per package**, not shared (#386): PyPI's Trusted
Publisher match key is (owner, repository, workflow, environment), which
cannot see which matrix package is publishing. A single shared environment
makes `inherent` and `inh-contracts` present an identical OIDC `sub` claim,
so PyPI accepts a Trusted Publisher registration for whichever project
claims that tuple first and refuses the other outright.

Configure **Settings → Environments → `pypi-publish-inh-contracts` →
Required reviewers** and **`pypi-publish-inherent` → Required reviewers**
(two separate environments). Then, for **each** package, configure a PyPI
*and* a TestPyPI Trusted Publisher naming that package's own environment —
four registrations total:

| PyPI project name | Owner | Repository | Workflow | Environment name |
| --- | --- | --- | --- | --- |
| `inh-contracts` | `inherent-prime` | `inherent` | `publish.yml` | `pypi-publish-inh-contracts` |
| `inherent` | `inherent-prime` | `inherent` | `publish.yml` | `pypi-publish-inherent` |

Repeat both rows on [test.pypi.org](https://test.pypi.org). A prerelease tag
publishes to TestPyPI; a final tag publishes to PyPI. The workflow uses OIDC
and stores no package-upload token. It builds a clean virtual environment
from the two wheels, runs `inherent --version`, and checks that the bundled
release Compose file is present before approval.

## Documentation Rule

Do not publish a release if the root README or service READMEs describe endpoints, ports, or workflows that the repository does not currently support.
