# ADR 0004: Local Qwen Model Choice

## Status

Accepted.

## Context

The webhook reviewer already uses Ollama as its only model provider. The
remaining model choice should reinforce the local-first design instead of
turning the review path into a cloud dependency.

The preferred model is an Ollama-served Qwen 3.6 35B MLX build. In these notes,
the intended model tag is written as `qwen3.6:35b-mlx`; the exact runnable tag
still comes from the local `OLLAMA_MODEL` configuration.

The rationale is deliberately simple: it is local, and it is cool. "Local"
matters because PR diff review should be able to run without sending source
material to a hosted model provider. "Cool" matters because this project is
also a practical exploration of what a strong local model can do in a tight
developer workflow.

## Decision

Use an Ollama-hosted Qwen 3.6 35B MLX model as the preferred review model for
the spec-first webhook reviewer.

The application remains model-configurable through `OLLAMA_MODEL`; this ADR
documents the preferred choice rather than hard-coding a model into the runtime.

## Consequences

The review path stays local-first. PR diffs are sent to the local Ollama server,
and GitHub comments receive only the rendered review, visible provenance, and
hidden metadata described in `SPEC.md`.

The MLX build is a good fit for a local Apple Silicon-oriented development loop
when the host has enough memory and performance headroom. It also keeps the
system enjoyable to work on, which is a valid factor for a personal tool.

## Known Shortcomings

This choice is not backed by a formal benchmark in the repository. Review
quality still needs to be judged through real PRs, examples, and regression
tests around the application behavior.

The model can be expensive for local hardware. Hosts without enough memory,
without a suitable MLX path, or without the matching Ollama tag may need a
smaller local model while keeping the same Ollama interface.

There is still no cloud fallback. If the local model is missing, slow, or
unavailable, webhook review fails rather than silently switching providers.
