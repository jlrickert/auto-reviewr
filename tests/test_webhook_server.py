import hmac
import hashlib
import io
import json
import logging
import queue
import tempfile
import threading
import time
import unittest
from email.message import Message
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest import mock

from pr_review_agent import Finding, GITHUB_PR_REVIEW_MARKER, GitHubAPIError, OllamaConfig, Review, parse_unified_diff
from server import (
    GitHubWebhookHandler,
    GitHubWebhookServer,
    RequestError,
    ReviewJob,
    WebhookConfig,
    configure_logging,
    format_webhook_review_output,
)


def sample_llm_metadata(*, model: str = "smoke-model", diff_sha: str = "llm-diff-sha") -> dict[str, object]:
    return {
        "enabled": True,
        "provider": "ollama",
        "model": model,
        "chunks": 1,
        "estimatedPromptTokens": 1234,
        "llmDiffSha256": diff_sha,
        "llmChunkSha256": ["chunk-sha"],
        "findings": 0,
        "warnings": 0,
    }


class FakeWebhookServer:
    def __init__(self) -> None:
        self.config = WebhookConfig(
            host="127.0.0.1",
            port=0,
            allowed_repos=frozenset({"owner/repo"}),
            webhook_secret="secret",
            allow_unsigned=False,
            review_draft_prs=False,
            max_body_bytes=4096,
            github_timeout=0.1,
            max_findings=10,
            ollama_config=OllamaConfig(),
            github_env={"GH_TOKEN": "token"},
        )
        self.counts: dict[str, int] = {}

    def increment(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1


class LoggingSetupTests(unittest.TestCase):
    def test_configure_logging_creates_parent_and_writes_file(self) -> None:
        root_logger = logging.getLogger()
        original_handlers = list(root_logger.handlers)
        original_level = root_logger.level

        with tempfile.TemporaryDirectory() as temp_dir, mock.patch("sys.stderr", io.StringIO()):
            log_path = Path(temp_dir) / "nested" / "pr-review-agent.log"
            try:
                resolved_log_path = configure_logging(log_path=log_path, max_bytes=4096, backup_count=1)
                logging.info("logging setup smoke line")
                for handler in root_logger.handlers:
                    handler.flush()

                self.assertEqual(resolved_log_path, log_path.resolve())
                self.assertTrue(log_path.parent.is_dir())
                self.assertTrue(
                    any(isinstance(handler, RotatingFileHandler) for handler in root_logger.handlers)
                )
                self.assertIn("logging setup smoke line", log_path.read_text(encoding="utf-8"))
            finally:
                for handler in list(root_logger.handlers):
                    root_logger.removeHandler(handler)
                    if handler not in original_handlers:
                        handler.close()
                for handler in original_handlers:
                    root_logger.addHandler(handler)
                root_logger.setLevel(original_level)


class FakeBoundaryServer:
    def __init__(self, *, allow_unsigned: bool = False) -> None:
        self.config = WebhookConfig(
            host="127.0.0.1",
            port=0,
            allowed_repos=frozenset({"owner/repo"}),
            webhook_secret="secret",
            allow_unsigned=allow_unsigned,
            review_draft_prs=False,
            max_body_bytes=4096,
            github_timeout=0.1,
            max_findings=10,
            ollama_config=OllamaConfig(),
            github_env={"GH_TOKEN": "token"},
        )
        self.jobs: queue.Queue[ReviewJob] = queue.Queue()
        self.delivery_lock = threading.Lock()
        self.delivery_ids: set[str] = set()
        self.stats_lock = threading.Lock()
        self.stats = {"accepted": 0, "ignored": 0, "failed": 0, "completed": 0}
        self.started_at = time.time()

    def mark_delivery_seen(self, delivery_id: str) -> bool:
        with self.delivery_lock:
            if delivery_id in self.delivery_ids:
                return False
            self.delivery_ids.add(delivery_id)
            return True

    def increment(self, key: str) -> None:
        with self.stats_lock:
            self.stats[key] = self.stats.get(key, 0) + 1


class WebhookBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeBoundaryServer()

    def handler(self, body: bytes, headers: dict[str, str]):
        message = Message()
        for key, value in headers.items():
            message[key] = value
        handler = object.__new__(GitHubWebhookHandler)
        handler.server = self.server
        handler.headers = message
        handler.rfile = io.BytesIO(body)
        handler.close_connection = False
        return handler

    def signed_headers(self, body: bytes, *, event: str = "ping", delivery: str = "delivery-1") -> dict[str, str]:
        signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": f"sha256={signature}",
        }

    def handle_payload(self, payload: dict[str, object], *, event: str = "ping", delivery: str = "delivery-1"):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        handler = self.handler(body, self.signed_headers(body, event=event, delivery=delivery))
        raw_body = handler.read_raw_body()
        handler.verify_signature(raw_body)
        return handler.handle_github_event(event, delivery, json.loads(raw_body.decode("utf-8")))

    def test_health_payload(self) -> None:
        payload = GitHubWebhookServer.health_payload(self.server)

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["service"], "pr-review-agent-webhook")
        self.assertEqual(payload["repoAllowlist"], ["owner/repo"])
        self.assertEqual(payload["reviewMode"], "llm_only")
        self.assertEqual(payload["stats"], {"accepted": 0, "ignored": 0, "failed": 0, "completed": 0})

    def test_rejects_missing_signature_in_signed_mode(self) -> None:
        body = b'{"zen":"Keep it logically awesome."}'
        handler = self.handler(body, {"Content-Type": "application/json", "Content-Length": str(len(body))})

        with self.assertRaises(RequestError) as raised:
            handler.verify_signature(body)

        self.assertEqual(raised.exception.status.value, 403)
        self.assertEqual(raised.exception.code, "missing_signature")

    def test_rejects_invalid_content_type(self) -> None:
        handler = self.handler(b"{}", {"Content-Type": "text/plain", "Content-Length": "2"})

        with self.assertRaises(RequestError) as raised:
            handler.read_raw_body()

        self.assertEqual(raised.exception.status.value, 400)
        self.assertEqual(raised.exception.code, "invalid_content_type")

    def test_accepts_signed_ping_and_ignores_duplicate_delivery(self) -> None:
        first_payload = self.handle_payload({"repository": {"full_name": "owner/repo"}})
        second_payload = self.handle_payload({"repository": {"full_name": "owner/repo"}})

        self.assertTrue(first_payload["accepted"])
        self.assertFalse(second_payload["accepted"])
        self.assertEqual(second_payload["reason"], "duplicate_delivery")

    def test_filters_unsupported_action_repo_and_draft_prs(self) -> None:
        base_pr = {
            "number": 123,
            "repository": {"full_name": "owner/repo"},
            "pull_request": {"number": 123, "draft": False, "head": {"sha": "abcdef123456"}},
            "sender": {"login": "octocat"},
        }

        payload = self.handle_payload({**base_pr, "action": "closed"}, event="pull_request", delivery="delivery-action")
        self.assertFalse(payload["accepted"])
        self.assertEqual(payload["reason"], "unsupported_action")

        payload = self.handle_payload(
            {**base_pr, "action": "opened", "repository": {"full_name": "other/repo"}},
            event="pull_request",
            delivery="delivery-repo",
        )
        self.assertFalse(payload["accepted"])
        self.assertEqual(payload["reason"], "repo_not_allowed")

        draft_pr = dict(base_pr["pull_request"])
        draft_pr["draft"] = True
        payload = self.handle_payload(
            {**base_pr, "action": "opened", "pull_request": draft_pr},
            event="pull_request",
            delivery="delivery-draft",
        )
        self.assertFalse(payload["accepted"])
        self.assertEqual(payload["reason"], "draft_pull_request")


class WebhookWorkerTests(unittest.TestCase):
    def test_worker_logs_github_api_failure(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )

        with mock.patch(
            "server.load_github_pr_from_api",
            side_effect=GitHubAPIError("GH_TOKEN or GITHUB_TOKEN is required for GitHub API PR loading."),
        ):
            with self.assertLogs(level="ERROR") as logs:
                GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"failed": 1})
        log_output = "\n".join(logs.output)
        self.assertIn("github_api_error=GH_TOKEN or GITHUB_TOKEN is required", log_output)
        self.assertNotIn("GitHub CLI", log_output)

    def test_worker_runs_llm_only_review_and_prints_success(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )
        pr = parse_unified_diff(
            """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
""",
            title="Test PR",
            source="test",
        )
        llm_finding = Finding(
            rule_id="llm.code-review",
            severity="medium",
            title="Model finding",
            file_path="src/app.py",
            line=2,
            message="The model found a concrete issue.",
            suggestion="Fix the issue.",
            confidence="medium",
        )
        review = Review(pr=pr, findings=[llm_finding], metadata={"llm": sample_llm_metadata()})
        posted_url = "https://github.com/owner/repo/pull/123#pullrequestreview-99"

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review) as review_pull_request:
                with mock.patch("server.render_markdown", return_value="# Review\n") as render_markdown:
                    with mock.patch(
                        "server.upsert_github_pr_review_from_api",
                        return_value={"id": 99, "html_url": posted_url},
                    ) as upsert_review:
                        with mock.patch("builtins.print") as print_mock:
                            GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"completed": 1})
        options = review_pull_request.call_args.kwargs["options"]
        self.assertTrue(options.use_llm)
        self.assertFalse(options.use_rules)
        self.assertIs(options.ollama_config, fake_server.config.ollama_config)
        render_markdown.assert_called_once_with(review, max_findings=10)
        upsert_review.assert_called_once()
        self.assertEqual(upsert_review.call_args.args[:2], ("owner/repo", "123"))
        self.assertEqual(upsert_review.call_args.kwargs["commit_id"], "abcdef123456")
        self.assertEqual(upsert_review.call_args.kwargs["timeout"], fake_server.config.github_timeout)
        self.assertIs(upsert_review.call_args.kwargs["env"], fake_server.config.github_env)
        body = upsert_review.call_args.kwargs["body"]
        self.assertIn(GITHUB_PR_REVIEW_MARKER, body)
        self.assertIn("## Review provenance", body)
        self.assertIn("- Model: `smoke-model`", body)
        self.assertIn("- Provider: `ollama`", body)
        self.assertIn("- PR head SHA: `abcdef123456`", body)
        self.assertIn("- LLM diff SHA-256: `llm-diff-sha`", body)
        self.assertIn('"deliveryId":"delivery-1"', body)
        self.assertIn('"rawPrDiffSha256"', body)
        self.assertIn("# Review", body)
        self.assertNotIn("diff --git", body)
        output = print_mock.call_args.args[0]
        self.assertIn("===== PR Diff ", output)
        self.assertIn("diff --git a/src/app.py b/src/app.py", output)
        self.assertIn("===== PR Review ", output)
        self.assertIn("===== PR Review Posted ", output)
        self.assertIn("Model: smoke-model", output)
        self.assertIn("LLM diff SHA-256: llm-diff-sha", output)
        self.assertIn("GitHub review id: 99", output)
        self.assertIn(f"GitHub review URL: {posted_url}", output)

    def test_worker_posts_review_before_marking_completed(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )
        pr = parse_unified_diff(
            """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
""",
            title="Test PR",
            source="test",
        )
        review = Review(pr=pr, findings=[], metadata={"llm": sample_llm_metadata()})

        def fake_upsert(*args, **kwargs):
            self.assertEqual(fake_server.counts, {})
            return {"id": 99}

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review):
                with mock.patch("server.render_markdown", return_value="# Review\n"):
                    with mock.patch("server.upsert_github_pr_review_from_api", side_effect=fake_upsert):
                        with mock.patch("builtins.print"):
                            GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"completed": 1})

    def test_worker_retries_github_review_post_failure(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )
        pr = parse_unified_diff(
            """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
""",
            title="Test PR",
            source="test",
        )
        review = Review(pr=pr, findings=[], metadata={"llm": sample_llm_metadata()})

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review):
                with mock.patch("server.render_markdown", return_value="# Review\n"):
                    with mock.patch(
                        "server.upsert_github_pr_review_from_api",
                        side_effect=[GitHubAPIError("temporary failure"), {"id": 99}],
                    ) as upsert_review:
                        with mock.patch("server.time.sleep") as sleep:
                            with mock.patch("builtins.print") as print_mock:
                                GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"completed": 1})
        self.assertEqual(upsert_review.call_count, 2)
        sleep.assert_called_once_with(180)
        print_mock.assert_called_once()

    def test_worker_fails_after_exhausting_github_review_post_retries(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )
        pr = parse_unified_diff(
            """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
""",
            title="Test PR",
            source="test",
        )
        review = Review(pr=pr, findings=[], metadata={"llm": sample_llm_metadata()})

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review):
                with mock.patch("server.render_markdown", return_value="# Review\n"):
                    with mock.patch(
                        "server.upsert_github_pr_review_from_api",
                        side_effect=GitHubAPIError("permanent failure"),
                    ) as upsert_review:
                        with mock.patch("server.time.sleep") as sleep:
                            with mock.patch("builtins.print") as print_mock:
                                with self.assertLogs(level="ERROR") as logs:
                                    GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"failed": 1})
        self.assertEqual(upsert_review.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(180), mock.call(180)])
        print_mock.assert_not_called()
        self.assertIn("review_post_error=permanent failure", "\n".join(logs.output))

    def test_worker_fails_when_llm_review_reports_warning(self) -> None:
        fake_server = FakeWebhookServer()
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef123456",
            sender_login="octocat",
        )
        raw_diff = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
"""
        pr = parse_unified_diff(
            raw_diff,
            title="Test PR",
            source="test",
        )
        review = Review(
            pr=pr,
            findings=[],
            warnings=["Ollama review failed for chunk 1/1: connection refused"],
            metadata={
                "llm": {
                    "enabled": True,
                    "model": "failure-model",
                    "chunks": 1,
                    "estimatedPromptTokens": 987,
                    "warnings": 1,
                    "llmDiffSha256": "safe-llm-diff-sha",
                    "llmChunkSha256": ["safe-chunk-sha"],
                }
            },
        )

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review):
                with mock.patch("server.render_markdown") as render_markdown:
                    with mock.patch("server.upsert_github_pr_review_from_api") as upsert_review:
                        with mock.patch("builtins.print") as print_mock:
                            with self.assertLogs(level="ERROR") as logs:
                                GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"failed": 1})
        log_output = "\n".join(logs.output)
        self.assertIn("delivery=delivery-1 repo=owner/repo pr=123", log_output)
        self.assertIn("llm_error=LLM review produced warnings", log_output)
        self.assertIn("model=failure-model", log_output)
        self.assertIn("llm_chunks=1", log_output)
        self.assertIn("estimated_prompt_tokens=987", log_output)
        self.assertIn("warning_count=1", log_output)
        self.assertIn("llm_diff_sha256=safe-llm-diff-sha", log_output)
        self.assertIn("llm_chunk_sha256=safe-chunk-sha", log_output)
        self.assertIn(f"raw_pr_diff_sha256={hashlib.sha256(raw_diff.encode('utf-8')).hexdigest()}", log_output)
        self.assertNotIn("diff --git", log_output)
        self.assertNotIn('print("world")', log_output)
        render_markdown.assert_not_called()
        upsert_review.assert_not_called()
        print_mock.assert_not_called()


class WebhookOutputFormattingTests(unittest.TestCase):
    def test_review_output_includes_raw_diff_and_markdown(self) -> None:
        job = ReviewJob(
            delivery_id="delivery-1",
            repo="owner/repo",
            pull_number="123",
            action="opened",
            head_sha="abcdef1234567890",
            sender_login="octocat",
        )
        raw_diff = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
diff --git a/tests/test_app.py b/tests/test_app.py
index 3333333..4444444 100644
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -1 +1,2 @@
 def test_app():
+    assert True
"""
        pr = parse_unified_diff(raw_diff, title="Test PR", source="test")
        provenance = {
            "provider": "ollama",
            "model": "smoke-model",
            "llmChunks": 2,
            "estimatedPromptTokens": 2048,
            "llmDiffSha256": "llm-diff-sha",
            "rawPrDiffSha256": hashlib.sha256(raw_diff.encode("utf-8")).hexdigest(),
        }
        posted_url = "https://github.com/owner/repo/pull/123#pullrequestreview-99"

        output = format_webhook_review_output(
            job,
            pr,
            "# Code Review\n\nNo findings.\n",
            provenance=provenance,
            posted_review={"id": 99, "html_url": posted_url},
        )

        self.assertIn("===== PR Diff delivery=delivery-1 repo=owner/repo pr=123 action=opened head=abcdef123456 =====", output)
        self.assertIn("diff --git a/src/app.py b/src/app.py", output)
        self.assertIn("diff --git a/tests/test_app.py b/tests/test_app.py", output)
        self.assertIn("===== PR Review delivery=delivery-1 repo=owner/repo pr=123 action=opened head=abcdef123456 =====", output)
        self.assertIn("# Code Review", output)
        self.assertIn("===== PR Review Posted delivery=delivery-1 repo=owner/repo pr=123 action=opened head=abcdef123456 =====", output)
        self.assertIn("Model: smoke-model", output)
        self.assertIn("LLM diff SHA-256: llm-diff-sha", output)
        self.assertIn(f"Raw PR diff SHA-256: {provenance['rawPrDiffSha256']}", output)
        self.assertIn("GitHub review id: 99", output)
        self.assertIn(f"GitHub review URL: {posted_url}", output)

    def test_review_output_uses_placeholder_for_empty_raw_diff(self) -> None:
        job = ReviewJob(
            delivery_id="delivery-2",
            repo="owner/repo",
            pull_number="124",
            action="synchronize",
            head_sha="1234567890abcdef",
            sender_login="octocat",
        )
        pr = parse_unified_diff("", title="Empty PR", source="test")

        output = format_webhook_review_output(job, pr, "# Code Review\n")

        self.assertIn("===== PR Diff ", output)
        self.assertIn("(no unified diff returned)", output)
        self.assertIn("===== PR Review ", output)


if __name__ == "__main__":
    unittest.main()
