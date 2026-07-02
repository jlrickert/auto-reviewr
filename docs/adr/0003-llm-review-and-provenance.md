# ADR 0003: LLM Review And Provenance

## Status

Accepted.

## Context

The webhook reviewer is meant to produce model-backed review comments while
showing enough evidence for a reader to understand what model path ran and what
diff material was reviewed. At the same time, GitHub comments should not publish
the raw PR diff inside the review body.

The codebase also had deterministic review logic during exploration. The
webhook target now treats that as outside the current review path.

## Decision

Webhook jobs call `review_pull_request()` with `ReviewOptions(use_llm=True,
use_rules=False, ollama_config=...)`. Ollama is the only LLM provider in the
current architecture. The configured `OLLAMA_*` values control the local model
endpoint, model name, timeout, keep-alive, prompt budget, files per call,
findings per call, think level, sampling, context size, concurrency, and retry
attempts.

The app, not the model, creates the GitHub review envelope. The review body
contains:

- The hidden agent marker.
- Hidden structured metadata.
- A visible `Review provenance` section.
- Rendered review Markdown capped by `REVIEW_MAX_INLINE_COMMENTS` or
  `--max-findings`.

The visible provenance includes model, provider, PR head SHA, files changed, LLM
chunks, estimated prompt tokens, and the LLM diff SHA-256. Hidden metadata adds
delivery id, repo, pull number, action, sender, raw PR diff SHA-256, and
per-chunk LLM diff SHA-256 values.

Raw diffs are excluded from GitHub comments. After a successful GitHub review
post, the server prints stdout audit output containing the raw PR diff, rendered
review Markdown, model/provider, LLM diff hash, raw PR diff hash, GitHub review
id, and GitHub review URL when available.

## Consequences

Readers of the GitHub review can see which model and diff hash produced the
comment without exposing the full diff in the comment body. Local operators can
still audit the exact raw diff and rendered review in stdout after posting
succeeds.

LLM failures are treated as job failures. If Ollama returns warnings or cannot
produce valid findings, the worker logs and counts the failure rather than
posting a partial GitHub review.

## Known Shortcomings

There is no cloud-model fallback. If Ollama is unavailable, misconfigured, too
slow, or unable to fit useful diff chunks into the prompt budget, the webhook
review fails.

The provenance proves hashes of the reviewed material, but it does not make the
model response reproducible. Model weights, runtime settings, and prompt
interpretation can still change behavior.

The stdout audit trail can contain sensitive raw diffs. That is intentional for
local verification, but it means logs need to be handled with the same care as
source code.

The webhook path does not run deterministic rules. Any remaining deterministic
logic is not part of current GitHub webhook review behavior.
