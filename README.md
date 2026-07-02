# PR Review Agent

This repository contains a dependency-free Python pull-request review agent,
sample PR diffs, a generic HTTP wrapper, and a GitHub webhook listener.

The agent reviews PR-shaped inputs, not isolated lines of text:

- `--diff` treats each unified diff file as one sample PR.
- `--git-range` reviews a local `git diff BASE...HEAD`.
- `--github-pr` reads PR metadata and all PR file patches through the GitHub CLI.
- `pr_review_server.py` exposes the reviewer over `POST /review` and loads
  GitHub PRs through the GitHub REST API.
- `server.py` accepts GitHub webhook deliveries at `POST /webhooks/github` and
  loads PR details through the GitHub REST API.

## Configure

Local diff and git-range review only require Python 3. There are no Python
packages to install.

Install and authenticate the GitHub CLI when reviewing live GitHub pull
requests from the CLI with `--github-pr`:

```bash
gh auth login -h github.com
```

For `pr_review_server.py` and `server.py`, set `GH_TOKEN` or `GITHUB_TOKEN`.
Those server paths call the GitHub REST API directly and do not require the
GitHub CLI.

For the GitHub webhook listener, copy the example environment file and set the
webhook values:

```bash
cp .env.example .env
```

Required for signed GitHub webhook delivery:

- `WEBHOOK_SECRET`: shared secret configured on the GitHub webhook.
- `GITHUB_WEBHOOK_ALLOWED_REPOS`: comma-separated `owner/repo` allowlist. If
  unset, the listener defaults to `jlrickert/auto-reviewr`.

Optional webhook review settings:

- `REVIEW_DRAFT_PRS=true` reviews draft pull requests.
- `REVIEW_MAX_INLINE_COMMENTS=10` controls the maximum findings rendered in
  GitHub webhook reviews and logged debug output.

Webhook reviews always use Ollama LLM output.

For local unsigned smoke testing only, pass `--allow-unsigned` instead of
setting `WEBHOOK_SECRET`.

## Set Up A Repository

Each repository that should trigger reviews needs both local runtime
configuration and a GitHub repository webhook.

### 1. Create A Token For PR Access

The Python servers use the GitHub REST API to fetch PR metadata, fetch file
patches, and submit webhook review summaries. For private repositories, or for
reliable access from a container, create a fine-grained personal access token
scoped to the repositories you want reviewed.

Minimum permissions for this version:

- Repository access: select only the repos you want this agent to review.
- Repository permissions:
  - `Pull requests: Read and write`
  - `Metadata: Read-only`, which GitHub includes automatically.

Use the token as `GH_TOKEN` when running the server:

```bash
export GH_TOKEN=github_pat_...
```

`GITHUB_TOKEN` is also accepted. If both are set, `GH_TOKEN` is used.
Set `GITHUB_API_BASE_URL` only when targeting a GitHub Enterprise API; it
defaults to `https://api.github.com`.

### 2. Configure Local Environment

Copy the example environment file:

```bash
cp .env.example .env
```

Set a high-entropy webhook secret and allow only the repositories this server
should review:

```env
WEBHOOK_SECRET=<random-secret-used-in-github-webhook>
GITHUB_WEBHOOK_ALLOWED_REPOS=jlrickert/pr-dummy,jlrickert/auto-reviewr
```

The allowlist is checked against the incoming webhook payload's
`repository.full_name`. A webhook from any other repository is accepted as an
ignored event and no review job is queued.

### 3. Start The Listener And Tunnel

Run the webhook listener on the local machine:

```bash
python3 server.py --host 127.0.0.1 --port 8000
```

Or run it with Podman:

```bash
export GH_TOKEN=github_pat_...
podman run --rm --name pr-review-agent \
  --env-file .env \
  -e GH_TOKEN \
  -p 8000:8000 \
  pr-review-agent:local
```

In another shell, expose the local port:

```bash
ngrok http 8000
```

Keep both the listener and ngrok running. The public webhook endpoint will be:

```text
https://<ngrok-host>/webhooks/github
```

The `/webhooks/github` path is required. Requests to the ngrok root path will
reach the server but return `404`.

### 4. Add The GitHub Repository Webhook

In the target GitHub repository:

1. Open **Settings**.
2. Open **Webhooks**.
3. Click **Add webhook**.
4. Set **Payload URL** to `https://<ngrok-host>/webhooks/github`.
5. Set **Content type** to `application/json`.
6. Set **Secret** to the same value as `WEBHOOK_SECRET`.
7. Choose **Let me select individual events**.
8. Select **Pull requests**.
9. Keep **Active** checked.
10. Click **Add webhook**.

GitHub sends a `ping` delivery after creating the webhook. Confirm the Recent
Deliveries panel shows a `2xx` response.

### 5. Verify A PR Review Trigger

Create a random smoke-test PR in `jlrickert/pr-dummy`:

```bash
./create_pr_dummy.sh
```

Install the root-level fixtures used by the sample diffs:

```bash
./apply_pr_dummy_fixtures.sh
```

After that fixture PR is merged, create a deterministic example-patch PR:

```bash
./apply_pr_dummy_example_patches.sh
```

The example-patch script defaults to `examples/04-readme.diff`, which applies
cleanly to the fixtures and produces one deterministic review finding.

Expected server log patterns:

```text
POST /webhooks/github HTTP/1.1" 202
review job started delivery=... repo=jlrickert/pr-dummy pr=...
```

If GitHub can reach the server but the URL path is wrong, the log shows:

```text
POST / HTTP/1.1" 404
```

If the webhook secret does not match, the log shows:

```text
POST /webhooks/github HTTP/1.1" 403
```

If the webhook is accepted but PR loading fails, verify the same runtime can
read the PR:

```bash
curl -fsS \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/repos/jlrickert/pr-dummy/pulls/<PR_NUMBER> >/dev/null
```

## Run The CLI

Review all sample diffs:

```bash
python3 pr_review_agent.py --diff examples/*.diff
```

Write one Markdown review per sample:

```bash
python3 pr_review_agent.py --diff examples/*.diff --output-dir reviews
```

Emit JSON instead of Markdown:

```bash
python3 pr_review_agent.py --diff examples/01-user-search.diff --format json
```

Review a real GitHub PR:

```bash
python3 pr_review_agent.py --github-pr 123 --repo owner/repo
```

Review a real GitHub PR with the Ollama reviewer enabled:

```bash
python3 pr_review_agent.py --github-pr 123 --repo owner/repo --llm
```

Review a local branch range:

```bash
python3 pr_review_agent.py --git-range main HEAD
```

Limit printed Markdown findings:

```bash
python3 pr_review_agent.py --diff examples/*.diff --max-findings 5
```

## Run The HTTP Review Server

Start the generic JSON API wrapper:

```bash
python3 pr_review_server.py --host 127.0.0.1 --port 8000
```

Health check:

```bash
curl -sS http://127.0.0.1:8000/health
```

Review a unified diff and return structured JSON:

```bash
python3 -c 'import json, pathlib; print(json.dumps({"source": "diff", "title": "01-user-search.diff", "diff": pathlib.Path("examples/01-user-search.diff").read_text(), "format": "json", "maxFindings": 10}))' \
  | curl -sS http://127.0.0.1:8000/review \
      -H 'Content-Type: application/json' \
      --data-binary @-
```

Review a GitHub PR and return rendered Markdown:

```bash
curl -sS http://127.0.0.1:8000/review \
  -H 'Content-Type: application/json' \
  --data-binary '{"source":"github","repo":"owner/repo","pr":"123","format":"markdown"}'
```

Add `"useLlm": true` to a `/review` payload to include Ollama findings for
that request. Start `pr_review_server.py` with `--llm` to make Ollama review the
default for every request.

Responses are JSON envelopes. JSON reviews return
`{"ok": true, "review": {...}}`, Markdown reviews return
`{"ok": true, "markdown": "..."}`, and errors return
`{"ok": false, "error": {"code": "...", "message": "..."}}`.

## Run The GitHub Webhook Listener

Start the signed webhook listener:

```bash
python3 server.py --host 127.0.0.1 --port 8000 --repo owner/repo
```

Or start it for local unsigned smoke testing:

```bash
python3 server.py --host 127.0.0.1 --port 8000 --repo owner/repo --allow-unsigned
```

The listener accepts:

```text
POST /webhooks/github
```

It validates `X-Hub-Signature-256` with `WEBHOOK_SECRET`, accepts `ping` and
`pull_request` events, queues supported pull request actions, and submits the
rendered Markdown as a GitHub `COMMENT` review. On reruns, it updates the
newest previous bot review with the hidden agent marker when GitHub allows it.
The raw diff is only printed in local server debug output.

Supported pull request actions are `opened`, `reopened`, `synchronize`, and
`ready_for_review`.

Create a random smoke-test PR in `jlrickert/pr-dummy` to trigger a real GitHub webhook:

```bash
./create_pr_dummy.sh
```

The helper uses local `gh` authentication and will prompt you to run
`gh auth login -h github.com` if the GitHub CLI is not signed in.

For deterministic review data, first install fixtures with
`./apply_pr_dummy_fixtures.sh`, merge that PR, then run
`./apply_pr_dummy_example_patches.sh`. The default example patch is expected to
produce exactly one rules-based finding.

## Run With Podman

Build the local container image:

```bash
podman build -t pr-review-agent:local .
```

The container fetches PR metadata and file patches through the GitHub REST API.
Pass a GitHub token at runtime through `GH_TOKEN` or `GITHUB_TOKEN`; the token
must have access to the allowed repositories.

```bash
export GH_TOKEN="$(gh auth token)"
podman run --rm --name pr-review-agent \
  --env-file .env \
  -e GH_TOKEN \
  -p 8000:8000 \
  pr-review-agent:local
```

The default container command starts the GitHub webhook listener on
`0.0.0.0:8000` inside the container. Podman's `-p 8000:8000` publishes that
listener on the host at `http://127.0.0.1:8000`.

Health check:

```bash
curl -sS http://127.0.0.1:8000/health
```

For local unsigned smoke testing, override the command:

```bash
podman run --rm --name pr-review-agent \
  --env-file .env \
  -e GH_TOKEN \
  -p 8000:8000 \
  pr-review-agent:local \
  python3 server.py --host 0.0.0.0 --port 8000 --allow-unsigned
```

## Manually Run ngrok

Use ngrok when GitHub or another external service needs to reach a server
running on your machine. The full repository webhook setup is covered in
[Set Up A Repository](#set-up-a-repository).

For the webhook listener, start either the local Python process:

```bash
python3 server.py --host 127.0.0.1 --port 8000 --repo owner/repo
```

Or the Podman container with `-p 8000:8000` as shown above.

In a second shell, expose the same port:

```bash
ngrok http 8000
```

Configure GitHub with the ngrok HTTPS URL plus `/webhooks/github`. Leave both
the listener and ngrok running while testing.

For the generic HTTP review server, start `pr_review_server.py` instead and use
the ngrok forwarding URL with `/review`.

## Architecture

The agent has three layers:

1. PR source loading: GitHub REST API in the Python servers, GitHub CLI for
   `--github-pr`, local git diff, or local `.diff` files.
2. Unified diff parsing: converts each PR into changed files and line-aware
   added/removed/context lines.
3. Review rules plus optional Ollama review: deterministic rules and model
   findings emit the same severity, location, explanation, recommendation, and
   confidence shape.

For server-side GitHub PR loading, the agent reads metadata from
`GET /repos/{owner}/{repo}/pulls/{number}`, then reads all PR files from the
paginated `GET /repos/{owner}/{repo}/pulls/{number}/files?per_page=100`
endpoint. Those file patches are merged into one PR-shaped unified diff before
parsing. The CLI `--github-pr` path may still use `gh`.

The current rules cover common review risks in the sample PRs:

- SQL injection from string-built queries.
- Express route-order shadowing.
- Hardcoded credentials.
- External HTTP calls without success checks, timeouts, or bounded fan-out.
- Required schema fields without migration/backfill or missing write paths.
- Exported API contract changes.
- README links that are not present in the review context.
- Missing tests for executable-code changes.

## Ollama Review

LLM review is required for GitHub webhook reviews. For CLI sample runs and
generic `/review` requests, it remains opt-in so tests and local samples stay
deterministic. Copy `.env.example` to `.env`, adjust the `OLLAMA_*` values, then
pass `--llm` or pass `"useLlm": true` to `/review`.

The reviewer calls Ollama's `POST /api/chat` endpoint with `stream: false` and
asks for JSON findings. If a merged PR diff exceeds `OLLAMA_MAX_PROMPT_TOKENS`
or `OLLAMA_MAX_FILES_PER_CALL`, the agent splits the diff by file patch and
reviews each chunk independently. The generic CLI and `/review` paths return
Ollama failures as warnings while rules-based findings are still rendered; the
GitHub webhook worker treats Ollama failures as failed jobs.

## Verification

```bash
python3 pr_review_agent.py --help
python3 pr_review_server.py --help
python3 server.py --help
python3 -m unittest discover -s tests
python3 pr_review_agent.py --diff examples/*.diff --output-dir reviews
podman build -t pr-review-agent:local .
podman run --rm pr-review-agent:local python3 server.py --help
```
