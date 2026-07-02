# ADR 0002: Webhook-Only Architecture

## Status

Accepted.

## Context

The target system is a GitHub pull request reviewer, not a general-purpose diff
review service. GitHub already supplies the event stream, PR metadata, changed
files, raw diff, commit SHA, sender, and review posting API needed by the
workflow.

Keeping generic review entrypoints would make the system broader than the
problem it is meant to solve. It would also split provenance and posting
semantics across paths that do not share the same source of truth.

## Decision

The target runtime entrypoint is `server.py`. It accepts GitHub webhook traffic
at `POST /webhooks/github`, exposes `GET /health`, validates delivery metadata,
checks `repository.full_name` against `GITHUB_WEBHOOK_ALLOWED_REPOS`, and queues
accepted PR work for one background worker.

PR data is loaded through the GitHub REST API using `GH_TOKEN` or
`GITHUB_TOKEN`. Review results are posted back through the GitHub REST API as a
`COMMENT` review. If the newest existing review body contains the hidden agent
marker, the agent updates that review body; otherwise it creates a new review on
the delivered head SHA.

The target architecture does not include `pr_review_server.py`, a generic
`/review` HTTP server, or generic CLI review modes. `Containerfile` reflects the
same target by copying `server.py`, `pr_review_agent.py`, `SPEC.md`, and related
assets, exposing port `8000`, and running `python3 server.py`.

## Consequences

The webhook boundary can enforce GitHub-specific requirements directly:
`application/json`, `WEBHOOK_SECRET` and `X-Hub-Signature-256` in signed mode,
recent delivery deduplication, supported pull request actions, draft PR policy,
and repository allowlisting.

The implementation has fewer public interfaces to support and fewer ambiguous
review paths. The design also keeps review posting close to the same metadata
that triggered the job, including delivery id, repo, pull number, action,
sender, and head SHA.

## Known Shortcomings

The system depends on GitHub webhook delivery and the GitHub REST API. It does
not create webhooks automatically, does not offer a web UI, and does not provide
a generic review API for arbitrary callers.

The worker is local and in-process. There is no durable queue, no multi-process
coordination, and no persistent delivery ledger beyond the recent in-memory
deduplication set.

Webhook requests can return `202 Accepted` before review work completes. Worker
failures are visible through logs and health stats, but the webhook response is
not an end-to-end review result.
