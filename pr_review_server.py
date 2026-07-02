#!/usr/bin/env python3
"""HTTP server for the dependency-free PR review agent."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

from pr_review_agent import (
    DEFAULT_RULES,
    GitHubAPIError,
    OllamaConfig,
    ReviewEngine,
    ReviewOptions,
    load_github_pr_from_api,
    merged_env,
    parse_unified_diff,
    render_markdown,
    review_pull_request,
    review_to_dict,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_GITHUB_TIMEOUT = 30.0
MAX_FINDINGS_CAP = 100


class RequestError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        github_timeout: Optional[float] = DEFAULT_GITHUB_TIMEOUT,
        use_llm: bool = False,
        ollama_config: Optional[OllamaConfig] = None,
        env_file: Path = Path(".env"),
    ) -> None:
        super().__init__(server_address, request_handler_class)
        self.max_body_bytes = max_body_bytes
        self.github_timeout = github_timeout
        self.use_llm = use_llm
        self.ollama_config = ollama_config
        self.env_file = env_file
        self.engine = ReviewEngine(DEFAULT_RULES)


class ReviewRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ReviewHTTPServer

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json(
                HTTPStatus.OK,
                {"ok": True, "service": "pr-review-agent", "sources": ["diff", "github"]},
            )
            return

        self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"No route for GET {path}.")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path != "/review":
            self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"No route for POST {path}.")
            return

        try:
            payload = self.read_json_payload()
            response = self.review_payload(payload)
            self.send_json(HTTPStatus.OK, response)
        except RequestError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except GitHubAPIError as exc:
            self.send_error_json(HTTPStatus.BAD_GATEWAY, "github_api_failed", str(exc))
        except Exception as exc:  # pragma: no cover - keeps the HTTP boundary predictable.
            self.log_error("Unhandled review server error: %s", exc)
            self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "server_error", "Unexpected server error.")

    def read_json_payload(self) -> dict[str, Any]:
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
        if body_size > self.server.max_body_bytes:
            self.close_connection = True
            raise RequestError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                f"Request body must be {self.server.max_body_bytes} bytes or smaller.",
            )

        body = self.rfile.read(body_size)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RequestError(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body must be valid UTF-8 JSON.") from exc

        if not isinstance(payload, dict):
            raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_payload", "Request body must be a JSON object.")
        return payload

    def review_payload(self, payload: dict[str, Any]) -> dict[str, object]:
        source = require_text(payload, "source")
        response_format = validate_format(payload.get("format", "json"))
        max_findings = validate_max_findings(payload.get("maxFindings"))
        use_llm = optional_bool(payload.get("useLlm"), default=self.server.use_llm)

        if source == "diff":
            title = optional_text(payload, "title", "Submitted diff")
            raw_diff = require_text(payload, "diff")
            pr = parse_unified_diff(raw_diff, title=title, source="http:diff")
        elif source == "github":
            repo = require_text(payload, "repo")
            pr_ref = require_pr_ref(payload.get("pr"))
            pr = load_github_pr_from_api(
                pr_ref,
                repo,
                timeout=self.server.github_timeout,
                env=merged_env(self.server.env_file),
            )
        else:
            raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_source", "source must be 'diff' or 'github'.")

        review = review_pull_request(
            pr,
            engine=self.server.engine,
            options=ReviewOptions(use_llm=use_llm, ollama_config=self.ollama_config(use_llm)),
        )
        if response_format == "markdown":
            return {"ok": True, "markdown": render_markdown(review, max_findings=max_findings)}
        return {"ok": True, "review": review_to_dict(review, max_findings=max_findings)}

    def ollama_config(self, use_llm: bool) -> Optional[OllamaConfig]:
        if not use_llm:
            return None
        if self.server.ollama_config is not None:
            return self.server.ollama_config
        try:
            return OllamaConfig.from_mapping(merged_env(self.server.env_file))
        except ValueError as exc:
            raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_llm_config", str(exc)) from exc

    def send_json(self, status: HTTPStatus, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: HTTPStatus, code: str, message: str) -> None:
        self.send_json(status, {"ok": False, "error": {"code": code, "message": message}})


def require_text(payload: dict[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_field", f"{field} must be a non-empty string.")
    return value.strip()


def optional_text(payload: dict[str, Any], field: str, default: str) -> str:
    value = payload.get(field, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_field", f"{field} must be a string.")
    return value.strip() or default


def require_pr_ref(value: Any) -> str:
    if isinstance(value, bool):
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_field", "pr must be a non-empty string or integer.")
    if isinstance(value, int) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_field", "pr must be a non-empty string or integer.")


def validate_format(value: Any) -> str:
    if value not in {"json", "markdown"}:
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_format", "format must be 'json' or 'markdown'.")
    return value


def validate_max_findings(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_max_findings", "maxFindings must be a positive integer.")
    return min(value, MAX_FINDINGS_CAP)


def optional_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise RequestError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_field", "useLlm must be a boolean.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the PR review agent over HTTP.")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Host interface to bind. Default: {DEFAULT_HOST}.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to bind. Default: {DEFAULT_PORT}.")
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=DEFAULT_MAX_BODY_BYTES,
        help=f"Maximum POST body size. Default: {DEFAULT_MAX_BODY_BYTES}.",
    )
    parser.add_argument(
        "--github-timeout",
        type=float,
        default=DEFAULT_GITHUB_TIMEOUT,
        help=f"Timeout in seconds for each GitHub API call. Default: {DEFAULT_GITHUB_TIMEOUT}.",
    )
    parser.add_argument("--llm", action="store_true", help="Run Ollama LLM review by default for requests.")
    parser.add_argument("--env-file", default=".env", help="Environment file for Ollama settings. Default: .env.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        parser.error("--port must be between 0 and 65535")
    if args.max_body_bytes <= 0:
        parser.error("--max-body-bytes must be positive")
    if args.github_timeout <= 0:
        parser.error("--github-timeout must be positive")

    env_file = Path(args.env_file)
    try:
        ollama_config = OllamaConfig.from_mapping(merged_env(env_file)) if args.llm else None
    except ValueError as exc:
        parser.error(str(exc))

    server = ReviewHTTPServer(
        (args.host, args.port),
        ReviewRequestHandler,
        max_body_bytes=args.max_body_bytes,
        github_timeout=args.github_timeout,
        use_llm=args.llm,
        ollama_config=ollama_config,
        env_file=env_file,
    )
    host, port = server.server_address[:2]
    print(f"Serving pr-review-agent on http://{host}:{port}", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
