# Design Notes

This directory records design decisions, rewrite rationale, and known
shortcomings for the spec-first pull request review agent.

These notes are not setup guides, production runbooks, or a second source of
runtime truth. `SPEC.md` remains the contract for the current target
architecture. The ADRs explain why that contract is narrow and what tradeoffs
come with it.

## Index

- [ADR 0001: Spec-First Rewrite](adr/0001-spec-first-rewrite.md)
- [ADR 0002: Webhook-Only Architecture](adr/0002-webhook-only-architecture.md)
- [ADR 0003: LLM Review And Provenance](adr/0003-llm-review-and-provenance.md)
- [ADR 0004: Local Qwen Model Choice](adr/0004-local-qwen-model-choice.md)
- [ADR 0005: Structured JSON And Thinking Mode](adr/0005-structured-json-and-thinking-mode.md)
- [ADR 0006: Local Failure Logging](adr/0006-local-failure-logging.md)

## Current Public Surfaces

The documented target surface is intentionally small:

- `POST /webhooks/github` for GitHub `ping` and `pull_request` deliveries.
- `GET /health` for local status.
- `GH_TOKEN` or `GITHUB_TOKEN` for GitHub REST API access.
- `WEBHOOK_SECRET` for signed webhook delivery.
- `GITHUB_WEBHOOK_ALLOWED_REPOS` for repository allowlisting.
- `OLLAMA_*` values for the local LLM backend.
- `REVIEW_MAX_INLINE_COMMENTS` and `--max-findings` for the maximum rendered
  findings cap. There is no separate `MAX_RENDERED_FINDINGS` environment
  variable in the current implementation.
- GitHub `COMMENT` review create/update, keyed by the hidden agent marker.
- Hidden structured metadata, visible review provenance, local stdout audit
  output, and repo-local metadata failure logs.
