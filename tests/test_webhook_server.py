import hashlib
import unittest
from unittest import mock

from pr_review_agent import Finding, GITHUB_PR_REVIEW_MARKER, GitHubAPIError, OllamaConfig, Review, parse_unified_diff
from server import GitHubWebhookServer, ReviewJob, WebhookConfig, format_webhook_review_output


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
        review = Review(
            pr=pr,
            findings=[],
            warnings=["Ollama review failed for chunk 1/1: connection refused"],
            metadata={"llm": {"enabled": True, "warnings": 1}},
        )

        with mock.patch("server.load_github_pr_from_api", return_value=pr):
            with mock.patch("server.review_pull_request", return_value=review):
                with mock.patch("server.render_markdown") as render_markdown:
                    with mock.patch("server.upsert_github_pr_review_from_api") as upsert_review:
                        with mock.patch("builtins.print") as print_mock:
                            with self.assertLogs(level="ERROR") as logs:
                                GitHubWebhookServer.review_job(fake_server, job)

        self.assertEqual(fake_server.counts, {"failed": 1})
        self.assertIn("llm_error=LLM review produced warnings", "\n".join(logs.output))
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
