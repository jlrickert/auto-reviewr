import hashlib
import io
import json
import unittest
from unittest import mock
from urllib.error import HTTPError

from pr_review_agent import (
    Finding,
    GITHUB_PR_REVIEW_MARKER,
    GitHubAPIError,
    OllamaConfig,
    ReviewOptions,
    build_github_pr_review_body,
    build_llm_chunks,
    list_github_pr_reviews_from_api,
    load_github_pr_from_api,
    normalize_llm_findings,
    parse_unified_diff,
    render_markdown,
    review_pull_request,
    review_with_ollama,
    upsert_github_pr_review_from_api,
)


class FakeHTTPResponse:
    def __init__(self, payload: object = None, headers=None, body: object = None) -> None:
        if body is None:
            self._body = json.dumps(payload).encode("utf-8")
        elif isinstance(body, bytes):
            self._body = body
        else:
            self._body = str(body).encode("utf-8")
        self.headers = dict(headers or {})

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class DiffParserTests(unittest.TestCase):
    def test_parses_added_line_numbers(self) -> None:
        raw = """diff --git a/src/example.ts b/src/example.ts
--- a/src/example.ts
+++ b/src/example.ts
@@ -10,2 +10,3 @@
 const first = true;
+const second = true;
 const third = true;
"""

        pr = parse_unified_diff(raw, title="example", source="test")

        self.assertEqual(len(pr.files), 1)
        self.assertEqual(pr.files[0].path, "src/example.ts")
        self.assertEqual(pr.files[0].added_lines[0].new_line_no, 11)
        self.assertEqual(pr.changed_paths, {"src/example.ts"})


class GithubPrLoaderTests(unittest.TestCase):
    def test_loader_fetches_metadata_paginated_files_and_raw_diff(self) -> None:
        base_url = "https://api.github.test"
        metadata_url = f"{base_url}/repos/acme/widgets/pulls/123"
        files_url = f"{base_url}/repos/acme/widgets/pulls/123/files?per_page=100"
        next_files_url = f"{base_url}/repos/acme/widgets/pulls/123/files?per_page=100&page=2"
        metadata = {
            "number": 123,
            "title": "Add feature",
            "html_url": "https://github.com/acme/widgets/pull/123",
            "user": {"login": "octocat"},
            "base": {"ref": "main"},
            "head": {"ref": "feature", "sha": "abcdef123456"},
        }
        raw_diff = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1 @@
-old from raw diff
+new from raw diff
diff --git a/docs/new.md b/docs/new.md
new file mode 100644
--- /dev/null
+++ b/docs/new.md
@@ -0,0 +1 @@
+hello from raw diff
"""
        responses = {
            metadata_url: FakeHTTPResponse(metadata),
            files_url: FakeHTTPResponse(
                [{"filename": "src/app.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"}],
                headers={"Link": f'<{next_files_url}>; rel="next"'},
            ),
            next_files_url: FakeHTTPResponse(
                [{"filename": "docs/new.md", "status": "added", "patch": "@@ -0,0 +1 @@\n+hello"}]
            ),
        }
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append((request, timeout))
            if request.full_url == metadata_url and request.get_header("Accept") == "application/vnd.github.diff":
                return FakeHTTPResponse(body=raw_diff)
            return responses[request.full_url]

        with mock.patch("pr_review_agent.urlopen", side_effect=fake_urlopen):
            pr = load_github_pr_from_api(
                "123",
                "acme/widgets",
                timeout=12.5,
                env={"GH_TOKEN": "ghp_test", "GITHUB_API_BASE_URL": base_url},
            )

        self.assertEqual(pr.title, "Add feature")
        self.assertEqual(pr.source, "github:acme/widgets#123")
        self.assertEqual(pr.url, "https://github.com/acme/widgets/pull/123")
        self.assertEqual(pr.metadata["author"], {"login": "octocat"})
        self.assertEqual(pr.metadata["baseRefName"], "main")
        self.assertEqual(pr.metadata["headRefName"], "feature")
        self.assertEqual(pr.metadata["headSha"], "abcdef123456")
        self.assertEqual(len(pr.metadata["files"]), 2)
        self.assertEqual(len(pr.files), 2)
        self.assertIn("new from raw diff", pr.raw_diff)
        self.assertEqual([request.full_url for request, _timeout in requests], [metadata_url, files_url, next_files_url, metadata_url])
        self.assertEqual([timeout for _request, timeout in requests], [12.5, 12.5, 12.5, 12.5])
        headers = {key.lower(): value for key, value in requests[0][0].header_items()}
        self.assertEqual(headers["authorization"], "Bearer ghp_test")
        self.assertEqual(headers["accept"], "application/vnd.github+json")
        self.assertEqual(headers["x-github-api-version"], "2022-11-28")
        self.assertEqual(headers["user-agent"], "pr-review-agent")

    def test_loader_synthesizes_diff_when_raw_diff_fetch_fails(self) -> None:
        base_url = "https://api.github.test"
        metadata_url = f"{base_url}/repos/acme/widgets/pulls/123"
        files_url = f"{base_url}/repos/acme/widgets/pulls/123/files?per_page=100"

        def fake_urlopen(request, timeout=None):
            if request.full_url == metadata_url and request.get_header("Accept") == "application/vnd.github.diff":
                raise HTTPError(request.full_url, 406, "Not Acceptable", {}, io.BytesIO(b'{"message":"no diff"}'))
            if request.full_url == metadata_url:
                return FakeHTTPResponse({"number": 123, "title": "Fallback", "html_url": "https://github.com/acme/widgets/pull/123"})
            if request.full_url == files_url:
                return FakeHTTPResponse([{"filename": "src/app.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"}])
            self.fail(f"unexpected URL: {request.full_url}")

        with mock.patch("pr_review_agent.urlopen", side_effect=fake_urlopen):
            pr = load_github_pr_from_api("123", "acme/widgets", env={"GITHUB_TOKEN": "fallback", "GITHUB_API_BASE_URL": base_url})

        self.assertIn("rawDiffError", pr.metadata)
        self.assertIn("diff --git a/src/app.py b/src/app.py", pr.raw_diff)
        self.assertIn("+new", pr.raw_diff)

    def test_loader_requires_token(self) -> None:
        with self.assertRaisesRegex(GitHubAPIError, "GH_TOKEN or GITHUB_TOKEN is required"):
            load_github_pr_from_api("123", "acme/widgets", env={})

    def test_loader_reports_github_error_message(self) -> None:
        error = HTTPError(
            "https://api.github.com/repos/acme/widgets/pulls/123",
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"message":"Resource not accessible by personal access token"}'),
        )

        with mock.patch("pr_review_agent.urlopen", side_effect=error):
            with self.assertRaisesRegex(
                GitHubAPIError,
                "GitHub API request failed \\(403 Forbidden\\): Resource not accessible by personal access token",
            ):
                load_github_pr_from_api("123", "acme/widgets", env={"GH_TOKEN": "bad-token"})


class GithubReviewApiTests(unittest.TestCase):
    def test_upsert_creates_comment_review_when_no_marker_exists(self) -> None:
        base_url = "https://api.github.test"
        reviews_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews?per_page=100"
        create_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews"
        body = build_github_pr_review_body("# Review\n", metadata={"deliveryId": "delivery-1"})
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append((request, timeout))
            if request.full_url == reviews_url:
                return FakeHTTPResponse([{"id": 1, "body": "human review"}])
            if request.full_url == create_url:
                return FakeHTTPResponse({"id": 2, "body": body})
            self.fail(f"unexpected URL: {request.full_url}")

        with mock.patch("pr_review_agent.urlopen", side_effect=fake_urlopen):
            result = upsert_github_pr_review_from_api(
                "acme/widgets",
                "123",
                commit_id="abcdef123456",
                body=body,
                timeout=12.5,
                env={"GH_TOKEN": "ghp_test", "GITHUB_API_BASE_URL": base_url},
            )

        self.assertEqual(result["id"], 2)
        self.assertEqual([request.full_url for request, _timeout in requests], [reviews_url, create_url])
        self.assertEqual([timeout for _request, timeout in requests], [12.5, 12.5])
        payload = json.loads(requests[1][0].data.decode("utf-8"))
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["commit_id"], "abcdef123456")
        self.assertEqual(payload["body"], body)
        self.assertIn(GITHUB_PR_REVIEW_MARKER, body)
        self.assertIn("<!-- pr-review-agent:metadata", body)

    def test_upsert_updates_newest_existing_marked_review(self) -> None:
        base_url = "https://api.github.test"
        reviews_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews?per_page=100"
        update_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews/5"
        body = build_github_pr_review_body("# Updated Review\n")
        old_marked_body = build_github_pr_review_body("# Old Review\n")
        newer_marked_body = build_github_pr_review_body("# Newer Old Review\n")
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            if request.full_url == reviews_url:
                return FakeHTTPResponse(
                    [
                        {"id": 1, "body": old_marked_body},
                        {"id": 3, "body": "human review"},
                        {"id": 5, "body": newer_marked_body},
                    ]
                )
            if request.full_url == update_url:
                return FakeHTTPResponse({"id": 5, "body": body})
            self.fail(f"unexpected URL: {request.full_url}")

        with mock.patch("pr_review_agent.urlopen", side_effect=fake_urlopen):
            result = upsert_github_pr_review_from_api(
                "acme/widgets",
                "123",
                commit_id="abcdef123456",
                body=body,
                env={"GH_TOKEN": "ghp_test", "GITHUB_API_BASE_URL": base_url},
            )

        self.assertEqual(result["id"], 5)
        self.assertEqual([request.full_url for request in requests], [reviews_url, update_url])
        self.assertEqual(requests[1].get_method(), "PUT")
        self.assertEqual(json.loads(requests[1].data.decode("utf-8")), {"body": body})

    def test_list_reviews_paginates(self) -> None:
        base_url = "https://api.github.test"
        reviews_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews?per_page=100"
        next_reviews_url = f"{base_url}/repos/acme/widgets/pulls/123/reviews?per_page=100&page=2"
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            if request.full_url == reviews_url:
                return FakeHTTPResponse([{"id": 1, "body": "first page"}], headers={"Link": f'<{next_reviews_url}>; rel="next"'})
            if request.full_url == next_reviews_url:
                return FakeHTTPResponse([{"id": 2, "body": "second page"}])
            self.fail(f"unexpected URL: {request.full_url}")

        with mock.patch("pr_review_agent.urlopen", side_effect=fake_urlopen):
            reviews = list_github_pr_reviews_from_api(
                "acme/widgets",
                "123",
                env={"GH_TOKEN": "ghp_test", "GITHUB_API_BASE_URL": base_url},
            )

        self.assertEqual([review["id"] for review in reviews], [1, 2])
        self.assertEqual([request.full_url for request in requests], [reviews_url, next_reviews_url])

    def test_review_body_includes_visible_and_hidden_provenance_without_raw_diff(self) -> None:
        raw_diff = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 print("hello")
+print("world")
"""
        provenance = {
            "deliveryId": "delivery-1",
            "repo": "acme/widgets",
            "pullNumber": "123",
            "action": "opened",
            "sender": "octocat",
            "headSha": "abcdef123456",
            "filesChanged": 1,
            "provider": "ollama",
            "model": "llama3.2",
            "llmChunks": 2,
            "estimatedPromptTokens": 4321,
            "llmDiffSha256": "llm-diff-sha",
            "llmChunkSha256": ["chunk-a", "chunk-b"],
            "rawPrDiffSha256": hashlib.sha256(raw_diff.encode("utf-8")).hexdigest(),
        }

        body = build_github_pr_review_body("# Review\n", metadata=provenance, provenance=provenance)

        self.assertIn("## Review provenance", body)
        self.assertIn("- Model: `llama3.2`", body)
        self.assertIn("- Provider: `ollama`", body)
        self.assertIn("- PR head SHA: `abcdef123456`", body)
        self.assertIn("- Files changed: `1`", body)
        self.assertIn("- LLM chunks: `2`", body)
        self.assertIn("- Estimated prompt tokens: `4321`", body)
        self.assertIn("- LLM diff SHA-256: `llm-diff-sha`", body)
        self.assertIn('"deliveryId":"delivery-1"', body)
        self.assertIn('"rawPrDiffSha256"', body)
        self.assertIn('"llmChunkSha256":["chunk-a","chunk-b"]', body)
        self.assertNotIn("diff --git", body)


class LlmReviewTests(unittest.TestCase):
    def sample_pr(self):
        raw = """diff --git a/src/a.ts b/src/a.ts
--- a/src/a.ts
+++ b/src/a.ts
@@ -1 +1,2 @@
 const a = 1;
+const addedA = true;
diff --git a/src/b.ts b/src/b.ts
--- a/src/b.ts
+++ b/src/b.ts
@@ -1 +1,2 @@
 const b = 1;
+const addedB = true;
diff --git a/src/c.ts b/src/c.ts
--- a/src/c.ts
+++ b/src/c.ts
@@ -1 +1,2 @@
 const c = 1;
+const addedC = true;
"""
        return parse_unified_diff(raw, title="chunk me", source="test")

    def test_chunking_respects_file_limit_and_hashes_llm_input(self) -> None:
        pr = self.sample_pr()
        config = OllamaConfig(max_files_per_call=2, max_prompt_tokens=100000)
        chunks, warnings = build_llm_chunks(pr, config)

        self.assertEqual(len(chunks), 2)
        self.assertEqual([len(chunk.files) for chunk in chunks], [2, 1])
        self.assertEqual(warnings, [])
        expected_hash = hashlib.sha256("".join(chunk.raw_diff for chunk in chunks).encode("utf-8")).hexdigest()
        self.assertEqual(hashlib.sha256("".join(chunk.raw_diff for chunk in chunks).encode("utf-8")).hexdigest(), expected_hash)

    def test_normalizes_llm_findings_to_changed_files(self) -> None:
        findings = normalize_llm_findings(
            {
                "findings": [
                    {
                        "severity": "HIGH",
                        "title": "Real issue",
                        "filePath": "src/a.ts",
                        "line": "2",
                        "message": "This points at a changed file.",
                        "suggestion": "Fix it.",
                        "confidence": "HIGH",
                    },
                    {
                        "severity": "critical",
                        "title": "Out of scope",
                        "filePath": "src/missing.ts",
                        "line": 1,
                        "message": "Drop this.",
                        "suggestion": "Noop.",
                        "confidence": "high",
                    },
                ]
            },
            self.sample_pr(),
        )

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].rule_id, "llm.code-review")
        self.assertEqual(findings[0].severity, "high")
        self.assertEqual(findings[0].line, 2)
        self.assertEqual(findings[0].confidence, "high")

    def test_review_with_ollama_uses_chunk_metadata(self) -> None:
        class FakeClient:
            def review_chunk(self, pr, chunk):
                return [
                    Finding(
                        rule_id="llm.code-review",
                        severity="medium",
                        title=f"Model finding {chunk.index}",
                        file_path=chunk.files[0].path,
                        line=2,
                        message="The model found a concrete issue.",
                        suggestion="Fix the issue.",
                        confidence="medium",
                    )
                ]

        pr = self.sample_pr()
        config = OllamaConfig(model="test-model", max_files_per_call=1, max_prompt_tokens=100000)
        findings, warnings, metadata = review_with_ollama(pr, config, client=FakeClient())
        chunks, _chunk_warnings = build_llm_chunks(pr, config)

        self.assertEqual(len(findings), 3)
        self.assertEqual(warnings, [])
        self.assertEqual(metadata["provider"], "ollama")
        self.assertEqual(metadata["model"], "test-model")
        self.assertEqual(metadata["chunks"], 3)
        self.assertEqual(metadata["estimatedPromptTokens"], sum(chunk.estimated_tokens for chunk in chunks))
        self.assertEqual(metadata["llmDiffSha256"], hashlib.sha256("".join(chunk.raw_diff for chunk in chunks).encode("utf-8")).hexdigest())
        self.assertEqual(metadata["llmChunkSha256"], [hashlib.sha256(chunk.raw_diff.encode("utf-8")).hexdigest() for chunk in chunks])
        self.assertEqual(metadata["findings"], 3)
        self.assertEqual(metadata["warnings"], 0)

    def test_review_pull_request_is_llm_only(self) -> None:
        llm_finding = Finding(
            rule_id="llm.code-review",
            severity="medium",
            title="Model finding",
            file_path="src/a.ts",
            line=2,
            message="The model found a concrete issue.",
            suggestion="Fix the issue.",
            confidence="medium",
        )

        with mock.patch("pr_review_agent.review_with_ollama", return_value=([llm_finding], [], {"enabled": True, "provider": "ollama"})):
            review = review_pull_request(
                self.sample_pr(),
                options=ReviewOptions(use_llm=True, use_rules=False, ollama_config=OllamaConfig()),
            )

        self.assertEqual(review.findings, [llm_finding])
        self.assertEqual(review.warnings, [])
        self.assertEqual(review.metadata["llm"], {"enabled": True, "provider": "ollama"})
        self.assertIn("Source: `llm.code-review`", render_markdown(review))


if __name__ == "__main__":
    unittest.main()
