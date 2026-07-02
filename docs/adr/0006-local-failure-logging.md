# ADR 0006: Local Failure Logging

## Status

Accepted.

## Context

GitHub webhook deliveries are acknowledged before the background worker fetches
the PR, calls Ollama, and posts the review. That keeps webhook handling fast,
but it also means a local Ollama timeout, invalid model JSON response, or
GitHub API issue can happen after GitHub already received `202 Accepted`.

Stdout audit output is intentionally printed only after a successful review
post. It includes raw diffs for local verification, so it is not the right place
to rely on when diagnosing worker failures that never reach a posted review.

## Decision

Keep repo-local failure logs in `logs/pr-review-agent.log`, with `logs/`
ignored by git. The server configures standard-library rotating file logging at
startup and also writes logs to stderr.

Failure log entries are metadata-only. For LLM failures, the worker logs the
delivery id, repo, PR number, model, LLM chunk count, estimated prompt tokens,
warning count, and available diff hashes. It must not log raw PR diffs, LLM
prompts, raw model responses, or GitHub tokens.

## Consequences

Local operators can diagnose occasional Ollama and webhook worker failures
after a delivery has been accepted. The log path is predictable and lives with
the repo, which makes local development easier than searching shell history or
terminal scrollback.

These logs are not a durable queue, not a retry store, not shipped remotely,
and not a complete audit archive. They are a local troubleshooting aid only.

Rotating file logging bounds growth, but local logs can still reveal repository
names, PR numbers, commit hashes, model names, and failure timing. The ignored
`logs/` directory should be treated as local operational data.

## Known Shortcomings

The log is process-local. If the process cannot start, cannot create `logs/`,
or exits before handlers flush, failure details may be absent.

The log records hashes and metadata, not enough data to reconstruct a review
input or model response. Full successful-review audit output remains stdout-only
by design.
