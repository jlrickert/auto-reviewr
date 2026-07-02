# PR Review Agent Architecture

## Purpose

This system runs a local GitHub webhook listener that reviews pull requests with
an Ollama-backed LLM and posts the rendered result back to GitHub as a PR review
comment. The intended local development loop is:

1. Configure `.env`.
2. Start `python3 server.py --host 127.0.0.1 --port 8000`.
3. Expose port `8000` with ngrok.
4. Configure a GitHub repository webhook to deliver pull request events to
   `https://<ngrok-host>/webhooks/github`.
5. Open or update a PR.
6. The server posts a visible GitHub review comment with LLM findings and review
   provenance.

The review comment intentionally includes model/provenance proof but does not
embed raw diffs. Raw diffs are kept in local stdout debug output after
successful posts. Worker failure metadata is kept in `logs/pr-review-agent.log`.

## Components

### GitHub Repository Webhook

GitHub sends `ping` and `pull_request` events to:

```text
POST /webhooks/github
```

The webhook must use `application/json`. In signed mode, the GitHub webhook
secret must match `WEBHOOK_SECRET`, and GitHub must send
`X-Hub-Signature-256`.

Supported pull request actions are:

- `opened`
- `reopened`
- `synchronize`
- `ready_for_review`

Other actions are accepted as ignored events and do not enqueue review work.

### ngrok Tunnel

ngrok provides a public HTTPS URL that forwards GitHub webhook traffic to the
local listener:

```bash
ngrok http 8000
```

GitHub must be configured with the forwarding URL plus `/webhooks/github`.
Requests to the ngrok root path are not valid webhook requests.

### Webhook Listener (`server.py`)

`server.py` owns the GitHub webhook boundary and background worker:

- Validates HTTP method, path, content type, body size, and signature.
- Deduplicates recent delivery ids.
- Checks `repository.full_name` against `GITHUB_WEBHOOK_ALLOWED_REPOS`.
- Skips draft PRs unless `REVIEW_DRAFT_PRS=true`.
- Enqueues accepted pull request work as `ReviewJob`.
- Runs one worker thread that fetches the PR, performs LLM review, and posts the
  GitHub review.
- Writes stderr logs and repo-local rotating metadata logs to
  `logs/pr-review-agent.log`.

The listener also exposes:

```text
GET /health
```

for a local health/status check.

### Review Engine (`pr_review_agent.py`)

`pr_review_agent.py` owns PR loading, diff parsing, LLM review, markdown
rendering, provenance rendering, and GitHub review upsert helpers.

In the webhook path, `server.py` calls `review_pull_request()` with:

```python
ReviewOptions(use_llm=True, use_rules=False, ollama_config=...)
```

That means webhook reviews are LLM-only. The deterministic rules still support
CLI and generic HTTP review flows, but they are not used for GitHub webhook
review comments.

### Ollama

Ollama is the model backend. The configured model receives chunked unified diff
content plus PR summary context and returns JSON findings.

Relevant environment values:

- `OLLAMA_BASE_URL`
- `OLLAMA_MODEL`
- `OLLAMA_REQUEST_TIMEOUT_SECONDS`
- `OLLAMA_KEEP_ALIVE`
- `OLLAMA_MAX_PROMPT_TOKENS`
- `OLLAMA_MAX_FILES_PER_CALL`
- `OLLAMA_MAX_FINDINGS_PER_CALL`
- `OLLAMA_THINK_LEVEL`
- `OLLAMA_TEMPERATURE`
- `OLLAMA_TOP_P`
- `OLLAMA_NUM_CTX`
- `OLLAMA_MAX_CONCURRENCY`
- `OLLAMA_RETRY_ATTEMPTS`

If the PR diff exceeds prompt limits, the review agent splits the diff by file
patch into ordered chunks.

### GitHub REST API

The server uses `GH_TOKEN` or `GITHUB_TOKEN` for GitHub REST API calls.

It calls GitHub to:

- Fetch PR metadata.
- Fetch paginated PR file patches.
- Fetch the raw PR diff.
- List existing PR reviews.
- Create a `COMMENT` review, or update the newest existing bot review marked by
  the agent.

The token needs pull request read/write access for the target repositories.

## Configuration

The normal local setup is:

```bash
cp .env.example .env
python3 server.py --host 127.0.0.1 --port 8000
ngrok http 8000
```

Minimum required values for signed webhook operation:

```env
GH_TOKEN=<github-token-with-pr-read-write>
WEBHOOK_SECRET=<same-secret-configured-in-github>
GITHUB_WEBHOOK_ALLOWED_REPOS=owner/repo
OLLAMA_BASE_URL=http://host-or-ip:11434
OLLAMA_MODEL=<model-name>
```

`GITHUB_WEBHOOK_ALLOWED_REPOS` is comma-separated. If it is unset, the listener
defaults to the built-in repo value in `server.py`.

For local unsigned testing only:

```bash
python3 server.py --host 127.0.0.1 --port 8000 --allow-unsigned
```

## Data Flow

```text
Developer opens PR
        |
        v
GitHub pull_request event
        |
        v
ngrok HTTPS forwarding URL
        |
        v
server.py POST /webhooks/github
        |
        | validate signature, repo allowlist, action, draft state
        v
ReviewJob queue
        |
        v
worker: load_github_pr_from_api()
        |
        | PR metadata
        | paginated file patches
        | raw unified diff
        v
review_pull_request(use_llm=True, use_rules=False)
        |
        v
build_llm_chunks()
        |
        | ordered diff chunks
        v
Ollama /api/chat
        |
        v
normalize LLM JSON findings
        |
        v
render_markdown()
        |
        v
build_github_pr_review_body()
        |
        | visible Review provenance
        | hidden metadata comment
        | rendered LLM review
        v
upsert_github_pr_review_from_api()
        |
        v
GitHub PR review comment
```

## Review Body Contract

GitHub receives a single review body with:

1. Agent marker comment.
2. Hidden structured metadata comment.
3. Visible `Review provenance` Markdown section.
4. Rendered code review Markdown.

The visible provenance section includes:

- Model
- Provider
- PR head SHA
- Files changed
- LLM chunks
- Estimated prompt tokens
- LLM diff SHA-256

The hidden metadata includes the visible fields plus delivery and webhook
context:

- Delivery id
- Repo
- Pull number
- Action
- Sender
- Raw PR diff SHA-256
- Per-chunk LLM diff SHA-256 values

Raw diffs must not be included in the GitHub review body.

## Diff Proof Model

The proof model is hash-based:

- `rawPrDiffSha256` hashes the raw PR diff fetched from GitHub.
- `llmDiffSha256` hashes the concatenated `DiffChunk.raw_diff` strings sent to
  Ollama.
- `llmChunkSha256` stores an ordered list of hashes, one per prompt diff chunk.
- `headSha` ties the review to the PR head commit delivered by GitHub.

This proves the exact LLM input material without publishing the raw diff inside
the GitHub comment.

## Stdout Audit Output

After a successful GitHub review post, the server prints an audit block to
stdout:

- Raw PR diff.
- Rendered review markdown.
- Model/provider and LLM diff hashes.
- Raw PR diff hash.
- GitHub review id.
- GitHub review URL when GitHub returns one.

The job is marked completed only after the GitHub review post succeeds.

## Local Failure Logs

At startup, the server creates `logs/` when needed and writes rotating local
logs to:

```text
logs/pr-review-agent.log
```

Worker failure logs are metadata-only. LLM failure entries include delivery,
repo, PR number, model, chunk count, estimated prompt tokens, warning count, and
available diff hashes. They must not include raw PR diffs, prompts, raw LLM
responses, or GitHub tokens.

The log is a local troubleshooting aid, not a durable queue, remote log sink, or
complete audit archive.

## Posting And Rerun Behavior

GitHub receives `COMMENT` reviews only.

Before creating a new review, the agent lists existing PR reviews and looks for
the newest body containing the agent marker:

```text
<!-- pr-review-agent:webhook-llm-review -->
```

If a marked review exists, the agent updates that review body. Otherwise, it
creates a new PR review on the delivered head SHA.

GitHub review post failures are retried three times with a three-minute delay
between attempts. If all attempts fail, the job is marked failed and no
completed stdout block is printed.

## Failure Handling

The webhook request can still return `202 Accepted` while later worker
processing fails. Worker failures are logged to repo-local metadata logs and
counted in health stats.

Common failure classes:

- Invalid path or method: immediate HTTP error.
- Invalid content type or oversized body: immediate HTTP error.
- Missing or invalid signature: immediate HTTP error unless unsigned mode is
  enabled.
- Repository not allowlisted: accepted but ignored.
- Unsupported pull request action: accepted but ignored.
- Draft PR with `REVIEW_DRAFT_PRS=false`: accepted but ignored.
- GitHub API failure while loading PR data: worker failure.
- Ollama warning/failure: worker failure; no GitHub review is posted.
- GitHub review post failure after retries: worker failure.

## Test PR Scripts

There are three PR helper scripts:

- `create_pr_dummy.sh`: creates a random smoke PR for webhook testing.
- `apply_pr_dummy_fixtures.sh`: creates a fixture PR in `jlrickert/pr-dummy`
  with files that match the sample diff preimages.
- `apply_pr_dummy_example_patches.sh`: applies one or more `examples/*.diff`
  patches to those fixtures and opens a PR.

The default example-patch script applies `examples/04-readme.diff`. Against the
fixtures, that diff is expected to produce exactly one deterministic rules-based
finding in local review checks.

## Boundaries

In scope:

- Pull request summary reviews.
- GitHub `COMMENT` review creation/update.
- Visible model/provenance metadata.
- Local stdout audit trail and repo-local metadata failure log.
- Ollama-backed LLM review for webhook jobs.

Out of scope for the current architecture:

- Inline GitHub review comments.
- Multiple concurrent worker processes.
- Durable job storage.
- Web UI.
- Automatic GitHub webhook creation.
- Publishing raw diffs in GitHub comments.
