#!/usr/bin/env python3
"""Spec-only pull request review helpers for the GitHub webhook listener."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
DEFAULT_GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_PR_REVIEW_MARKER = "<!-- pr-review-agent:webhook-llm-review -->"


@dataclass(frozen=True)
class DiffLine:
    file_path: str
    old_line_no: Optional[int]
    new_line_no: Optional[int]
    text: str
    kind: str


@dataclass
class FilePatch:
    old_path: str
    new_path: str
    lines: list[DiffLine] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list, repr=False)
    is_new_file: bool = False
    is_deleted_file: bool = False

    @property
    def path(self) -> str:
        return self.new_path if self.new_path != "/dev/null" else self.old_path

    @property
    def added_lines(self) -> list[DiffLine]:
        return [line for line in self.lines if line.kind == "added"]

    @property
    def raw_patch(self) -> str:
        if not self.raw_lines:
            return ""
        return "\n".join(self.raw_lines).rstrip() + "\n"


@dataclass(frozen=True)
class PullRequest:
    title: str
    source: str
    raw_diff: str
    files: list[FilePatch]
    url: Optional[str] = None
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def changed_paths(self) -> set[str]:
        return {patch.path for patch in self.files if patch.path}


@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: str
    title: str
    file_path: str
    line: Optional[int]
    message: str
    suggestion: str
    confidence: str = "medium"

    @property
    def location(self) -> str:
        if self.line is None:
            return self.file_path
        return f"{self.file_path}:{self.line}"


@dataclass(frozen=True)
class Review:
    pr: PullRequest
    findings: list[Finding]
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def counts_by_severity(self) -> dict[str, int]:
        counts = {severity: 0 for severity in SEVERITY_ORDER}
        for finding in self.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return {severity: count for severity, count in counts.items() if count}


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub REST API request fails."""


@dataclass(frozen=True)
class ReviewOptions:
    use_llm: bool = True
    use_rules: bool = False
    ollama_config: Optional["OllamaConfig"] = None


@dataclass(frozen=True)
class DiffChunk:
    index: int
    total: int
    files: list[FilePatch]
    raw_diff: str
    estimated_tokens: int


@dataclass(frozen=True)
class OllamaConfig:
    base_url: str = "http://localhost:11434"
    model: str = "llama3.2"
    request_timeout_seconds: float = 180.0
    keep_alive: str = "15m"
    max_prompt_tokens: int = 28000
    max_files_per_call: int = 12
    max_findings_per_call: int = 20
    think_level: str = "medium"
    temperature: float = 0.1
    top_p: float = 0.9
    num_ctx: int = 32768
    max_concurrency: int = 1
    retry_attempts: int = 2

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "OllamaConfig":
        return cls(
            base_url=text_env(values, "OLLAMA_BASE_URL", cls.base_url).rstrip("/"),
            model=text_env(values, "OLLAMA_MODEL", cls.model),
            request_timeout_seconds=float_env(
                values,
                "OLLAMA_REQUEST_TIMEOUT_SECONDS",
                cls.request_timeout_seconds,
                minimum=0.1,
            ),
            keep_alive=text_env(values, "OLLAMA_KEEP_ALIVE", cls.keep_alive),
            max_prompt_tokens=int_env(values, "OLLAMA_MAX_PROMPT_TOKENS", cls.max_prompt_tokens, minimum=1000),
            max_files_per_call=int_env(values, "OLLAMA_MAX_FILES_PER_CALL", cls.max_files_per_call, minimum=1),
            max_findings_per_call=int_env(
                values,
                "OLLAMA_MAX_FINDINGS_PER_CALL",
                cls.max_findings_per_call,
                minimum=1,
            ),
            think_level=text_env(values, "OLLAMA_THINK_LEVEL", cls.think_level),
            temperature=float_env(values, "OLLAMA_TEMPERATURE", cls.temperature, minimum=0.0),
            top_p=float_env(values, "OLLAMA_TOP_P", cls.top_p, minimum=0.0),
            num_ctx=int_env(values, "OLLAMA_NUM_CTX", cls.num_ctx, minimum=1024),
            max_concurrency=int_env(values, "OLLAMA_MAX_CONCURRENCY", cls.max_concurrency, minimum=1),
            retry_attempts=int_env(values, "OLLAMA_RETRY_ATTEMPTS", cls.retry_attempts, minimum=0),
        )


def parse_unified_diff(
    raw_diff: str,
    *,
    title: str,
    source: str,
    url: Optional[str] = None,
    metadata: Optional[dict[str, object]] = None,
) -> PullRequest:
    files: list[FilePatch] = []
    current: Optional[FilePatch] = None
    old_line: Optional[int] = None
    new_line: Optional[int] = None
    in_hunk = False
    hunk_re = re.compile(r"@@ -(?P<old>\d+)(?:,\d+)? \+(?P<new>\d+)(?:,\d+)? @@")

    for raw_line in raw_diff.splitlines():
        if raw_line.startswith("diff --git "):
            parts = raw_line.split()
            old_path = strip_diff_prefix(parts[2]) if len(parts) >= 4 else ""
            new_path = strip_diff_prefix(parts[3]) if len(parts) >= 4 else ""
            current = FilePatch(old_path=old_path, new_path=new_path)
            current.raw_lines.append(raw_line)
            files.append(current)
            old_line = None
            new_line = None
            in_hunk = False
            continue

        if current is None:
            continue

        current.raw_lines.append(raw_line)

        if raw_line.startswith("new file mode"):
            current.is_new_file = True
            continue
        if raw_line.startswith("deleted file mode"):
            current.is_deleted_file = True
            continue
        if raw_line.startswith("--- "):
            current.old_path = strip_diff_prefix(raw_line[4:].strip())
            continue
        if raw_line.startswith("+++ "):
            current.new_path = strip_diff_prefix(raw_line[4:].strip())
            continue

        hunk_match = hunk_re.match(raw_line)
        if hunk_match:
            old_line = int(hunk_match.group("old"))
            new_line = int(hunk_match.group("new"))
            in_hunk = True
            continue

        if not in_hunk or old_line is None or new_line is None:
            continue
        if raw_line.startswith("\\ No newline at end of file"):
            continue

        prefix = raw_line[:1]
        text = raw_line[1:] if prefix in {" ", "+", "-"} else raw_line
        if prefix == "+":
            current.lines.append(DiffLine(current.path, None, new_line, text, "added"))
            new_line += 1
        elif prefix == "-":
            current.lines.append(DiffLine(current.path, old_line, None, text, "removed"))
            old_line += 1
        else:
            current.lines.append(DiffLine(current.path, old_line, new_line, text, "context"))
            old_line += 1
            new_line += 1

    return PullRequest(title=title, source=source, raw_diff=raw_diff, files=files, url=url, metadata=metadata or {})


def strip_diff_prefix(path: str) -> str:
    if path == "/dev/null":
        return path
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


def review_pull_request(pr: PullRequest, *, options: Optional[ReviewOptions] = None) -> Review:
    review_options = options or ReviewOptions()
    warnings: list[str] = []
    findings: list[Finding] = []
    metadata: dict[str, object] = {}

    if review_options.use_rules:
        warnings.append("Deterministic rules are not supported by the spec-only webhook reviewer.")

    if review_options.use_llm:
        config = review_options.ollama_config or OllamaConfig.from_mapping(os.environ)
        llm_findings, llm_warnings, llm_metadata = review_with_ollama(pr, config)
        findings.extend(llm_findings)
        warnings.extend(llm_warnings)
        metadata["llm"] = llm_metadata
    else:
        metadata["llm"] = {"enabled": False}
        warnings.append("LLM review was disabled.")

    return Review(
        pr=pr,
        findings=sort_findings(dedupe_findings(findings)),
        warnings=dedupe_warnings(warnings),
        metadata=metadata,
    )


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    return sorted(
        findings,
        key=lambda finding: (
            SEVERITY_ORDER.get(finding.severity, 99),
            finding.file_path,
            finding.line if finding.line is not None else 0,
            finding.title,
        ),
    )


def dedupe_findings(findings: Iterable[Finding]) -> list[Finding]:
    seen: set[tuple[str, str, Optional[int], str]] = set()
    unique: list[Finding] = []
    for finding in findings:
        key = (finding.rule_id, finding.file_path, finding.line, finding.title)
        if key in seen:
            continue
        seen.add(key)
        unique.append(finding)
    return unique


def dedupe_warnings(warnings: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for warning in warnings:
        normalized = warning.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


def load_github_pr_from_api(
    pr_ref: str,
    repo: Optional[str],
    *,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> PullRequest:
    values = dict(os.environ if env is None else env)
    token = github_api_token(values)
    base_url = github_api_base_url(values)
    resolved_repo = repo.strip() if isinstance(repo, str) and repo.strip() else parse_github_repo(pr_ref)
    if not resolved_repo:
        raise ValueError("repo is required when the PR reference is not a GitHub pull request URL.")

    pull_number = parse_github_pr_number(pr_ref) or str(pr_ref).strip()
    repo_path = github_repo_api_path(resolved_repo)
    pull_path = quote(pull_number, safe="")
    pull_url = github_api_url(base_url, f"/repos/{repo_path}/pulls/{pull_path}")

    metadata_payload = github_api_get_json(pull_url, token=token, timeout=timeout)
    metadata = github_pull_metadata_from_api(metadata_payload)
    number = text_value(metadata.get("number")) or pull_number
    url = text_value(metadata.get("url")) or None

    files = load_github_pr_files_from_api(resolved_repo, number, timeout=timeout, env=values)
    metadata["files"] = files
    metadata["repo"] = resolved_repo

    raw_diff = ""
    try:
        raw_diff = github_api_get_text(pull_url, token=token, timeout=timeout, accept="application/vnd.github.diff")
    except GitHubAPIError as exc:
        metadata["rawDiffError"] = str(exc)
    if not raw_diff.lstrip().startswith("diff --git "):
        raw_diff = synthesize_github_files_diff(files)

    title = text_value(metadata.get("title")) or f"PR {number}"
    return parse_unified_diff(
        raw_diff,
        title=title,
        source=f"github:{resolved_repo}#{number}",
        url=url,
        metadata=metadata,
    )


def load_github_pr_files_from_api(
    repo: str,
    pull_number: str,
    *,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> list[dict[str, object]]:
    values = dict(os.environ if env is None else env)
    token = github_api_token(values)
    base_url = github_api_base_url(values)
    repo_path = github_repo_api_path(repo)
    pull_path = quote(str(pull_number), safe="")
    url: Optional[str] = github_api_url(base_url, f"/repos/{repo_path}/pulls/{pull_path}/files?per_page=100")

    files: list[dict[str, object]] = []
    while url:
        payload, headers = github_api_get_json_with_headers(url, token=token, timeout=timeout)
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise GitHubAPIError("GitHub API returned invalid PR file data.")
        files.extend(dict(item) for item in payload)
        url = github_next_link(headers.get("Link", ""))
    return files


def list_github_pr_reviews_from_api(
    repo: str,
    pull_number: str,
    *,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> list[dict[str, object]]:
    values = dict(os.environ if env is None else env)
    token = github_api_token(values)
    base_url = github_api_base_url(values)
    repo_path = github_repo_api_path(repo)
    pull_path = quote(str(pull_number), safe="")
    url: Optional[str] = github_api_url(base_url, f"/repos/{repo_path}/pulls/{pull_path}/reviews?per_page=100")

    reviews: list[dict[str, object]] = []
    while url:
        payload, headers = github_api_get_json_with_headers(url, token=token, timeout=timeout)
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise GitHubAPIError("GitHub API returned invalid PR review data.")
        reviews.extend(dict(item) for item in payload)
        url = github_next_link(headers.get("Link", ""))
    return reviews


def upsert_github_pr_review_from_api(
    repo: str,
    pull_number: str,
    *,
    commit_id: str,
    body: str,
    marker: str = GITHUB_PR_REVIEW_MARKER,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, object]:
    reviews = list_github_pr_reviews_from_api(repo, pull_number, timeout=timeout, env=env)
    existing_review = latest_marked_github_pr_review(reviews, marker=marker)
    if existing_review is not None:
        review_id = existing_review.get("id")
        if review_id is None:
            raise GitHubAPIError("GitHub API returned a marked PR review without an id.")
        return update_github_pr_review_body_from_api(
            repo,
            pull_number,
            review_id,
            body=body,
            timeout=timeout,
            env=env,
        )

    return create_github_pr_review_from_api(
        repo,
        pull_number,
        commit_id=commit_id,
        body=body,
        timeout=timeout,
        env=env,
    )


def latest_marked_github_pr_review(
    reviews: Sequence[Mapping[str, object]],
    *,
    marker: str = GITHUB_PR_REVIEW_MARKER,
) -> Optional[Mapping[str, object]]:
    marked: Optional[Mapping[str, object]] = None
    for review in reviews:
        body = review.get("body")
        if isinstance(body, str) and marker in body:
            marked = review
    return marked


def create_github_pr_review_from_api(
    repo: str,
    pull_number: str,
    *,
    commit_id: str,
    body: str,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, object]:
    values = dict(os.environ if env is None else env)
    token = github_api_token(values)
    base_url = github_api_base_url(values)
    repo_path = github_repo_api_path(repo)
    pull_path = quote(str(pull_number), safe="")
    url = github_api_url(base_url, f"/repos/{repo_path}/pulls/{pull_path}/reviews")
    payload = github_api_send_json(
        url,
        method="POST",
        payload={"body": body, "commit_id": commit_id, "event": "COMMENT"},
        token=token,
        timeout=timeout,
    )
    if not isinstance(payload, dict):
        raise GitHubAPIError("GitHub API returned invalid PR review data.")
    return dict(payload)


def update_github_pr_review_body_from_api(
    repo: str,
    pull_number: str,
    review_id: object,
    *,
    body: str,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, object]:
    values = dict(os.environ if env is None else env)
    token = github_api_token(values)
    base_url = github_api_base_url(values)
    repo_path = github_repo_api_path(repo)
    pull_path = quote(str(pull_number), safe="")
    review_path = quote(str(review_id), safe="")
    url = github_api_url(base_url, f"/repos/{repo_path}/pulls/{pull_path}/reviews/{review_path}")
    payload = github_api_send_json(
        url,
        method="PUT",
        payload={"body": body},
        token=token,
        timeout=timeout,
    )
    if not isinstance(payload, dict):
        raise GitHubAPIError("GitHub API returned invalid PR review data.")
    return dict(payload)


def build_github_pr_review_body(
    markdown: str,
    *,
    metadata: Optional[Mapping[str, object]] = None,
    provenance: Optional[Mapping[str, object]] = None,
    marker: str = GITHUB_PR_REVIEW_MARKER,
) -> str:
    rendered_markdown = markdown if markdown.endswith("\n") else markdown + "\n"
    metadata_json = json.dumps(dict(metadata or {}), sort_keys=True, separators=(",", ":"))
    provenance_markdown = render_github_pr_review_provenance(provenance)
    return f"{marker}\n<!-- pr-review-agent:metadata {metadata_json} -->\n\n{provenance_markdown}{rendered_markdown}"


def render_github_pr_review_provenance(provenance: Optional[Mapping[str, object]]) -> str:
    if not provenance:
        return ""
    lines = [
        "## Review provenance",
        f"- Model: `{provenance_display_value(provenance.get('model'))}`",
        f"- Provider: `{provenance_display_value(provenance.get('provider'))}`",
        f"- PR head SHA: `{provenance_display_value(provenance.get('headSha'))}`",
        f"- Files changed: `{provenance_display_value(provenance.get('filesChanged'))}`",
        f"- LLM chunks: `{provenance_display_value(provenance.get('llmChunks'))}`",
        f"- Estimated prompt tokens: `{provenance_display_value(provenance.get('estimatedPromptTokens'))}`",
        f"- LLM diff SHA-256: `{provenance_display_value(provenance.get('llmDiffSha256'))}`",
    ]
    return "\n".join(lines).rstrip() + "\n\n"


def provenance_display_value(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "unknown"


LLM_REVIEW_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string"},
                    "title": {"type": "string"},
                    "filePath": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "message": {"type": "string"},
                    "suggestion": {"type": "string"},
                    "confidence": {"type": "string"},
                },
                "required": ["severity", "title", "filePath", "message", "suggestion", "confidence"],
            },
        }
    },
    "required": ["findings"],
}


class OllamaClient:
    def __init__(self, config: OllamaConfig) -> None:
        self.config = config

    def review_chunk(self, pr: PullRequest, chunk: DiffChunk) -> list[Finding]:
        payload = {
            "model": self.config.model,
            "stream": False,
            "format": LLM_REVIEW_SCHEMA,
            "keep_alive": self.config.keep_alive,
            "think": self.config.think_level,
            "options": {
                "temperature": self.config.temperature,
                "top_p": self.config.top_p,
                "num_ctx": self.config.num_ctx,
            },
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a senior software engineer reviewing a pull request. "
                        "Report only concrete bugs, security risks, reliability issues, API contract breaks, "
                        "migration risks, and missing tests. Do not report style-only issues. Return JSON only."
                    ),
                },
                {"role": "user", "content": render_llm_prompt(pr, chunk, self.config)},
            ],
        }
        response = self.post_json(f"{self.config.base_url}/api/chat", payload)
        return normalize_llm_findings(json.loads(extract_ollama_content(response)), pr)

    def post_json(self, url: str, payload: Mapping[str, object]) -> object:
        body = json.dumps(dict(payload)).encode("utf-8")
        request = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        last_error: Optional[Exception] = None
        for attempt in range(self.config.retry_attempts + 1):
            try:
                with urlopen(request, timeout=self.config.request_timeout_seconds) as response:
                    return json.loads(response.read().decode("utf-8"))
            except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.config.retry_attempts:
                    time.sleep(min(2.0, 0.25 * (attempt + 1)))
        assert last_error is not None
        raise last_error


def review_with_ollama(
    pr: PullRequest,
    config: OllamaConfig,
    *,
    client: Optional[OllamaClient] = None,
) -> tuple[list[Finding], list[str], dict[str, object]]:
    chunks, warnings = build_llm_chunks(pr, config)
    chunk_hashes = [sha256_text(chunk.raw_diff) for chunk in chunks]
    metadata: dict[str, object] = {
        "enabled": True,
        "provider": "ollama",
        "model": config.model,
        "chunks": len(chunks),
        "estimatedPromptTokens": sum(chunk.estimated_tokens for chunk in chunks),
        "llmDiffSha256": sha256_text("".join(chunk.raw_diff for chunk in chunks)),
        "llmChunkSha256": chunk_hashes,
        "findings": 0,
        "warnings": len(warnings),
    }
    if not chunks:
        return [], warnings, metadata

    ollama_client = client or OllamaClient(config)
    findings: list[Finding] = []

    def review_one(chunk: DiffChunk) -> tuple[list[Finding], Optional[str]]:
        try:
            return ollama_client.review_chunk(pr, chunk), None
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            return [], f"Ollama review failed for chunk {chunk.index}/{chunk.total}: {exc}"

    max_workers = min(config.max_concurrency, len(chunks))
    if max_workers <= 1:
        for chunk in chunks:
            chunk_findings, warning = review_one(chunk)
            findings.extend(chunk_findings)
            if warning:
                warnings.append(warning)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(review_one, chunk) for chunk in chunks]
            for future in concurrent.futures.as_completed(futures):
                chunk_findings, warning = future.result()
                findings.extend(chunk_findings)
                if warning:
                    warnings.append(warning)

    metadata["findings"] = len(findings)
    metadata["warnings"] = len(warnings)
    return findings, warnings, metadata


def build_llm_chunks(pr: PullRequest, config: OllamaConfig) -> tuple[list[DiffChunk], list[str]]:
    warnings: list[str] = []
    prompt_overhead = estimate_tokens(render_pr_summary(pr)) + 1000
    max_chunk_tokens = max(1, config.max_prompt_tokens - prompt_overhead)
    chunks: list[list[FilePatch]] = []
    current: list[FilePatch] = []
    current_tokens = 0

    for patch in pr.files:
        patch_text = patch.raw_patch or synthesize_minimal_patch(patch)
        patch_tokens = estimate_tokens(patch_text)
        if patch_tokens > max_chunk_tokens:
            warnings.append(f"{patch.path} exceeds the configured LLM prompt budget and was sent as one file chunk.")

        should_flush = bool(current) and (
            len(current) >= config.max_files_per_call or current_tokens + patch_tokens > max_chunk_tokens
        )
        if should_flush:
            chunks.append(current)
            current = []
            current_tokens = 0

        current.append(patch)
        current_tokens += patch_tokens

    if current:
        chunks.append(current)

    total = len(chunks)
    return [make_diff_chunk(index, total, files) for index, files in enumerate(chunks, start=1)], warnings


def make_diff_chunk(index: int, total: int, files: list[FilePatch]) -> DiffChunk:
    raw_diff = "\n".join((patch.raw_patch or synthesize_minimal_patch(patch)).rstrip() for patch in files).rstrip() + "\n"
    return DiffChunk(index=index, total=total, files=files, raw_diff=raw_diff, estimated_tokens=estimate_tokens(raw_diff))


def synthesize_minimal_patch(patch: FilePatch) -> str:
    old_path = diff_header_path(patch.old_path, "a")
    new_path = diff_header_path(patch.new_path, "b")
    return f"diff --git {old_path} {new_path}\n--- {old_path}\n+++ {new_path}\n"


def render_llm_prompt(pr: PullRequest, chunk: DiffChunk, config: OllamaConfig) -> str:
    return (
        f"{render_pr_summary(pr)}\n"
        f"Review chunk {chunk.index} of {chunk.total}.\n"
        f"Files in this chunk: {', '.join(patch.path for patch in chunk.files)}\n"
        f"Return at most {config.max_findings_per_call} findings.\n\n"
        "Each finding must point to a changed file and, when possible, a new-line number from the diff. "
        "Use severity critical, high, medium, or low. Use confidence high, medium, or low. "
        "Return this exact JSON shape: {\"findings\":[{\"severity\":\"high\",\"title\":\"...\","
        "\"filePath\":\"path\",\"line\":123,\"message\":\"...\",\"suggestion\":\"...\","
        "\"confidence\":\"high\"}]}.\n\n"
        "Unified diff:\n"
        "```diff\n"
        f"{chunk.raw_diff}"
        "```"
    )


def render_pr_summary(pr: PullRequest) -> str:
    source = pr.url or pr.source
    return (
        f"PR title: {pr.title}\n"
        f"Source: {source}\n"
        f"Files changed: {len(pr.files)}\n"
        f"All changed paths: {', '.join(sorted(pr.changed_paths))}"
    )


def normalize_llm_findings(payload: object, pr: PullRequest) -> list[Finding]:
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        raise ValueError("LLM response must be a JSON object with a findings array.")

    changed_paths = pr.changed_paths
    findings: list[Finding] = []
    for item in payload["findings"]:
        if not isinstance(item, dict):
            continue
        file_path = text_value(item.get("filePath") or item.get("file_path") or item.get("path"))
        if file_path not in changed_paths:
            continue
        title = text_value(item.get("title"))
        message = text_value(item.get("message") or item.get("explanation"))
        suggestion = text_value(item.get("suggestion") or item.get("recommendation"))
        if not title or not message or not suggestion:
            continue
        findings.append(
            Finding(
                rule_id="llm.code-review",
                severity=normalize_severity(text_value(item.get("severity"))),
                title=title,
                file_path=file_path,
                line=optional_positive_int(item.get("line")),
                message=message,
                suggestion=suggestion,
                confidence=normalize_confidence(text_value(item.get("confidence"))),
            )
        )
    return findings


def render_markdown(review: Review, *, max_findings: Optional[int] = None) -> str:
    pr = review.pr
    lines = [f"# Code Review: {pr.title}", ""]
    lines.append(f"Source: {pr.url or pr.source}")
    lines.append(f"Files changed: {len(pr.files)}")
    if review.counts_by_severity:
        counts = ", ".join(f"{severity}: {count}" for severity, count in review.counts_by_severity.items())
        lines.append(f"Findings: {counts}")
    else:
        lines.append("Findings: none")

    if review.warnings:
        lines.extend(["", "## Warnings"])
        lines.extend(f"- {warning}" for warning in review.warnings)

    lines.extend(["", "## Findings"])
    findings = review.findings[:max_findings] if max_findings else review.findings
    if not findings:
        lines.extend(["", "No LLM findings were returned."])
        return "\n".join(lines).rstrip() + "\n"

    for index, finding in enumerate(findings, start=1):
        lines.extend(
            [
                "",
                f"{index}. **[{finding.severity.upper()}] {finding.title}**",
                f"   Location: `{finding.location}`",
                f"   Source: `{finding.rule_id}`; confidence: `{finding.confidence}`",
                f"   Issue: {finding.message}",
                f"   Recommendation: {finding.suggestion}",
            ]
        )

    if max_findings and len(review.findings) > max_findings:
        lines.extend(["", f"_Only showing {max_findings} of {len(review.findings)} findings._"])

    return "\n".join(lines).rstrip() + "\n"


def github_api_token(values: Mapping[str, str]) -> str:
    token = text_value(values.get("GH_TOKEN")) or text_value(values.get("GITHUB_TOKEN"))
    if not token:
        raise GitHubAPIError("GH_TOKEN or GITHUB_TOKEN is required for GitHub API access.")
    return token


def github_api_base_url(values: Mapping[str, str]) -> str:
    return text_value(values.get("GITHUB_API_BASE_URL")) or DEFAULT_GITHUB_API_BASE_URL


def github_api_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def github_repo_api_path(repo: str) -> str:
    owner, separator, name = repo.strip().partition("/")
    if not separator or not owner or not name:
        raise ValueError("repo must be in owner/repo format.")
    return f"{quote(owner, safe='')}/{quote(name, safe='')}"


def github_api_get_json(url: str, *, token: str, timeout: Optional[float] = None) -> object:
    payload, _headers = github_api_get_json_with_headers(url, token=token, timeout=timeout)
    return payload


def github_api_get_json_with_headers(
    url: str,
    *,
    token: str,
    timeout: Optional[float] = None,
) -> tuple[object, object]:
    request = Request(url, headers=github_api_headers(token), method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8")), response.headers
    except HTTPError as exc:
        raise GitHubAPIError(github_http_error_message(exc)) from exc
    except json.JSONDecodeError as exc:
        raise GitHubAPIError("GitHub API returned invalid JSON.") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise GitHubAPIError(f"GitHub API request failed: {exc}") from exc


def github_api_get_text(
    url: str,
    *,
    token: str,
    timeout: Optional[float] = None,
    accept: str,
) -> str:
    request = Request(url, headers=github_api_headers(token, accept=accept), method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise GitHubAPIError(github_http_error_message(exc)) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise GitHubAPIError(f"GitHub API request failed: {exc}") from exc


def github_api_send_json(
    url: str,
    *,
    method: str,
    payload: Mapping[str, object],
    token: str,
    timeout: Optional[float] = None,
) -> object:
    body = json.dumps(dict(payload)).encode("utf-8")
    headers = github_api_headers(token)
    headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            response_body = response.read().decode("utf-8")
            return json.loads(response_body)
    except HTTPError as exc:
        raise GitHubAPIError(github_http_error_message(exc)) from exc
    except json.JSONDecodeError as exc:
        raise GitHubAPIError("GitHub API returned invalid JSON.") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise GitHubAPIError(f"GitHub API request failed: {exc}") from exc


def github_api_headers(token: str, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": "pr-review-agent",
    }


def github_http_error_message(exc: HTTPError) -> str:
    status = f"{exc.code} {getattr(exc, 'reason', '')}".strip()
    message = github_error_body_message(exc)
    if message:
        return f"GitHub API request failed ({status}): {message}"
    return f"GitHub API request failed ({status})."


def github_error_body_message(exc: HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    finally:
        try:
            exc.close()
        except OSError:
            pass
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body.strip()
    if isinstance(payload, dict):
        return text_value(payload.get("message")) or body.strip()
    return body.strip()


def github_next_link(link_header: str) -> Optional[str]:
    for part in link_header.split(","):
        pieces = [piece.strip() for piece in part.split(";")]
        if len(pieces) < 2:
            continue
        url_part = pieces[0]
        if not url_part.startswith("<") or not url_part.endswith(">"):
            continue
        if any(piece == 'rel="next"' for piece in pieces[1:]):
            return url_part[1:-1]
    return None


def github_pull_metadata_from_api(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise GitHubAPIError("GitHub API returned invalid PR metadata.")

    metadata: dict[str, object] = {}
    if payload.get("number") is not None:
        metadata["number"] = payload.get("number")
    if payload.get("title") is not None:
        metadata["title"] = payload.get("title")
    if payload.get("html_url") is not None:
        metadata["url"] = payload.get("html_url")
    elif payload.get("url") is not None:
        metadata["url"] = payload.get("url")

    user = payload.get("user")
    if isinstance(user, dict):
        login = text_value(user.get("login"))
        if login:
            metadata["author"] = {"login": login}

    base = payload.get("base")
    if isinstance(base, dict):
        base_ref = text_value(base.get("ref"))
        if base_ref:
            metadata["baseRefName"] = base_ref

    head = payload.get("head")
    if isinstance(head, dict):
        head_ref = text_value(head.get("ref"))
        head_sha = text_value(head.get("sha"))
        if head_ref:
            metadata["headRefName"] = head_ref
        if head_sha:
            metadata["headSha"] = head_sha

    return metadata


def synthesize_github_files_diff(files: Sequence[Mapping[str, object]]) -> str:
    blocks: list[str] = []
    for file_info in files:
        filename = text_value(file_info.get("filename"))
        if not filename:
            continue

        status = text_value(file_info.get("status")) or "modified"
        previous_filename = text_value(file_info.get("previous_filename")) or filename
        old_path = "/dev/null" if status == "added" else previous_filename
        new_path = "/dev/null" if status == "removed" else filename

        lines = [f"diff --git a/{previous_filename} b/{filename}"]
        if status == "added":
            lines.append("new file mode 100644")
        elif status == "removed":
            lines.append("deleted file mode 100644")
        elif status == "renamed":
            lines.append(f"rename from {previous_filename}")
            lines.append(f"rename to {filename}")

        lines.append(f"--- {diff_header_path(old_path, 'a')}")
        lines.append(f"+++ {diff_header_path(new_path, 'b')}")

        patch = file_info.get("patch")
        if isinstance(patch, str) and patch.strip():
            lines.extend(patch.rstrip().splitlines())
        blocks.append("\n".join(lines).rstrip())

    return "\n\n".join(blocks).rstrip() + ("\n" if blocks else "")


def diff_header_path(path: str, prefix: str) -> str:
    if path == "/dev/null":
        return path
    return f"{prefix}/{path}"


def parse_github_repo(value: str) -> Optional[str]:
    parsed = urlsplit(value)
    if parsed.netloc not in {"github.com", "www.github.com"}:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 4 and parts[2] == "pull":
        return f"{parts[0]}/{parts[1]}"
    return None


def parse_github_pr_number(value: str) -> Optional[str]:
    parsed = urlsplit(value)
    if parsed.netloc not in {"github.com", "www.github.com"}:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 4 and parts[2] == "pull" and parts[3].isdigit():
        return parts[3]
    return None


def extract_ollama_content(response: object) -> str:
    if not isinstance(response, dict):
        raise ValueError("Ollama response was not a JSON object.")
    message = response.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    if isinstance(response.get("response"), str):
        return response["response"]
    raise ValueError("Ollama response did not include message.content.")


def normalize_severity(value: str) -> str:
    normalized = value.lower()
    return normalized if normalized in SEVERITY_ORDER else "medium"


def normalize_confidence(value: str) -> str:
    normalized = value.lower()
    return normalized if normalized in {"low", "medium", "high"} else "medium"


def optional_positive_int(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_value(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ""


def text_env(values: Mapping[str, str], key: str, default: str) -> str:
    value = values.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else default


def int_env(values: Mapping[str, str], key: str, default: int, *, minimum: int) -> int:
    value = values.get(key)
    if value is None or value == "":
        return default
    parsed = int(value)
    if parsed < minimum:
        raise ValueError(f"{key} must be >= {minimum}")
    return parsed


def float_env(values: Mapping[str, str], key: str, default: float, *, minimum: float) -> float:
    value = values.get(key)
    if value is None or value == "":
        return default
    parsed = float(value)
    if parsed < minimum:
        raise ValueError(f"{key} must be >= {minimum}")
    return parsed
