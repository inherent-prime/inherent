# PR security checklist

**Every PR is checked against this list and the [threat model](application.md) before merge.**

1. Pick the threats the change touches. No threat fits: write `Threats: none - <reason>`.
2. Answer each question under those threats. A "no" blocks the merge.
3. Fill in `## Security` in the PR description, with a line of evidence per threat.

```markdown
## Security

Threats: T1, T7

- T1: new route uses `resolve_workspace_read`; `test_workspace_isolation.py` covers a foreign id
- T7: `limit` capped at 100
```

**Found an exploitable flaw in code that is already released?** Do not describe it in the PR.
Follow the [security policy](../community/security.md).

## Questions

### T1 — Tenant isolation

- [ ] Does each new query, route, tool and event filter by a workspace the caller was authorized for?
- [ ] Do REST and MCP use the same authorization function?
- [ ] Do "missing" and "not yours" look identical?
- [ ] Does a test try the action with another tenant's id, and as a viewer if it writes?

### T2 — Credentials

- [ ] Does each new route or tool require the smallest permission that works?
- [ ] Does it refuse when a lookup fails?
- [ ] Are secrets compared in constant time and stored hashed?

### T3 — Leaks

- [ ] Are logs, errors, metrics and workflow history free of keys, tokens and customer text?
- [ ] Is conversation text redacted before it is stored or embedded?

### T4 — Deletion

- [ ] Is each new place that holds customer data covered by delete and by workspace purge?
- [ ] Does the operation report failure when it cannot verify the result?

### T5 — Hostile input

- [ ] Are size, count, depth and decompressed size limited before the work starts?
- [ ] Is XML parsed with `defusedxml`?
- [ ] Do values reach SQL, GraphQL, paths and shells only as bound or escaped data?
- [ ] Can a caller make the server fetch a URL? If so, are internal addresses refused, also after redirects and at connect time?

### T6 — Prompt injection

- [ ] Is new text that reaches an agent treated as data and given a `content_risk`?
- [ ] Can stored text trigger a write or delete without the caller asking for it?

### T7 — Exhaustion

- [ ] Do new lists, strings, batches and fan-outs have a maximum?
- [ ] Do the rate limit and quota apply on both REST and MCP?

### T8 — Supply chain

- [ ] Is each new dependency needed, maintained and locked?
- [ ] Do workflow jobs have the least permissions, and is event text passed through `env:`?

### T9 — Deployment

- [ ] Is the default setting the safe one?
- [ ] Do new ports bind to loopback, and are new secrets required instead of given a default?

### T10 — Audit

- [ ] Does each new retrieval or destructive action leave a record of who did it, also when denied?

### Always

- [ ] No secret, customer data or unfixed exploit in the diff or the PR text
- [ ] No security test removed or weakened
- [ ] Threat model updated if an entry point, store, credential, control or accepted risk changed

## What CI checks

The `Conventions` check runs `scripts/ci/check_security_section.py`. It fails when:

- the `## Security` section is missing or still a placeholder,
- a listed threat has no evidence line,
- the changed files touch a threat that is not listed.

Docs-only PRs and the automated eval-baseline PR are exempt. No label skips it.
CI proves the questions were answered, not that the answers are right. That is the reviewer's job.
