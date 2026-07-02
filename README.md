# PR Review Agent

Local GitHub webhook listener for pull request reviews. The supported runtime
entry point is:

```bash
python3 server.py --host 127.0.0.1 --port 8000
```

See [SPEC.md](SPEC.md) for the full behavior and configuration contract.

## Setup

Use Python 3 and configure the runtime environment from the example file:

```bash
cp .env.example .env
```

Set the GitHub token, webhook secret, allowed repository list, and Ollama values
required by your local setup. The detailed environment contract is maintained in
[SPEC.md](SPEC.md).

Minimum GitHub webhook values:

```env
GITHUB_TOKEN=github_pat_...
WEBHOOK_SECRET=<same-secret-configured-in-github>
GITHUB_WEBHOOK_ALLOWED_REPOS=owner/repo,another-owner/another-repo
```

`GITHUB_TOKEN` needs pull request read/write access for each allowed repository.
`GITHUB_WEBHOOK_ALLOWED_REPOS` is a comma-separated list of repository full
names in `owner/repo` format. `GH_TOKEN` is also accepted for GitHub API access.

## Run The Listener

Start the local webhook listener:

```bash
python3 server.py --host 127.0.0.1 --port 8000
```

Expose the local port with ngrok:

```bash
ngrok http 8000
```

Configure the GitHub repository webhook payload URL with the ngrok host and the
listener path:

```text
https://<ngrok-host>/webhooks/github
```

Use `application/json`, set the same secret configured in `.env`, and subscribe
the webhook to pull request events.

## Health Check

The listener exposes:

```text
GET /health
```

For a local check:

```bash
curl -fsS http://127.0.0.1:8000/health
```
