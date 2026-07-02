# ADR 0001: Spec-First Rewrite

## Status

Accepted.

## Context

The project began with exploratory pull request review paths that mixed sample
inputs, local checks, HTTP serving, and GitHub integration. That helped discover
the useful behavior, but it also left too many possible entrypoints and too much
ambiguity about what the system was meant to guarantee.

The rewrite uses `SPEC.md` as the source of truth. The intended development
process is:

1. Solve behavior incrementally against working inputs and outputs.
2. Derive `SPEC.md` from the behavior that proved useful.
3. Rebuild the implementation against the spec.
4. Remove exploratory cruft from the target architecture.

## Decision

The current architecture is specified first and implemented narrowly. `SPEC.md`
defines the runtime shape: a local GitHub webhook listener, GitHub REST API PR
loading and review posting, Ollama-backed review, visible provenance, hidden
metadata, and stdout audit output.

The implementation should be judged against that target rather than against
older experiments. Documentation in `docs/` records why the design exists and
where it is still weak; it should not grow into an operations manual.

## Consequences

The rewrite makes the supported behavior easier to verify because the public
surface is small: `POST /webhooks/github`, `GET /health`, GitHub token
configuration, webhook configuration, Ollama configuration, and GitHub
`COMMENT` review upsert.

The cost is that some useful exploratory affordances are no longer part of the
target architecture. A generic HTTP `/review` endpoint, generic CLI review
modes, and deterministic rules-based webhook reviews are intentionally outside
the spec-first target.

## Known Shortcomings

The repository can still contain historical references while the rewrite is in
progress, so `SPEC.md` must be preferred when older documents conflict.

The spec-first process is strong at narrowing behavior, but it can under-document
operator concerns. Configuration examples, deployment hardening, and incident
procedures belong elsewhere if they are needed.

The rewrite also leaves naming scars. The rendered finding cap is implemented as
`REVIEW_MAX_INLINE_COMMENTS` and `--max-findings`; there is no
`MAX_RENDERED_FINDINGS` setting even though that phrase better describes the
current behavior.
