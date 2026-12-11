from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple
from urllib.parse import quote, urlparse

import httpx
from pydantic import BaseModel, Field

DEFAULT_PYBIM_REPO = "GeekOfProgramming/pyBIM"
DEFAULT_PYBIM_REF = "development/pybim-content-v1"

DEFAULT_PYBIM_SOURCE_PATHS: Tuple[str, ...] = (
    "lib/translations/en/about.json",
    "lib/translations/it/about.json",
    "lib/translations/de/about.json",
    "lib/data/servicesPageData.js",
    "lib/data/home.json",
    "lib/translations/en/contact.json",
    "lib/seo.js",
)

ALLOWED_GITHUB_API_HOSTS = frozenset({"api.github.com"})
MAX_GITHUB_RESPONSE_BYTES = 2_000_000
DEFAULT_GITHUB_TIMEOUT_SECONDS = 15.0

RetrievalStatus = Literal[
    "ok",
    "not_modified",
    "not_found",
    "parse_error",
    "http_error",
    "network_error",
    "size_limit_exceeded",
    "unsafe_content",
]


class GitHubSourceConfig(BaseModel):
    repo: str = DEFAULT_PYBIM_REPO
    requested_ref: str = DEFAULT_PYBIM_REF
    source_paths: List[str] = Field(default_factory=lambda: list(DEFAULT_PYBIM_SOURCE_PATHS))
    timeout_seconds: float = DEFAULT_GITHUB_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_GITHUB_RESPONSE_BYTES


class GitHubFileArtifact(BaseModel):
    repo: str
    requested_ref: str
    resolved_commit_sha: str
    source_path: str
    blob_sha: Optional[str] = None
    content_sha256: Optional[str] = None
    etag: Optional[str] = None
    retrieved_at: str
    retrieval_status: RetrievalStatus
    raw_size_bytes: int = 0
    parsed_data: Optional[Any] = None
    error_message: Optional[str] = None


class GitHubSyncResult(BaseModel):
    repo: str
    requested_ref: str
    resolved_commit_sha: Optional[str] = None
    retrieved_at: str
    status: Literal["complete", "partial", "unavailable", "ref_not_found"]
    artifacts: Dict[str, GitHubFileArtifact] = Field(default_factory=dict)
    source_fingerprint: Optional[str] = None
    errors: List[str] = Field(default_factory=list)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


_UNSAFE_JS_PATTERNS = re.compile(
    r"\b(?:eval\s*\(|(?:new\s+)?Function\s*\(|require\s*\(|import\s*\(|child_process|process\.env|__proto__|constructor\b)"
)


def _strip_js_comments_outside_strings(src: str) -> str:
    """Remove // and /* */ comments while preserving string literals intact."""
    out: List[str] = []
    i = 0
    n = len(src)
    in_str: Optional[str] = None
    while i < n:
        ch = src[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _convert_js_literal_to_json(
    literal: str,
    *,
    scalar_constants: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Convert a static JS object/array literal (no code execution) into valid JSON:
    - Rejects template-literal interpolation (${...}) inside data literals.
    - Single-quoted strings -> double-quoted JSON strings.
    - Unquoted identifier keys -> double-quoted JSON keys.
    - Resolves known static scalar constants (e.g. DOMAIN_COM) and represents
      external static dotted identifiers (e.g. executionArchitecture.en) as
      explicit {"$ref": "..."} markers without executing any code.
    - Trailing commas before } or ] removed.
    """
    if "${" in literal:
        raise ValueError("Retrieved JavaScript data literal contains prohibited template interpolation.")

    scalar_constants = scalar_constants or {}
    # 1. Normalize single-quoted strings to double-quoted strings safely
    out: List[str] = []
    i = 0
    n = len(literal)
    while i < n:
        ch = literal[i]
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c2 = literal[i]
                out.append(c2)
                if c2 == "\\" and i + 1 < n:
                    out.append(literal[i + 1])
                    i += 2
                    continue
                if c2 == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            out.append('"')
            i += 1
            while i < n:
                c2 = literal[i]
                if c2 == "\\" and i + 1 < n:
                    nxt = literal[i + 1]
                    if nxt == "'":
                        out.append("'")
                    elif nxt == '"':
                        out.append('\\"')
                    else:
                        out.append("\\" + nxt)
                    i += 2
                    continue
                if c2 == '"':
                    out.append('\\"')
                    i += 1
                    continue
                if c2 == "'":
                    out.append('"')
                    i += 1
                    break
                out.append(c2)
                i += 1
            continue
        out.append(ch)
        i += 1

    text = "".join(out)
    # 2. Quote unquoted object keys & resolve static identifier values outside double-quoted strings
    str_re = re.compile(r'"(?:\\.|[^"\\])*"')
    key_re = re.compile(r'(?<=[{,\n\r\t ])([A-Za-z_$][A-Za-z0-9_$-]*)\s*:')
    val_ref_re = re.compile(r'(?<=:\s)([A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*)(?=\s*[,}\]\n\r])')

    def _replace_val_ref(match: re.Match[str]) -> str:
        ident = match.group(1)
        if ident in ("true", "false", "null"):
            return ident
        if ident in scalar_constants:
            return json.dumps(scalar_constants[ident], ensure_ascii=False)
        return json.dumps({"$ref": ident}, ensure_ascii=False)

    quoted_parts: List[str] = []
    pos = 0
    for m in str_re.finditer(text):
        seg = text[pos : m.start()]
        seg = key_re.sub(r'"\1":', seg)
        seg = val_ref_re.sub(_replace_val_ref, seg)
        quoted_parts.append(seg)
        quoted_parts.append(m.group(0))
        pos = m.end()
    tail = key_re.sub(r'"\1":', text[pos:])
    tail = val_ref_re.sub(_replace_val_ref, tail)
    quoted_parts.append(tail)
    text = "".join(quoted_parts)

    # 3. Remove trailing commas before ] or }
    text = re.sub(r",\s*([}\]])", r"\1", text)
    return text


def _extract_balanced_literal(src: str, start_idx: int) -> Optional[str]:
    """Extract a balanced {...} or [...] literal starting at start_idx."""
    open_ch = src[start_idx]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_str: Optional[str] = None
    i = start_idx
    n = len(src)
    while i < n:
        ch = src[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return src[start_idx : i + 1]
        i += 1
    return None


def parse_js_data_safely(js_text: str) -> Dict[str, Any]:
    """
    Safely extract static exported JS scalar, object, and array constants WITHOUT executing JS.
    Rejects dynamic code constructs (eval, Function, require, import(), template interpolations
    inside extracted data literals).
    Returns dict mapping exported constant name -> parsed Python object.
    """
    cleaned = _strip_js_comments_outside_strings(js_text)
    if _UNSAFE_JS_PATTERNS.search(cleaned):
        raise ValueError("Retrieved JavaScript contains prohibited dynamic/executable constructs.")

    exports: Dict[str, Any] = {}
    scalar_constants: Dict[str, Any] = {}

    # 1. Extract static scalar constants (strings, numbers, booleans)
    scalar_re = re.compile(
        r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*"
        r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|-?\d+(?:\.\d+)?|true|false)\s*;"
    )
    for m in scalar_re.finditer(cleaned):
        name = m.group(1)
        raw_val = m.group(2)
        if "${" in raw_val:
            raise ValueError("Retrieved JavaScript scalar contains prohibited template interpolation.")
        try:
            val = json.loads(_convert_js_literal_to_json(raw_val))
            scalar_constants[name] = val
            exports[name] = val
        except Exception:
            continue

    # 2. Extract static object/array declarations
    decl_re = re.compile(
        r"(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*([{\[])"
    )
    for m in decl_re.finditer(cleaned):
        var_name = m.group(1)
        lit_start = m.start(2)
        raw_lit = _extract_balanced_literal(cleaned, lit_start)
        if not raw_lit:
            continue
        json_str = _convert_js_literal_to_json(raw_lit, scalar_constants=scalar_constants)
        try:
            exports[var_name] = json.loads(json_str)
        except Exception:
            continue

    # 3. Also support bare `export default { ... }`
    if not exports:
        m_def = re.search(r"export\s+default\s+([{\[])", cleaned)
        if m_def:
            raw_lit = _extract_balanced_literal(cleaned, m_def.start(1))
            if raw_lit:
                exports["default"] = json.loads(
                    _convert_js_literal_to_json(raw_lit, scalar_constants=scalar_constants)
                )

    if not exports:
        raise ValueError("No static structured JSON-compatible exports found in JavaScript source.")
    return exports


def _resolve_github_token_in_memory() -> Optional[str]:
    """
    Resolve authorized GitHub token strictly in memory without logging or persisting it.
    Checks GITHUB_TOKEN / GH_TOKEN first, then `gh auth token` if installed.
    """
    for env_var in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = (os.environ.get(env_var) or "").strip()
        if val:
            return val
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return None


class GitHubKnowledgeConnector:
    """
    Read-only GitHub API connector for pyBIM editorial source files.
    - Resolves requested_ref to ONE immutable commit SHA before fetching files.
    - Never silently substitutes main or another branch.
    - Never executes retrieved JS or modifies the repository.
    - Supports conditional requests (ETag) and cached blob reuse.
    """

    def __init__(
        self,
        config: Optional[GitHubSourceConfig] = None,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        token_resolver: Optional[Callable[[], Optional[str]]] = None,
    ):
        self.config = config or GitHubSourceConfig()
        self._transport = transport
        self._token_resolver = token_resolver or _resolve_github_token_in_memory

    def _build_headers(self, *, etag: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "SalesAI-KnowledgeSync/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        tok = self._token_resolver() if self._token_resolver else None
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if etag:
            headers["If-None-Match"] = etag
        return headers

    def _make_client(self) -> httpx.Client:
        kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.config.timeout_seconds, connect=10.0),
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    @staticmethod
    def _validate_api_url(url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_GITHUB_API_HOSTS:
            raise ValueError(f"Disallowed GitHub API URL: '{url}'")

    def resolve_immutable_commit(self, client: httpx.Client) -> Tuple[Optional[str], Optional[str]]:
        """
        Resolve self.config.requested_ref strictly to an immutable 40-char commit SHA.
        Never falls back to main or any other ref.
        Returns (commit_sha, error_message).
        """
        ref_enc = quote(self.config.requested_ref, safe="")
        url = f"https://api.github.com/repos/{self.config.repo}/commits/{ref_enc}"
        self._validate_api_url(url)
        try:
            resp = client.get(url, headers=self._build_headers())
        except Exception as exc:
            return None, f"Network error resolving ref '{self.config.requested_ref}': {type(exc).__name__}"

        if resp.status_code == 404:
            return None, f"Requested ref '{self.config.requested_ref}' not found in '{self.config.repo}' (no fallback permitted)."
        if resp.status_code != 200:
            return None, f"GitHub API HTTP {resp.status_code} resolving ref '{self.config.requested_ref}'."
        if len(resp.content) > self.config.max_response_bytes:
            return None, "Commit resolution response exceeded size limit."

        try:
            data = resp.json()
            sha = str(data.get("sha") or "").strip()
        except Exception:
            return None, "Invalid JSON in commit resolution response."
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            return None, f"Invalid commit SHA returned for ref '{self.config.requested_ref}'."
        return sha.lower(), None

    def fetch_sources(
        self,
        *,
        cached_artifacts: Optional[Dict[str, GitHubFileArtifact]] = None,
    ) -> GitHubSyncResult:
        """
        Resolve one immutable commit SHA, then retrieve all configured source_paths
        pinned to that exact commit SHA. Reuses cached artifacts on HTTP 304 Not Modified.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        cached_artifacts = cached_artifacts or {}
        errors: List[str] = []
        artifacts: Dict[str, GitHubFileArtifact] = {}

        with self._make_client() as client:
            commit_sha, ref_err = self.resolve_immutable_commit(client)
            if not commit_sha:
                status_code: Literal["unavailable", "ref_not_found"] = (
                    "ref_not_found" if ref_err and "not found" in ref_err.lower() else "unavailable"
                )
                return GitHubSyncResult(
                    repo=self.config.repo,
                    requested_ref=self.config.requested_ref,
                    resolved_commit_sha=None,
                    retrieved_at=now_iso,
                    status=status_code,
                    artifacts={},
                    source_fingerprint=None,
                    errors=[ref_err or "Failed to resolve immutable commit SHA."],
                )

            for path in self.config.source_paths:
                prev = cached_artifacts.get(path)
                prev_etag = prev.etag if prev else None
                # If already cached for exact same immutable commit SHA and ok, reuse without network call
                if prev and prev.resolved_commit_sha == commit_sha and prev.retrieval_status in ("ok", "not_modified"):
                    artifacts[path] = prev.model_copy(
                        update={"retrieved_at": now_iso, "retrieval_status": "not_modified"}
                    )
                    continue

                path_enc = quote(path.lstrip("/"), safe="/")
                url = f"https://api.github.com/repos/{self.config.repo}/contents/{path_enc}?ref={commit_sha}"
                self._validate_api_url(url)
                try:
                    resp = client.get(url, headers=self._build_headers(etag=prev_etag))
                except Exception as exc:
                    err_msg = f"Network error fetching '{path}': {type(exc).__name__}"
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        retrieved_at=now_iso,
                        retrieval_status="network_error",
                        error_message=err_msg,
                    )
                    continue

                if resp.status_code == 304 and prev is not None:
                    artifacts[path] = prev.model_copy(
                        update={
                            "resolved_commit_sha": commit_sha,
                            "retrieved_at": now_iso,
                            "retrieval_status": "not_modified",
                        }
                    )
                    continue

                if resp.status_code == 404:
                    err_msg = f"Source file '{path}' not found at commit {commit_sha[:12]}."
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        retrieved_at=now_iso,
                        retrieval_status="not_found",
                        error_message=err_msg,
                    )
                    continue

                if resp.status_code != 200:
                    err_msg = f"HTTP {resp.status_code} fetching '{path}'."
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        retrieved_at=now_iso,
                        retrieval_status="http_error",
                        error_message=err_msg,
                    )
                    continue

                if len(resp.content) > self.config.max_response_bytes:
                    err_msg = f"Response for '{path}' exceeded {self.config.max_response_bytes} bytes."
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        retrieved_at=now_iso,
                        retrieval_status="size_limit_exceeded",
                        error_message=err_msg,
                    )
                    continue

                try:
                    meta = resp.json()
                    blob_sha = str(meta.get("sha") or "").strip() or None
                    enc = str(meta.get("encoding") or "").lower()
                    raw_b64 = str(meta.get("content") or "")
                    if enc != "base64" or not raw_b64:
                        raise ValueError(f"Unsupported GitHub content encoding '{enc}'.")
                    raw_bytes = base64.b64decode(raw_b64)
                    if len(raw_bytes) > self.config.max_response_bytes:
                        raise ValueError("Decoded file content exceeded size limit.")
                    content_sha = _sha256_bytes(raw_bytes)
                    text = raw_bytes.decode("utf-8")
                    etag_val = resp.headers.get("etag") or resp.headers.get("ETag")
                except Exception as exc:
                    err_msg = f"Failed decoding GitHub content for '{path}': {exc}"
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        retrieved_at=now_iso,
                        retrieval_status="parse_error",
                        error_message=err_msg,
                    )
                    continue

                # Parse JSON or safe static JS
                try:
                    if path.lower().endswith(".json"):
                        parsed_obj = json.loads(text)
                    elif path.lower().endswith(".js"):
                        parsed_obj = parse_js_data_safely(text)
                    else:
                        parsed_obj = {"raw_text_sha256": content_sha}
                except ValueError as exc:
                    is_unsafe = "prohibited" in str(exc).lower()
                    err_msg = f"Safe parse rejected '{path}': {exc}"
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        blob_sha=blob_sha,
                        content_sha256=content_sha,
                        etag=etag_val,
                        retrieved_at=now_iso,
                        retrieval_status="unsafe_content" if is_unsafe else "parse_error",
                        raw_size_bytes=len(raw_bytes),
                        error_message=err_msg,
                    )
                    continue
                except Exception as exc:
                    err_msg = f"Parse error for '{path}': {exc}"
                    errors.append(err_msg)
                    artifacts[path] = GitHubFileArtifact(
                        repo=self.config.repo,
                        requested_ref=self.config.requested_ref,
                        resolved_commit_sha=commit_sha,
                        source_path=path,
                        blob_sha=blob_sha,
                        content_sha256=content_sha,
                        etag=etag_val,
                        retrieved_at=now_iso,
                        retrieval_status="parse_error",
                        raw_size_bytes=len(raw_bytes),
                        error_message=err_msg,
                    )
                    continue

                artifacts[path] = GitHubFileArtifact(
                    repo=self.config.repo,
                    requested_ref=self.config.requested_ref,
                    resolved_commit_sha=commit_sha,
                    source_path=path,
                    blob_sha=blob_sha,
                    content_sha256=content_sha,
                    etag=etag_val,
                    retrieved_at=now_iso,
                    retrieval_status="ok",
                    raw_size_bytes=len(raw_bytes),
                    parsed_data=parsed_obj,
                )

        ok_count = sum(1 for a in artifacts.values() if a.retrieval_status in ("ok", "not_modified"))
        total_count = len(self.config.source_paths)
        if ok_count == total_count and total_count > 0:
            overall: Literal["complete", "partial", "unavailable", "ref_not_found"] = "complete"
        elif ok_count > 0:
            overall = "partial"
        else:
            overall = "unavailable"

        fp_parts = [
            f"{p}:{artifacts[p].blob_sha or ''}:{artifacts[p].content_sha256 or ''}"
            for p in sorted(artifacts)
        ]
        source_fp = _sha256_bytes(f"{commit_sha}|{'|'.join(fp_parts)}".encode("utf-8"))

        return GitHubSyncResult(
            repo=self.config.repo,
            requested_ref=self.config.requested_ref,
            resolved_commit_sha=commit_sha,
            retrieved_at=now_iso,
            status=overall,
            artifacts=artifacts,
            source_fingerprint=source_fp,
            errors=errors,
        )
