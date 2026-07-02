# ADR 0005: Structured JSON And Thinking Mode

## Status

Accepted.

## Context

The webhook reviewer needs machine-readable model output. The Ollama request
therefore sets `format` to the review JSON schema, disables streaming, and then
parses the returned `message.content` with `json.loads()`.

The preferred local model is Qwen through Ollama, and the current runtime
configuration uses `OLLAMA_THINK_LEVEL=medium`. That setting does not mean
thinking is disabled. Ollama documents `think` as a boolean or thinking level
for thinking models, including `low`, `medium`, `high`, and `max`. Ollama also
documents chat message `thinking` as a separate field from `content`, and
documents JSON schema structured outputs through `format`:

https://github.com/ollama/ollama/blob/main/docs/api.md

Qwen's model documentation describes thinking and non-thinking modes. It says
Qwen3 thinking can emit `<think>...</think>` content followed by the final
response, while `enable_thinking=False` prevents think content:

https://huggingface.co/Qwen/Qwen3-8B/blob/main/README.md

That means the important operational question is not whether `medium` uses
thinking. It does. The question is whether the active Ollama/Qwen runtime keeps
thinking out of `message.content` when schema-constrained JSON is requested.

## Decision

Keep schema-constrained JSON as the model interface and keep
`OLLAMA_THINK_LEVEL=medium` as the accepted local default.

The app relies on Ollama's structured-output path to return parseable JSON in
`message.content`, while any thinking content remains outside that parsed JSON
content. The app should continue treating invalid JSON as an LLM failure rather
than trying to salvage a partial review.

This ADR documents the current decision only. It does not change runtime
defaults, `.env.example`, prompt wording, or response parsing.

## Consequences

The local model can use thinking while the application keeps a strict,
machine-readable review contract.

The design is runtime-sensitive. A model or serving stack that leaks Qwen
thinking text, `<think>` blocks, or explanatory prose into `message.content`
will break `json.loads()` and fail the webhook review job. That is preferable to
posting a malformed or partially parsed GitHub review.

If the project moves away from the current Ollama/Qwen path, the JSON plus
thinking interaction must be revalidated. Disabling thinking may be the safer
choice for runtimes that cannot separate reasoning from final content.

## Known Shortcomings

There is no repository benchmark proving that `medium` thinking improves review
quality over disabled thinking for this workflow.

The current configuration parser treats `OLLAMA_THINK_LEVEL` as a string. A
value such as `false` would be sent to Ollama as the string `"false"`, not as a
JSON boolean `false`.

The ADR relies on current Ollama and Qwen behavior. Model tags, runtime
templates, and structured-output support can change, so this decision may need
to be revisited if JSON parse failures appear.
