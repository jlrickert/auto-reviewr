#!/usr/bin/env python3
"""GitHub webhook listener for the PR review agent.

This server is the GitHub-specific entrypoint. It validates webhook deliveries,
accepts relevant pull request events for this repository, and reviews the PR in
a background worker using the existing review engine.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import queue
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from pr_review_agent import (
    build_github_pr_review_body,
    GitHubAPIError,
    OllamaConfig,
    PullRequest,
    Review,
    ReviewOptions,
    load_github_pr_from_api,
    render_markdown,
    review_pull_request,
    sha256_text,
    upsert_github_pr_review_from_api,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_REPO = "jlrickert/auto-reviewr"
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_GITHUB_TIMEOUT = 30.0
DEFAULT_MAX_FINDINGS = 10
DEFAULT_LOG_PATH = Path(__file__).resolve().parent / "logs" / "pr-review-agent.log"
DEFAULT_LOG_MAX_BYTES = 1_048_576
DEFAULT_LOG_BACKUP_COUNT = 5
GITHUB_REVIEW_POST_ATTEMPTS = 3
GITHUB_REVIEW_POST_RETRY_SECONDS = 180
MAX_DELIVERY_IDS = 1000
PULL_REQUEST_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
PR_REVIEW_AGENT_LOG_HANDLER = "_pr_review_agent_log_handler"


class RequestError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ReviewJob:
    delivery_id: str
    repo: str
    pull_number: str
    action: str
    head_sha: str
    sender_login: str


@dataclass(frozen=True)
class WebhookConfig:
    host: str
    port: int
    allowed_repos: frozenset[str]
    webhook_secret: str
    allow_unsigned: bool
    review_draft_prs: bool
    max_body_bytes: int
    github_timeout: float
    max_findings: int
    ollama_config: OllamaConfig
    github_env: dict[str, str]


class GitHubWebhookServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        config: WebhookConfig,
    ) -> None:
        super().__init__(server_address, request_handler_class)
        self.config = config
        self.jobs: queue.Queue[Optional[ReviewJob]] = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self.run_worker, name="github-webhook-review-worker", daemon=True)
        self.delivery_lock = threading.Lock()
        self.delivery_order: deque[str] = deque()
        self.delivery_ids: set[str] = set()
        self.stats_lock = threading.Lock()
        self.stats: dict[str, int] = {
            "accepted": 0,
            "ignored": 0,
            "failed": 0,
            "completed": 0,
        }
        self.started_at = time.time()
        self.worker.start()

    def mark_delivery_seen(self, delivery_id: str) -> bool:
        with self.delivery_lock:
            if delivery_id in self.delivery_ids:
                return False
            self.delivery_ids.add(delivery_id)
            self.delivery_order.append(delivery_id)
            while len(self.delivery_order) > MAX_DELIVERY_IDS:
                expired = self.delivery_order.popleft()
                self.delivery_ids.discard(expired)
            return True

    def increment(self, key: str) -> None:
        with self.stats_lock:
            self.stats[key] = self.stats.get(key, 0) + 1

    def health_payload(self) -> dict[str, object]:
        with self.stats_lock:
            stats = dict(self.stats)
        with self.delivery_lock:
            recent_delivery_count = len(self.delivery_ids)
        return {
            "ok": True,
            "service": "pr-review-agent-webhook",
            "repoAllowlist": sorted(self.config.allowed_repos),
            "queueSize": self.jobs.qsize(),
            "recentDeliveryCount": recent_delivery_count,
            "reviewDraftPrs": self.config.review_draft_prs,
            "allowUnsigned": self.config.allow_unsigned,
            "useLlm": True,
            "llmRequired": True,
            "reviewMode": "llm_only",
            "uptimeSeconds": int(time.time() - self.started_at),
            "stats": stats,
        }

    def run_worker(self) -> None:
        while not self.stop_event.is_set():
            job = self.jobs.get()
            try:
                if job is None:
                    return
                self.review_job(job)
            finally:
                self.jobs.task_done()

    def review_job(self, job: ReviewJob) -> None:
        logging.info(
            "review job started delivery=%s repo=%s pr=%s action=%s head=%s sender=%s",
            job.delivery_id,
            job.repo,
            job.pull_number,
            job.action,
            short_sha(job.head_sha),
            job.sender_login,
        )
        try:
            pr = load_github_pr_from_api(
                job.pull_number,
                job.repo,
                timeout=self.config.github_timeout,
                env=self.config.github_env,
            )
            review = review_pull_request(
                pr,
                options=ReviewOptions(
                    use_llm=True,
                    use_rules=False,
                    ollama_config=self.config.ollama_config,
                ),
            )
            llm_failure = llm_review_failure_reason(review)
            if llm_failure:
                self.increment("failed")
                failure_metadata = build_llm_failure_log_metadata(job, pr, review, self.config.ollama_config)
                logging.error(
                    (
                        "review job failed delivery=%s repo=%s pr=%s llm_error=%s "
                        "model=%s llm_chunks=%s estimated_prompt_tokens=%s warning_count=%s "
                        "llm_diff_sha256=%s llm_chunk_sha256=%s raw_pr_diff_sha256=%s"
                    ),
                    job.delivery_id,
                    job.repo,
                    job.pull_number,
                    llm_failure,
                    failure_metadata["model"],
                    failure_metadata["llm_chunks"],
                    failure_metadata["estimated_prompt_tokens"],
                    failure_metadata["warning_count"],
                    failure_metadata["llm_diff_sha256"],
                    failure_metadata["llm_chunk_sha256"],
                    failure_metadata["raw_pr_diff_sha256"],
                )
                return
            markdown = render_markdown(review, max_findings=self.config.max_findings)
            provenance = build_review_provenance(job, pr, review)
        except GitHubAPIError as exc:
            self.increment("failed")
            logging.error(
                "review job failed delivery=%s repo=%s pr=%s github_api_error=%s",
                job.delivery_id,
                job.repo,
                job.pull_number,
                exc,
            )
            return
        except Exception:
            self.increment("failed")
            logging.exception("review job failed delivery=%s repo=%s pr=%s", job.delivery_id, job.repo, job.pull_number)
            return

        review_body = build_github_pr_review_body(
            markdown,
            metadata=provenance,
            provenance=provenance,
        )
        try:
            posted_review = post_github_review_with_retries(self, job, review_body)
        except GitHubAPIError as exc:
            self.increment("failed")
            logging.error(
                "review job failed delivery=%s repo=%s pr=%s review_post_error=%s",
                job.delivery_id,
                job.repo,
                job.pull_number,
                exc,
            )
            return
        except Exception:
            self.increment("failed")
            logging.exception(
                "review job failed delivery=%s repo=%s pr=%s during review post",
                job.delivery_id,
                job.repo,
                job.pull_number,
            )
            return

        self.increment("completed")
        logging.info(
            "review job completed delivery=%s repo=%s pr=%s review_id=%s findings=%s",
            job.delivery_id,
            job.repo,
            job.pull_number,
            posted_review.get("id") if isinstance(posted_review, dict) else None,
            review.counts_by_severity,
        )
        print(
            format_webhook_review_output(job, pr, markdown, provenance=provenance, posted_review=posted_review),
            flush=True,
        )

    def stop_worker(self) -> None:
        self.stop_event.set()
        self.jobs.put(None)
        self.worker.join(timeout=5)


class GitHubWebhookHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: GitHubWebhookServer

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json(HTTPStatus.OK, self.server.health_payload())
            return
        self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"No route for GET {path}.")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path != "/webhooks/github":
            self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"No route for POST {path}.")
            return

        try:
            raw_body = self.read_raw_body()
            self.verify_signature(raw_body)
            event = require_header(self.headers.get("X-GitHub-Event"), "X-GitHub-Event")
            delivery_id = require_header(self.headers.get("X-GitHub-Delivery"), "X-GitHub-Delivery")
            payload = parse_json_object(raw_body)
            response = self.handle_github_event(event, delivery_id, payload)
            self.send_json(HTTPStatus.ACCEPTED, response)
        except RequestError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except Exception as exc:  # pragma: no cover - keeps the HTTP boundary predictable.
            self.log_error("Unhandled webhook server error: %s", exc)
            self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "server_error", "Unexpected server error.")

    def read_raw_body(self) -> bytes:
        content_type = self.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise RequestError(HTTPStatus.BAD_REQUEST, "invalid_content_type", "Content-Type must be application/json.")

        content_length = self.headers.get("Content-Length")
        if content_length is None:
            raise RequestError(HTTPStatus.BAD_REQUEST, "missing_content_length", "Content-Length is required.")

        try:
            body_size = int(content_length)
        except ValueError as exc:
            raise RequestError(HTTPStatus.BAD_REQUEST, "invalid_content_length", "Content-Length must be an integer.") from exc

        if body_size < 0:
            raise RequestError(HTTPStatus.BAD_REQUEST, "invalid_content_length", "Content-Length must be non-negative.")
        if body_size > self.server.config.max_body_bytes:
            self.close_connection = True
            raise RequestError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                f"Request body must be {self.server.config.max_body_bytes} bytes or smaller.",
            )

        return self.rfile.read(body_size)

    def verify_signature(self, raw_body: bytes) -> None:
        if self.server.config.allow_unsigned:
            return

        signature = self.headers.get("X-Hub-Signature-256")
        if not signature:
            raise RequestError(HTTPStatus.FORBIDDEN, "missing_signature", "X-Hub-Signature-256 is required.")
        if not signature.startswith("sha256="):
            raise RequestError(HTTPStatus.FORBIDDEN, "invalid_signature", "X-Hub-Signature-256 must use sha256.")

        expected = "sha256=" + hmac.new(
            self.server.config.webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise RequestError(HTTPStatus.FORBIDDEN, "invalid_signature", "Webhook signature did not match.")

    def handle_github_event(self, event: str, delivery_id: str, payload: dict[str, Any]) -> dict[str, object]:
        if not self.server.mark_delivery_seen(delivery_id):
            self.server.increment("ignored")
            return {"ok": True, "accepted": False, "reason": "duplicate_delivery", "deliveryId": delivery_id}

        if event == "ping":
            self.server.increment("accepted")
            repository = payload.get("repository")
            return {
                "ok": True,
                "accepted": True,
                "event": event,
                "deliveryId": delivery_id,
                "repository": repository.get("full_name") if isinstance(repository, dict) else None,
            }

        if event != "pull_request":
            self.server.increment("ignored")
            return {"ok": True, "accepted": False, "reason": "unsupported_event", "event": event, "deliveryId": delivery_id}

        action = text_value(payload.get("action"))
        if action not in PULL_REQUEST_ACTIONS:
            self.server.increment("ignored")
            return {
                "ok": True,
                "accepted": False,
                "reason": "unsupported_action",
                "event": event,
                "action": action,
                "deliveryId": delivery_id,
            }

        try:
            job = build_review_job(delivery_id, action, payload, self.server.config)
        except IgnoredEvent as exc:
            self.server.increment("ignored")
            response = {"ok": True, "accepted": False, "reason": exc.reason}
            response.update(exc.payload)
            return response

        self.server.jobs.put(job)
        self.server.increment("accepted")
        return {
            "ok": True,
            "accepted": True,
            "event": event,
            "action": action,
            "deliveryId": delivery_id,
            "repo": job.repo,
            "pullNumber": job.pull_number,
            "headSha": job.head_sha,
        }

    def send_json(self, status: HTTPStatus, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: HTTPStatus, code: str, message: str) -> None:
        self.send_json(status, {"ok": False, "error": {"code": code, "message": message}})


def build_review_job(delivery_id: str, action: str, payload: dict[str, Any], config: WebhookConfig) -> ReviewJob:
    repo = payload.get("repository")
    pull_request = payload.get("pull_request")
    sender = payload.get("sender")

    if not isinstance(repo, dict):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "repository must be an object.")
    if not isinstance(pull_request, dict):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "pull_request must be an object.")

    repo_name = text_value(repo.get("full_name"))
    if not repo_name:
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "repository.full_name is required.")
    if repo_name not in config.allowed_repos:
        config_summary = ", ".join(sorted(config.allowed_repos))
        logging.info("ignored repo=%s delivery=%s allowed=%s", repo_name, delivery_id, config_summary)
        raise IgnoredEvent("repo_not_allowed", {"repo": repo_name, "deliveryId": delivery_id})

    if bool(pull_request.get("draft")) and not config.review_draft_prs:
        raise IgnoredEvent("draft_pull_request", {"repo": repo_name, "deliveryId": delivery_id})

    number = payload.get("number", pull_request.get("number"))
    pull_number = pr_number_text(number)

    head = pull_request.get("head")
    head_sha = ""
    if isinstance(head, dict):
        head_sha = text_value(head.get("sha"))

    sender_login = ""
    if isinstance(sender, dict):
        sender_login = text_value(sender.get("login"))

    return ReviewJob(
        delivery_id=delivery_id,
        repo=repo_name,
        pull_number=pull_number,
        action=action,
        head_sha=head_sha,
        sender_login=sender_login,
    )


class IgnoredEvent(RequestError):
    def __init__(self, reason: str, payload: dict[str, object]) -> None:
        super().__init__(HTTPStatus.ACCEPTED, reason, reason)
        self.reason = reason
        self.payload = payload


def require_header(value: Optional[str], name: str) -> str:
    if value is None or not value.strip():
        raise RequestError(HTTPStatus.BAD_REQUEST, "missing_header", f"{name} is required.")
    return value.strip()


def parse_json_object(raw_body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RequestError(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body must be valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "Request body must be a JSON object.")
    return payload


def text_value(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def pr_number_text(value: object) -> str:
    if isinstance(value, bool):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "pull request number is invalid.")
    if isinstance(value, int) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "pull request number is required.")


def bool_from_string(value: Optional[str], *, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {value!r}")


def int_from_string(value: Optional[str], *, default: int, minimum: int, maximum: Optional[int] = None) -> int:
    if value is None or value == "":
        return default
    parsed = int(value)
    if parsed < minimum:
        raise ValueError(f"value must be >= {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"value must be <= {maximum}")
    return parsed


def float_from_string(value: Optional[str], *, default: float, minimum: float) -> float:
    if value is None or value == "":
        return default
    parsed = float(value)
    if parsed < minimum:
        raise ValueError(f"value must be >= {minimum}")
    return parsed


def split_repos(value: Optional[str]) -> list[str]:
    if value is None or not value.strip():
        return []
    return [repo.strip() for repo in value.split(",") if repo.strip()]


def load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        values[key] = value
    return values


def merged_env(env_file: Path = Path(".env")) -> dict[str, str]:
    values = load_env_file(env_file)
    values.update(os.environ)
    return values


def build_config(args: argparse.Namespace) -> WebhookConfig:
    env = merged_env(Path(args.env_file))
    repos = split_repos(env.get("GITHUB_WEBHOOK_ALLOWED_REPOS"))
    repos.extend(args.repo or [])
    if not repos:
        repos = [DEFAULT_REPO]

    webhook_secret = args.webhook_secret if args.webhook_secret is not None else env.get("WEBHOOK_SECRET", "")
    allow_unsigned = bool(args.allow_unsigned)
    if not allow_unsigned and not webhook_secret:
        raise ValueError("WEBHOOK_SECRET is required unless --allow-unsigned is set")

    max_findings = (
        args.max_findings
        if args.max_findings is not None
        else int_from_string(
            env.get("REVIEW_MAX_INLINE_COMMENTS"),
            default=DEFAULT_MAX_FINDINGS,
            minimum=1,
            maximum=100,
        )
    )
    ollama_config = OllamaConfig.from_mapping(env)

    return WebhookConfig(
        host=args.host,
        port=args.port,
        allowed_repos=frozenset(repos),
        webhook_secret=webhook_secret,
        allow_unsigned=allow_unsigned,
        review_draft_prs=bool_from_string(env.get("REVIEW_DRAFT_PRS"), default=False),
        max_body_bytes=args.max_body_bytes,
        github_timeout=args.github_timeout,
        max_findings=max_findings,
        ollama_config=ollama_config,
        github_env=env,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Listen for GitHub webhooks and run the PR review agent.")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Host interface to bind. Default: {DEFAULT_HOST}.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to bind. Default: {DEFAULT_PORT}.")
    parser.add_argument(
        "--repo",
        action="append",
        help=f"Allowed repository full name. Repeatable. Default: {DEFAULT_REPO}.",
    )
    parser.add_argument("--webhook-secret", help="GitHub webhook secret. Overrides WEBHOOK_SECRET.")
    parser.add_argument("--allow-unsigned", action="store_true", help="Skip signature validation for local testing.")
    parser.add_argument("--env-file", default=".env", help="Environment file to load before process env. Default: .env.")
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=DEFAULT_MAX_BODY_BYTES,
        help=f"Maximum webhook body size. Default: {DEFAULT_MAX_BODY_BYTES}.",
    )
    parser.add_argument(
        "--github-timeout",
        type=float,
        default=DEFAULT_GITHUB_TIMEOUT,
        help=f"Timeout in seconds for GitHub API calls. Default: {DEFAULT_GITHUB_TIMEOUT}.",
    )
    parser.add_argument(
        "--max-findings",
        type=int,
        help="Maximum findings to render in GitHub reviews and stdout audit output. Defaults to REVIEW_MAX_INLINE_COMMENTS or 10.",
    )
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.port < 0 or args.port > 65535:
        parser.error("--port must be between 0 and 65535")
    if args.max_body_bytes <= 0:
        parser.error("--max-body-bytes must be positive")
    if args.github_timeout <= 0:
        parser.error("--github-timeout must be positive")
    if args.max_findings is not None and args.max_findings <= 0:
        parser.error("--max-findings must be positive")


def short_sha(value: str) -> str:
    return value[:12] if value else ""


def configure_logging(
    *,
    log_path: Path = DEFAULT_LOG_PATH,
    level: int = logging.INFO,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> Path:
    resolved_log_path = log_path.expanduser().resolve()
    resolved_log_path.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        if getattr(handler, PR_REVIEW_AGENT_LOG_HANDLER, False):
            handler.close()

    formatter = logging.Formatter(LOG_FORMAT)
    stderr_handler = logging.StreamHandler()
    stderr_handler.setFormatter(formatter)
    setattr(stderr_handler, PR_REVIEW_AGENT_LOG_HANDLER, True)

    file_handler = RotatingFileHandler(
        resolved_log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    setattr(file_handler, PR_REVIEW_AGENT_LOG_HANDLER, True)

    root_logger.addHandler(stderr_handler)
    root_logger.addHandler(file_handler)
    return resolved_log_path


def llm_review_failure_reason(review: Review) -> Optional[str]:
    llm_metadata = review.metadata.get("llm")
    if not isinstance(llm_metadata, dict):
        return "LLM review did not run."
    if llm_metadata.get("enabled") is not True:
        return "LLM review was not enabled."
    if review.warnings:
        return "LLM review produced warnings."

    warning_count = llm_metadata.get("warnings")
    if isinstance(warning_count, bool):
        warning_count = 0
    if isinstance(warning_count, int) and warning_count > 0:
        return f"LLM review reported {warning_count} warning(s)."
    return None


def build_review_provenance(job: ReviewJob, pr: PullRequest, review: Review) -> dict[str, object]:
    llm_metadata = review.metadata.get("llm")
    if not isinstance(llm_metadata, dict):
        llm_metadata = {}

    provenance: dict[str, object] = {
        "deliveryId": job.delivery_id,
        "repo": job.repo,
        "pullNumber": job.pull_number,
        "action": job.action,
        "sender": job.sender_login,
        "headSha": job.head_sha,
        "filesChanged": len(pr.files),
        "rawPrDiffSha256": sha256_text(pr.raw_diff),
    }

    for source_key, target_key in (
        ("provider", "provider"),
        ("model", "model"),
        ("chunks", "llmChunks"),
        ("estimatedPromptTokens", "estimatedPromptTokens"),
        ("llmDiffSha256", "llmDiffSha256"),
        ("llmChunkSha256", "llmChunkSha256"),
    ):
        value = llm_metadata.get(source_key)
        if value is not None:
            provenance[target_key] = value

    return provenance


def build_llm_failure_log_metadata(
    job: ReviewJob,
    pr: PullRequest,
    review: Review,
    ollama_config: OllamaConfig,
) -> dict[str, str]:
    llm_metadata = review.metadata.get("llm")
    if not isinstance(llm_metadata, dict):
        llm_metadata = {}
    provenance = build_review_provenance(job, pr, review)
    model = text_value(provenance.get("model")) or ollama_config.model

    return {
        "model": log_value(model),
        "llm_chunks": log_value(provenance.get("llmChunks")),
        "estimated_prompt_tokens": log_value(provenance.get("estimatedPromptTokens")),
        "warning_count": log_value(llm_warning_count(review, llm_metadata)),
        "llm_diff_sha256": log_value(provenance.get("llmDiffSha256")),
        "llm_chunk_sha256": log_value(provenance.get("llmChunkSha256")),
        "raw_pr_diff_sha256": log_value(provenance.get("rawPrDiffSha256")),
    }


def llm_warning_count(review: Review, llm_metadata: dict[str, object]) -> int:
    metadata_count = llm_metadata.get("warnings")
    if isinstance(metadata_count, bool):
        metadata_count = None
    if isinstance(metadata_count, int):
        return max(metadata_count, len(review.warnings))
    return len(review.warnings)


def log_value(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        values = [log_value(item) for item in value]
        return ",".join(item for item in values if item != "unknown") or "unknown"
    return "unknown"


def post_github_review_with_retries(
    server: GitHubWebhookServer,
    job: ReviewJob,
    body: str,
) -> dict[str, object]:
    last_error: Optional[GitHubAPIError] = None
    for attempt in range(1, GITHUB_REVIEW_POST_ATTEMPTS + 1):
        try:
            return upsert_github_pr_review_from_api(
                job.repo,
                job.pull_number,
                commit_id=job.head_sha,
                body=body,
                timeout=server.config.github_timeout,
                env=server.config.github_env,
            )
        except GitHubAPIError as exc:
            last_error = exc
            if attempt >= GITHUB_REVIEW_POST_ATTEMPTS:
                break
            logging.warning(
                "review post failed delivery=%s repo=%s pr=%s attempt=%s/%s error=%s",
                job.delivery_id,
                job.repo,
                job.pull_number,
                attempt,
                GITHUB_REVIEW_POST_ATTEMPTS,
                exc,
            )
            time.sleep(GITHUB_REVIEW_POST_RETRY_SECONDS)

    assert last_error is not None
    raise last_error


def format_webhook_review_output(
    job: ReviewJob,
    pr: PullRequest,
    markdown: str,
    *,
    provenance: Optional[dict[str, object]] = None,
    posted_review: Optional[dict[str, object]] = None,
) -> str:
    context = (
        f"delivery={job.delivery_id} repo={job.repo} pr={job.pull_number} "
        f"action={job.action} head={short_sha(job.head_sha)}"
    )
    raw_diff = pr.raw_diff if pr.raw_diff.strip() else "(no unified diff returned)\n"
    if not raw_diff.endswith("\n"):
        raw_diff += "\n"
    if not markdown.endswith("\n"):
        markdown += "\n"
    posted_output = format_posted_review_output(context, provenance, posted_review)

    return (
        "\n"
        f"===== PR Diff {context} =====\n"
        f"{raw_diff}"
        "===== End PR Diff =====\n"
        f"===== PR Review {context} =====\n"
        f"{markdown}"
        "===== End PR Review =====\n"
        f"{posted_output}"
    )


def format_posted_review_output(
    context: str,
    provenance: Optional[dict[str, object]],
    posted_review: Optional[dict[str, object]],
) -> str:
    if provenance is None and posted_review is None:
        return ""

    title = "PR Review Posted" if posted_review is not None else "PR Review Provenance"
    lines = [f"===== {title} {context} ====="]
    if provenance is not None:
        lines.extend(
            [
                f"Model: {text_value(provenance.get('model')) or 'unknown'}",
                f"Provider: {text_value(provenance.get('provider')) or 'unknown'}",
                f"LLM chunks: {provenance.get('llmChunks', 'unknown')}",
                f"Estimated prompt tokens: {provenance.get('estimatedPromptTokens', 'unknown')}",
                f"LLM diff SHA-256: {text_value(provenance.get('llmDiffSha256')) or 'unknown'}",
                f"Raw PR diff SHA-256: {text_value(provenance.get('rawPrDiffSha256')) or 'unknown'}",
            ]
        )

    if posted_review is not None:
        lines.append(f"GitHub review id: {posted_review.get('id', 'unknown')}")
        lines.append(f"GitHub review URL: {github_review_url(posted_review) or 'unknown'}")

    lines.append(f"===== End {title} =====")
    return "\n".join(lines) + "\n"


def github_review_url(posted_review: dict[str, object]) -> str:
    html_url = text_value(posted_review.get("html_url"))
    if html_url:
        return html_url

    links = posted_review.get("_links")
    if isinstance(links, dict):
        html = links.get("html")
        if isinstance(html, dict):
            href = text_value(html.get("href"))
            if href:
                return href

    return text_value(posted_review.get("url"))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)

    try:
        config = build_config(args)
    except ValueError as exc:
        parser.error(str(exc))

    log_path = configure_logging()

    server = GitHubWebhookServer((config.host, config.port), GitHubWebhookHandler, config=config)
    host, port = server.server_address[:2]
    logging.info(
        (
            "serving pr-review-agent webhook on http://%s:%s allowed_repos=%s "
            "allow_unsigned=%s review_mode=llm_only model=%s log_path=%s"
        ),
        host,
        port,
        ",".join(sorted(config.allowed_repos)),
        config.allow_unsigned,
        config.ollama_config.model,
        log_path,
    )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_worker()
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
