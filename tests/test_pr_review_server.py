import http.client
import json
import threading
import unittest
from unittest import mock

from pr_review_agent import GitHubAPIError
from pr_review_server import ReviewHTTPServer, ReviewRequestHandler


SAMPLE_DIFF = """diff --git a/src/routes/users.ts b/src/routes/users.ts
--- a/src/routes/users.ts
+++ b/src/routes/users.ts
@@ -1,2 +1,4 @@
 router.get("/:id", handler);
+router.get("/search", handler);
+const query = `SELECT * FROM users WHERE name = ${req.query.name}`;
"""


class QuietReviewRequestHandler(ReviewRequestHandler):
    def log_message(self, format, *args) -> None:
        pass


class PrReviewServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ReviewHTTPServer(
            ("127.0.0.1", 0),
            QuietReviewRequestHandler,
            max_body_bytes=4096,
            github_timeout=0.1,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address[:2]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body=None, headers=None):
        request_headers = dict(headers or {})
        request_body = body
        if isinstance(body, dict):
            request_body = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")

        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request(method, path, body=request_body, headers=request_headers)
            response = connection.getresponse()
            raw_body = response.read()
            return response.status, json.loads(raw_body.decode("utf-8"))
        finally:
            connection.close()

    def test_health(self) -> None:
        status, payload = self.request("GET", "/health")

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "service": "pr-review-agent", "sources": ["diff", "github"]})

    def test_diff_review_returns_finding_structure(self) -> None:
        status, payload = self.request(
            "POST",
            "/review",
            {"source": "diff", "title": "sample PR", "diff": SAMPLE_DIFF},
        )

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        review = payload["review"]
        self.assertEqual(review["title"], "sample PR")
        self.assertEqual(review["filesChanged"], 1)
        rule_ids = {finding["ruleId"] for finding in review["findings"]}
        self.assertIn("express.route-order", rule_ids)
        self.assertIn("security.sql-injection", rule_ids)
        self.assertIn("countsBySeverity", review)

    def test_markdown_response_path(self) -> None:
        status, payload = self.request(
            "POST",
            "/review",
            {
                "source": "diff",
                "title": "sample PR",
                "diff": SAMPLE_DIFF,
                "format": "markdown",
                "maxFindings": 1,
            },
        )

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertIn("# Code Review: sample PR", payload["markdown"])
        self.assertIn("Only showing 1", payload["markdown"])

    def test_invalid_json(self) -> None:
        status, payload = self.request(
            "POST",
            "/review",
            b"{bad",
            {"Content-Type": "application/json"},
        )

        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_json")

    def test_missing_fields(self) -> None:
        status, payload = self.request("POST", "/review", {"source": "diff"})

        self.assertEqual(status, 422)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_field")

    def test_oversized_body(self) -> None:
        status, payload = self.request(
            "POST",
            "/review",
            b"x" * (self.server.max_body_bytes + 1),
            {"Content-Type": "application/json"},
        )

        self.assertEqual(status, 413)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "body_too_large")

    def test_github_loader_failure_returns_502(self) -> None:
        error = GitHubAPIError("GitHub API request failed (403 Forbidden): bad token")
        with mock.patch("pr_review_server.load_github_pr_from_api", side_effect=error):
            status, payload = self.request(
                "POST",
                "/review",
                {"source": "github", "repo": "owner/repo", "pr": "123"},
            )

        self.assertEqual(status, 502)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "github_api_failed")
        self.assertIn("bad token", payload["error"]["message"])


if __name__ == "__main__":
    unittest.main()
