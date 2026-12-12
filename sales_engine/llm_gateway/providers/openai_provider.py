"""
sales_engine/llm_gateway/providers/openai_provider.py
Lightweight OpenAI-compatible HTTPS REST adapter for SalesAI LLM Gateway.
Uses httpx without commercial vendor SDKs. Supports sync and async invocations.
"""

import ipaddress
import json
import logging
import os
import random
import re
import time
from typing import Optional, Set, Dict, Any
from urllib.parse import urlparse

import httpx

from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse, sanitize_log_str
from sales_engine.llm_gateway.errors import (
    LLMAuthenticationError,
    LLMInvalidRequestError,
    LLMInvalidSchemaError,
    LLMNotConfiguredError,
    LLMNotFoundError,
    LLMPermissionError,
    LLMProviderUnavailableError,
    LLMQuotaExceededError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from sales_engine.llm_gateway.rate_limit_diagnostics import classify_http_429
from sales_engine.llm_gateway.interface import BaseLLMProvider

logger = logging.getLogger(__name__)


def classify_httpx_timeout(e: Exception) -> str:
    """Classify underlying HTTPX timeout exception into granular sanitized categories."""
    if isinstance(e, httpx.ConnectTimeout):
        return "CONNECT_TIMEOUT"
    elif isinstance(e, httpx.ReadTimeout):
        return "READ_TIMEOUT"
    elif isinstance(e, httpx.WriteTimeout):
        return "WRITE_TIMEOUT"
    elif isinstance(e, httpx.PoolTimeout):
        return "POOL_TIMEOUT"
    return "REQUEST_TIMEOUT"


DEFAULT_ALLOWED_HOSTS: Set[str] = {
    "api.openai.com",
    "generativelanguage.googleapis.com",
    "api.groq.com",
    "api.x.ai",
    "openrouter.ai",
    "api.cohere.com",
    "integrate.api.nvidia.com",
    "api.cloudflare.com",
}


def is_unsafe_host(hostname: str) -> bool:
    """Check if hostname is a private/loopback/link-local address or localhost."""
    if not hostname:
        return True
    lower = hostname.lower()
    if lower in ("localhost", "0.0.0.0", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(lower)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
        )
    except ValueError:
        # Not an IP literal, standard domain name
        return False


def validate_endpoint_url(url: str, allowed_hosts: Set[str]) -> str:
    """
    Validate that the endpoint URL is a safe, allowlisted HTTPS endpoint.
    Rejects non-HTTPS, loopback, private networks, and userinfo URLs.
    """
    if not url:
        raise ValueError("Endpoint URL cannot be empty.")

    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Endpoint URL must use secure HTTPS scheme, got {parsed.scheme!r}")

    if parsed.username or parsed.password:
        raise ValueError("Endpoint URL cannot contain embedded credentials / userinfo.")

    host = parsed.hostname
    if not host or is_unsafe_host(host):
        raise ValueError(f"Endpoint host {host!r} is prohibited (private/loopback/unsafe destination).")

    if host.lower() not in {h.lower() for h in allowed_hosts}:
        raise ValueError(
            f"Endpoint host {host!r} is not in the approved allowlist: {sorted(list(allowed_hosts))}"
        )

    return url.rstrip("/")


class OpenAIProvider(BaseLLMProvider):
    """
    OpenAI-compatible Chat Completions HTTPS REST adapter.
    Implements BaseLLMProvider with fail-closed configuration and strict boundary guards.
    Supports OpenAI, Google Gemini, GroqCloud, OpenRouter, NVIDIA NIM, and Cloudflare Workers AI.
    """

    PROVIDER_ENV_VARS: Dict[str, str] = {
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "groq": "GROQ_API_KEY",
        "xai": "XAI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "cohere": "COHERE_API_KEY",
        "nvidia": "NVIDIA_API_KEY",
        "cloudflare": "CLOUDFLARE_API_TOKEN",
    }

    def __init__(
        self,
        provider_id: str = "openai",
        api_key: Optional[str] = None,
        base_url: str = "https://api.openai.com/v1",
        allowed_hosts: Optional[Set[str]] = None,
        env_var: Optional[str] = None,
        client: Optional[httpx.Client] = None,
        async_client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.BaseTransport] = None,
        async_transport: Optional[httpx.AsyncBaseTransport] = None,
        default_model: Optional[str] = None,
        model_capabilities: Optional[Dict[str, Dict[str, Any]]] = None,
        max_response_bytes: int = 1_000_000,
        extra_headers: Optional[Dict[str, str]] = None,
        retry_policy: Optional[Any] = None,
        cooldown_registry: Optional[Any] = None,
        monotonic_fn: Optional[Any] = None,
        sleep_fn: Optional[Any] = None,
        rng_fn: Optional[Any] = None,
    ):
        self._provider_id = provider_id
        self._api_key = api_key
        self.env_var = env_var or self.PROVIDER_ENV_VARS.get(provider_id.lower(), "OPENAI_API_KEY")
        self.allowed_hosts = allowed_hosts or DEFAULT_ALLOWED_HOSTS
        self.base_url = validate_endpoint_url(base_url, self.allowed_hosts)
        self.default_model = default_model
        self.model_capabilities = model_capabilities or {}
        self.max_response_bytes = max_response_bytes
        self.extra_headers = extra_headers or {}

        # Transports and clients (for dependency injection / testing)
        self._injected_client = client
        self._injected_async_client = async_client
        self._transport = transport
        self._async_transport = async_transport
        self._retry_policy = retry_policy
        self._cooldown_registry = cooldown_registry
        self._monotonic = monotonic_fn or (lambda: time.monotonic())
        self._sleep = sleep_fn or (lambda s: time.sleep(s))
        self._rng = rng_fn or (lambda a, b: random.uniform(a, b))

    @property
    def provider_id(self) -> str:
        return self._provider_id

    def _get_api_key(self) -> str:
        """Retrieve API key from constructor or specific provider environment variable. Raises if missing."""
        target_env = self.env_var or self.PROVIDER_ENV_VARS.get(self._provider_id.lower(), "OPENAI_API_KEY")
        key = self._api_key or os.environ.get(target_env)
        if not key or not key.strip():
            raise LLMNotConfiguredError(
                message=f"Missing API key for provider '{self._provider_id}'. Set {target_env}.",
                provider=self._provider_id,
            )
        return key.strip()

    def _resolve_model(self, request: LLMRequest) -> str:
        """Resolve model name from request or default. Rejects if unspecified."""
        model = request.model or self.default_model
        if not model or not model.strip():
            raise LLMNotConfiguredError(
                message=f"No model specified for provider '{self._provider_id}'.",
                provider=self._provider_id,
                task_id=request.task_id,
            )
        return model.strip()

    def _build_payload(self, request: LLMRequest, model: str) -> Dict[str, Any]:
        """Build canonical Chat Completions JSON payload with capability checks."""
        messages = []
        if request.system_prompt and request.system_prompt.strip():
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.prompt})

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
        }

        cap = self.model_capabilities.get(model, {})

        is_reasoning = (
            cap.get("is_reasoning_model", False)
            or cap.get("use_max_completion_tokens", False)
            or "o1" in model.lower()
            or "o3" in model.lower()
            or "luna" in model.lower()
        )

        reasoning_effort = (request.metadata or {}).get("reasoning_effort") or cap.get("reasoning_effort")

        # Temperature: reasoning models with reasoning effort other than 'none' do not support temperature
        supports_temp = cap.get("supports_temperature", True)
        omit_temperature = (
            not supports_temp
            or (is_reasoning and reasoning_effort != "none")
            or (reasoning_effort is not None and reasoning_effort != "none")
        )

        if not omit_temperature:
            payload["temperature"] = request.temperature

        # Token ceiling: respect explicit max_tokens_key, or default based on reasoning capabilities
        explicit_token_key = cap.get("max_tokens_key")
        if explicit_token_key:
            payload[explicit_token_key] = request.max_output_tokens
        else:
            use_max_completion_tokens = cap.get("use_max_completion_tokens", False) or is_reasoning
            if use_max_completion_tokens:
                payload["max_completion_tokens"] = request.max_output_tokens
            else:
                payload["max_tokens"] = request.max_output_tokens

        if reasoning_effort and reasoning_effort != "none":
            payload["reasoning_effort"] = reasoning_effort

        # JSON Mode / Structured Output
        if request.response_schema is not None or cap.get("force_json_mode", False):
            if not cap.get("supports_json_mode", True):
                raise LLMInvalidSchemaError(
                    message=f"Model '{model}' does not support JSON mode / structured outputs.",
                    provider=self._provider_id,
                    task_id=request.task_id,
                )
            # Structured output (type: "json_schema") is used when requested via capability flag
            # or for providers/models configured with supports_structured_schema=True
            use_structured_schema = cap.get("supports_structured_schema", False)
            if not use_structured_schema and self._provider_id in ("gemini",):
                use_structured_schema = True

            has_detailed_schema = (
                request.response_schema is not None
                and isinstance(request.response_schema, dict)
                and "properties" in request.response_schema
            )

            if use_structured_schema and has_detailed_schema:
                schema_name = request.task_id or "structured_output_schema"
                clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", schema_name)
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": clean_name,
                        "strict": True,
                        "schema": request.response_schema,
                    },
                }
            elif has_detailed_schema and cap.get("require_strict_schema"):
                raise LLMInvalidSchemaError(
                    message=f"Model '{model}' on provider '{self._provider_id}' does not support strict JSON Schema; refusing silent downgrade.",
                    provider=self._provider_id,
                    task_id=request.task_id,
                )
            else:
                payload["response_format"] = {"type": "json_object"}

        # OpenRouter-specific routing & privacy controls (Hardened S3.5.3B / PHASE-02M-02)
        # Explicitly disable fallback, require parameter support, and deny upstream data collection.
        if self._provider_id == "openrouter" or cap.get("provider_fallbacks") is False:
            or_provider_cfg: Dict[str, Any] = {"allow_fallbacks": False}
            if self._provider_id == "openrouter" or cap.get("openrouter_require_parameters"):
                or_provider_cfg["require_parameters"] = True
            if self._provider_id == "openrouter" or cap.get("openrouter_data_collection"):
                or_provider_cfg["data_collection"] = cap.get("openrouter_data_collection", "deny")
            payload["provider"] = or_provider_cfg

        return payload

    def _parse_http_error(self, resp: httpx.Response, task_id: str) -> Exception:
        """Map HTTP error status codes to standardized LLM exceptions without leaking secrets."""
        status = resp.status_code
        err_msg = f"OpenAI HTTP error {status}"
        error_code = ""
        error_type = ""

        try:
            err_data = resp.json()
            if isinstance(err_data, dict) and "error" in err_data:
                err_obj = err_data["error"]
                if isinstance(err_obj, dict):
                    error_code = str(err_obj.get("code") or "")
                    error_type = str(err_obj.get("type") or "")
                    # Extract high-level safe message if available
                    safe_desc = err_obj.get("message")
                    if safe_desc and isinstance(safe_desc, str):
                        # Strip any sensitive tokens / prompts
                        err_msg = f"OpenAI error ({error_type or error_code or status}): {safe_desc[:120]}"
        except Exception:
            pass

        if status == 400:
            return LLMInvalidRequestError(
                message=f"{self._provider_id.capitalize()} invalid request or invalid arguments (HTTP 400): {err_msg}",
                provider=self._provider_id,
                task_id=task_id,
            )

        if status == 401:
            return LLMAuthenticationError(
                message=f"{self._provider_id.capitalize()} authentication failed (HTTP 401): {err_msg}",
                provider=self._provider_id,
                task_id=task_id,
            )

        if status == 403:
            return LLMPermissionError(
                message=f"{self._provider_id.capitalize()} permission denied (HTTP 403): {err_msg}",
                provider=self._provider_id,
                task_id=task_id,
            )

        if status == 404:
            return LLMNotFoundError(
                message=f"{self._provider_id.capitalize()} resource or model not found (HTTP 404): {err_msg}",
                provider=self._provider_id,
                task_id=task_id,
            )

        if status == 429:
            diag = classify_http_429(
                status_code=status,
                error_code=error_code,
                error_type=error_type,
                error_message=err_msg,
                headers=dict(resp.headers) if hasattr(resp, "headers") else {},
                provider_id=self._provider_id,
            )
            if diag.cause_category == "ACCOUNT_QUOTA":
                return LLMQuotaExceededError(
                    message=f"{self._provider_id.capitalize()} account quota or billing credits exhausted (HTTP 429)",
                    provider=self._provider_id,
                    task_id=task_id,
                )
            return LLMRateLimitError(
                message=f"{self._provider_id.capitalize()} rate limit exceeded (HTTP 429)",
                provider=self._provider_id,
                task_id=task_id,
                cause_category=diag.cause_category,
                retry_after_seconds=diag.retry_after_seconds,
                definitive_cause_proven=diag.definitive_cause_proven,
                diagnostic=diag,
            )

        if status >= 500:
            return LLMProviderUnavailableError(
                message=f"{self._provider_id.capitalize()} service temporarily unavailable (HTTP {status})",
                provider=self._provider_id,
                task_id=task_id,
            )

        return LLMProviderUnavailableError(
            message=f"{self._provider_id.capitalize()} unexpected HTTP error {status}",
            provider=self._provider_id,
            task_id=task_id,
        )

    def _parse_response_body(
        self,
        resp: httpx.Response,
        request: LLMRequest,
        model: str,
        latency_ms: float,
    ) -> LLMResponse:
        """Parse HTTP response into typed LLMResponse with safety checks."""
        # Check payload size ceiling
        if len(resp.content) > self.max_response_bytes:
            raise LLMInvalidSchemaError(
                message=f"Response body exceeded safety limit ({len(resp.content)} > {self.max_response_bytes} bytes).",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        try:
            data = resp.json()
        except Exception:
            raise LLMInvalidSchemaError(
                message="Provider response is not valid JSON.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        if not isinstance(data, dict):
            raise LLMInvalidSchemaError(
                message="Provider response root is not a JSON object.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        choices = data.get("choices")
        if not choices or not isinstance(choices, list) or len(choices) == 0:
            raise LLMInvalidSchemaError(
                message="Provider response contains no choices.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise LLMInvalidSchemaError(
                message="Provider choice element is not an object.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        message = first_choice.get("message", {})
        if not isinstance(message, dict):
            raise LLMInvalidSchemaError(
                message="Choice message is not an object.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        refusal = message.get("refusal")
        if refusal:
            raise LLMInvalidSchemaError(
                message=f"Model refused generation: {str(refusal)[:100]}",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        raw_content = message.get("content")
        if raw_content is None:
            raise LLMInvalidSchemaError(
                message="Choice message contains no content text.",
                provider=self._provider_id,
                task_id=request.task_id,
            )

        finish_reason = first_choice.get("finish_reason")

        # Parse usage (only if actually reported)
        usage = data.get("usage")
        input_tokens = None
        output_tokens = None
        if isinstance(usage, dict):
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            if isinstance(pt, int) and pt >= 0:
                input_tokens = pt
            if isinstance(ct, int) and ct >= 0:
                output_tokens = ct

        # Provider request ID tracking
        prov_req_id = resp.headers.get("x-request-id") or data.get("id")

        # Attempt JSON parsing if schema was requested
        parsed_json = None
        if request.response_schema is not None:
            try:
                # Strip potential markdown fences if returned
                cleaned = raw_content.strip()
                fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
                if fence_match:
                    cleaned = fence_match.group(1).strip()
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    parsed_json = parsed
            except Exception:
                # Keep parsed_json as None; S2.5 handles schema repair retries
                pass

        # Sanitized normalized provenance metadata (PHASE-02M-02)
        actual_model = data.get("model") if isinstance(data.get("model"), str) else None
        actual_upstream = (
            data.get("provider")
            or resp.headers.get("x-openrouter-provider")
            or (self._provider_id if self._provider_id != "openrouter" else None)
        )
        usage_certainty = "CONFIRMED" if (input_tokens is not None and output_tokens is not None) else "UNKNOWN"
        raw_meta = {
            "status_code": resp.status_code,
            "system_fingerprint": data.get("system_fingerprint"),
            "requested_provider": self._provider_id,
            "requested_model": model,
            "actual_model": actual_model,
            "actual_upstream_provider": actual_upstream,
            "upstream_identity_verified": bool(actual_upstream) if self._provider_id == "openrouter" else True,
            "transport": "openai_compatible",
            "usage_certainty": usage_certainty,
        }
        if "x-request-id" in resp.headers:
            raw_meta["x-request-id"] = resp.headers["x-request-id"]

        return LLMResponse(
            content=raw_content,
            provider=self._provider_id,
            model=model,
            task_id=request.task_id,
            request_id=request.request_id,
            parsed_json=parsed_json,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=None,  # Strictly unmeasured in S2.2
            latency_ms=latency_ms,
            finish_reason=str(finish_reason) if finish_reason else None,
            provider_request_id=str(prov_req_id) if prov_req_id else None,
            raw_metadata=raw_meta,
        )

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Synchronous generation using httpx.Client."""
        api_key = self._get_api_key()
        model = self._resolve_model(request)
        payload = self._build_payload(request, model)

        endpoint = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SalesAI-Gateway/2.2",
        }
        if self.extra_headers:
            headers.update(self.extra_headers)
        if self._provider_id == "openrouter" and "HTTP-Referer" not in headers:
            headers["HTTP-Referer"] = "https://pybim.it/salesai"
            headers["X-Title"] = "SalesAI"

        # Non-Gemini providers keep existing single-attempt behavior unchanged.
        if self._provider_id != "gemini":
            timeout = httpx.Timeout(
                timeout=request.timeout_seconds,
                connect=10.0,
                read=request.timeout_seconds,
                write=10.0,
            )
            client_kwargs = {
                "timeout": timeout,
                "follow_redirects": False,
            }
            if self._transport:
                client_kwargs["transport"] = self._transport
            t0 = time.perf_counter()
            try:
                if self._injected_client:
                    resp = self._injected_client.post(endpoint, json=payload, headers=headers)
                else:
                    with httpx.Client(**client_kwargs) as client:
                        resp = client.post(endpoint, json=payload, headers=headers)
                t1 = time.perf_counter()
            except httpx.TimeoutException as e:
                cat = classify_httpx_timeout(e)
                raise LLMTimeoutError(
                    message=f"Request timed out after {request.timeout_seconds}s ({cat}).",
                    provider=self._provider_id,
                    task_id=request.task_id,
                    timeout_category=cat,
                ) from e
            except httpx.NetworkError as e:
                raise LLMProviderUnavailableError(
                    message="Network connectivity error connecting to OpenAI API.",
                    provider=self._provider_id,
                    task_id=request.task_id,
                ) from e
            latency_ms = (t1 - t0) * 1000.0
            if resp.status_code == 200:
                return self._parse_response_body(resp, request, model, latency_ms)
            raise self._parse_http_error(resp, request.task_id)

        # Centralized bounded Gemini retry, Retry-After, deadline, budget & cooldown policy (PHASE-02R-02A)
        from sales_engine.llm_gateway.gemini_reliability import (
            GLOBAL_GEMINI_COOLDOWN,
            build_cooldown_scope_key,
            classify_gemini_http_failure,
            classify_gemini_transport_exception,
            resolve_gemini_retry_policy,
        )

        policy = self._retry_policy or resolve_gemini_retry_policy()
        cooldown_reg = self._cooldown_registry or GLOBAL_GEMINI_COOLDOWN
        scope_key = build_cooldown_scope_key(self._provider_id, model, api_key)

        allowed, next_retry_utc, cd_reason = cooldown_reg.acquire(scope_key)
        if not allowed:
            err = LLMProviderUnavailableError(
                message=f"Gemini provider cooldown active ({cd_reason}). Next eligible retry: {next_retry_utc or 'pending'}.",
                provider=self._provider_id,
                task_id=request.task_id,
            )
            err.reliability_diagnostics = {
                "provider": self._provider_id,
                "model": model,
                "error_classification": "PROVIDER_COOLDOWN_ACTIVE",
                "attempts_made": 0,
                "max_attempts": policy.max_attempts,
                "retry_exhaustion_reason": cd_reason,
                "cooldown_active": True,
                "next_eligible_retry_utc": next_retry_utc,
                "usage_certainty": "confirmed",
                "uncertain_execution": False,
            }
            raise err

        req_meta = request.metadata or {}
        retry_budget_check = req_meta.get("retry_budget_check")
        attempt_reserve_fn = req_meta.get("attempt_reserve_fn")
        attempt_settle_fn = req_meta.get("attempt_settle_fn")
        single_attempt_only = bool(req_meta.get("_single_attempt_only", False))
        # Gate C: Only an enforceable per-attempt reservation contract (attempt_reserve_fn)
        # can authorize paid retries beyond attempt 1. A bare retry_budget_check callback
        # is never treated as standalone financial proof.
        has_retry_coverage = callable(attempt_reserve_fn) and not single_attempt_only
        start_mono = self._monotonic()
        overall_deadline = start_mono + policy.total_deadline_seconds
        max_attempts = policy.max_attempts
        resp = None
        latency_ms = 0.0
        potential_usage_seen = False
        last_provider_failure = None
        last_retry_after_seconds: Optional[float] = None
        last_provider_req_id: Optional[str] = None

        def _extract_provider_request_id(http_resp: Optional[httpx.Response]) -> Optional[str]:
            if http_resp is None or not hasattr(http_resp, "headers"):
                return None
            for hdr in ("x-request-id", "x-goog-request-id", "request-id"):
                val = http_resp.headers.get(hdr)
                if val:
                    cleaned = "".join(ch for ch in str(val).strip() if ch.isalnum() or ch in "-_.")[:64]
                    if cleaned:
                        return cleaned
            return None

        def _attach_diag(
            exc_obj: Exception,
            *,
            category: str,
            attempts_made: int,
            exhaustion_reason: str,
            cooldown_active: bool,
            next_eligible: Optional[str],
            uncertain: bool,
            retry_after_seconds: Optional[float] = None,
            provider_request_id: Optional[str] = None,
        ) -> Exception:
            diag_payload: Dict[str, Any] = {
                "provider": self._provider_id,
                "model": model,
                "error_classification": category,
                "attempts_made": attempts_made,
                "max_attempts": max_attempts,
                "retry_exhaustion_reason": exhaustion_reason,
                "cooldown_active": cooldown_active,
                "next_eligible_retry_utc": next_eligible,
                "usage_certainty": "unknown" if uncertain else ("estimated_potential" if potential_usage_seen else "confirmed"),
                "uncertain_execution": uncertain,
            }
            if retry_after_seconds is not None:
                diag_payload["retry_after_seconds"] = retry_after_seconds
            if provider_request_id:
                diag_payload["provider_request_id"] = provider_request_id
            exc_obj.reliability_diagnostics = diag_payload
            return exc_obj

        probe_settled = False
        try:
            for attempt in range(1, max_attempts + 1):
                remaining_sec = overall_deadline - self._monotonic()
                if remaining_sec <= 0.0:
                    next_utc = cooldown_reg.record_cooldown(scope_key, policy.cooldown_seconds, "TIME_BUDGET_EXHAUSTED")
                    probe_settled = True
                    raise _attach_diag(
                        LLMProviderUnavailableError(
                            message="Gemini total retry deadline exhausted before next attempt.",
                            provider=self._provider_id,
                            task_id=request.task_id,
                        ),
                        category="TIME_BUDGET_EXHAUSTED",
                        attempts_made=attempt - 1,
                        exhaustion_reason="TIME_BUDGET_EXHAUSTED",
                        cooldown_active=bool(next_utc),
                        next_eligible=next_utc,
                        uncertain=False,
                    )

                per_attempt_timeout = min(
                    float(request.timeout_seconds),
                    float(policy.request_timeout_ceiling_seconds),
                    max(0.1, float(remaining_sec)),
                )
                timeout = httpx.Timeout(
                    timeout=per_attempt_timeout,
                    connect=min(10.0, per_attempt_timeout),
                    read=per_attempt_timeout,
                    write=min(10.0, per_attempt_timeout),
                )
                client_kwargs = {
                    "timeout": timeout,
                    "follow_redirects": False,
                }
                if self._transport:
                    client_kwargs["transport"] = self._transport

                active_res_id: Optional[str] = None
                if callable(attempt_reserve_fn):
                    res_ok, active_res_id, res_status = attempt_reserve_fn(attempt)
                    if not res_ok:
                        exh_code = (
                            res_status.get("budget_exhaustion_reason")
                            if isinstance(res_status, dict) and res_status.get("budget_exhaustion_reason")
                            else "RESEARCH_BUDGET_EXHAUSTED"
                        )
                        if attempt > 1 and last_provider_failure is not None:
                            eff_cd = max(policy.cooldown_seconds, last_retry_after_seconds or 0.0)
                            next_utc = cooldown_reg.record_cooldown(scope_key, eff_cd, last_provider_failure.category)
                            probe_settled = True
                            err = LLMProviderUnavailableError(
                                message=(
                                    f"Gemini retry {attempt} blocked after {last_provider_failure.category}: "
                                    f"{exh_code}."
                                ),
                                provider=self._provider_id,
                                task_id=request.task_id,
                            )
                            _attach_diag(
                                err,
                                category=last_provider_failure.category,
                                attempts_made=attempt - 1,
                                exhaustion_reason=exh_code,
                                cooldown_active=bool(next_utc),
                                next_eligible=next_utc,
                                uncertain=last_provider_failure.uncertain_execution,
                                retry_after_seconds=last_retry_after_seconds,
                                provider_request_id=last_provider_req_id,
                            )
                        else:
                            cooldown_reg.release_probe_without_cooldown(scope_key)
                            probe_settled = True
                            err = LLMProviderUnavailableError(
                                message=f"Gemini attempt {attempt} blocked before dispatch: {exh_code}.",
                                provider=self._provider_id,
                                task_id=request.task_id,
                            )
                            _attach_diag(
                                err,
                                category="FINANCIAL_BUDGET_EXHAUSTED",
                                attempts_made=attempt - 1,
                                exhaustion_reason=exh_code,
                                cooldown_active=False,
                                next_eligible=None,
                                uncertain=False,
                            )
                        if isinstance(res_status, dict):
                            err.reliability_diagnostics["budget_status"] = res_status
                        raise err

                t0 = self._monotonic()
                try:
                    if self._injected_client:
                        resp = self._injected_client.post(endpoint, json=payload, headers=headers)
                    else:
                        with httpx.Client(**client_kwargs) as client:
                            resp = client.post(endpoint, json=payload, headers=headers)
                    t1 = self._monotonic()
                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    cls = classify_gemini_transport_exception(e)
                    last_provider_failure = cls
                    last_retry_after_seconds = None
                    last_provider_req_id = None
                    if active_res_id and callable(attempt_settle_fn):
                        if cls.potential_usage_incurred or cls.uncertain_execution:
                            attempt_settle_fn(active_res_id, "UNCERTAIN_USAGE", {"reason": cls.category})
                        else:
                            attempt_settle_fn(active_res_id, "RELEASED", {"reason": cls.category})
                    if cls.potential_usage_incurred:
                        potential_usage_seen = True
                    if cls.retryable and attempt < max_attempts:
                        if not has_retry_coverage:
                            next_utc = cooldown_reg.record_cooldown(scope_key, policy.cooldown_seconds, cls.category)
                            probe_settled = True
                            raise _attach_diag(
                                LLMProviderUnavailableError(
                                    message=f"Gemini transport failure ({cls.category}); retry denied (missing multi-attempt financial budget authorization).",
                                    provider=self._provider_id,
                                    task_id=request.task_id,
                                ),
                                category=cls.category,
                                attempts_made=attempt,
                                exhaustion_reason="MISSING_RETRY_BUDGET_AUTHORIZATION",
                                cooldown_active=bool(next_utc),
                                next_eligible=next_utc,
                                uncertain=cls.uncertain_execution,
                            ) from e
                        delay = policy.compute_backoff(attempt, rng=self._rng)
                        rem_after = overall_deadline - self._monotonic()
                        if delay >= rem_after:
                            next_utc = cooldown_reg.record_cooldown(scope_key, policy.cooldown_seconds, "TIME_BUDGET_EXHAUSTED")
                            probe_settled = True
                            raise _attach_diag(
                                LLMProviderUnavailableError(
                                    message=f"Gemini {cls.reason}; retry delay exceeds remaining deadline.",
                                    provider=self._provider_id,
                                    task_id=request.task_id,
                                ),
                                category=cls.category,
                                attempts_made=attempt,
                                exhaustion_reason="TIME_BUDGET_EXHAUSTED",
                                cooldown_active=bool(next_utc),
                                next_eligible=next_utc,
                                uncertain=False,
                            ) from e
                        if callable(retry_budget_check) and not retry_budget_check(attempt + 1):
                            next_utc = cooldown_reg.record_cooldown(scope_key, policy.cooldown_seconds, cls.category)
                            probe_settled = True
                            raise _attach_diag(
                                LLMProviderUnavailableError(
                                    message=f"Gemini transport failure ({cls.category}); retry halted (remaining authorized financial budget insufficient).",
                                    provider=self._provider_id,
                                    task_id=request.task_id,
                                ),
                                category=cls.category,
                                attempts_made=attempt,
                                exhaustion_reason="FINANCIAL_BUDGET_EXHAUSTED",
                                cooldown_active=bool(next_utc),
                                next_eligible=next_utc,
                                uncertain=cls.uncertain_execution,
                            ) from e
                        logger.warning(
                            "Gemini transient transport failure (%s); backing off %.2fs (attempt=%d/%d)",
                            cls.category,
                            delay,
                            attempt,
                            max_attempts,
                        )
                        self._sleep(delay)
                        continue

                    if cls.retryable:
                        next_utc = cooldown_reg.record_cooldown(scope_key, policy.cooldown_seconds, cls.category)
                        cd_active = bool(next_utc)
                        exh = "MAX_ATTEMPTS_EXHAUSTED"
                    else:
                        cooldown_reg.release_probe_without_cooldown(scope_key)
                        next_utc = None
                        cd_active = False
                        exh = "NON_RETRYABLE_UNCERTAIN" if cls.uncertain_execution else "NON_RETRYABLE"
                    probe_settled = True

                    if isinstance(e, httpx.TimeoutException):
                        cat = classify_httpx_timeout(e)
                        raise _attach_diag(
                            LLMTimeoutError(
                                message=f"Request timed out after {per_attempt_timeout:.1f}s ({cat}).",
                                provider=self._provider_id,
                                task_id=request.task_id,
                                timeout_category=cat,
                            ),
                            category=cls.category,
                            attempts_made=attempt,
                            exhaustion_reason=exh,
                            cooldown_active=cd_active,
                            next_eligible=next_utc,
                            uncertain=cls.uncertain_execution,
                        ) from e
                    raise _attach_diag(
                        LLMProviderUnavailableError(
                            message=f"Gemini transport failure ({cls.category}): {cls.reason}.",
                            provider=self._provider_id,
                            task_id=request.task_id,
                        ),
                        category=cls.category,
                        attempts_made=attempt,
                        exhaustion_reason=exh,
                        cooldown_active=cd_active,
                        next_eligible=next_utc,
                        uncertain=cls.uncertain_execution,
                    ) from e

                except Exception:
                    if active_res_id and callable(attempt_settle_fn):
                        attempt_settle_fn(
                            active_res_id,
                            "UNCERTAIN_USAGE",
                            {"reason": "UNEXPECTED_DISPATCH_EXCEPTION"},
                        )
                    raise

                latency_ms = max(0.0, (t1 - t0) * 1000.0)

                if resp.status_code == 200:
                    try:
                        parsed = self._parse_response_body(resp, request, model, latency_ms)
                    except Exception:
                        if active_res_id and callable(attempt_settle_fn):
                            attempt_settle_fn(active_res_id, "UNCERTAIN_USAGE", {"reason": "HTTP_200_PARSE_FAILED"})
                        raise
                    usage_missing = parsed.input_tokens is None or parsed.output_tokens is None
                    if active_res_id and callable(attempt_settle_fn):
                        if usage_missing:
                            # Never fabricate $0 confirmed cost when provider omits usage
                            attempt_settle_fn(
                                active_res_id,
                                "UNCERTAIN_USAGE",
                                {"reason": "HTTP_200_USAGE_MISSING"},
                            )
                        else:
                            attempt_settle_fn(
                                active_res_id,
                                "CONFIRMED",
                                {
                                    "input_tokens": parsed.input_tokens,
                                    "output_tokens": parsed.output_tokens,
                                    "reason": "HTTP_200_CONFIRMED",
                                },
                            )
                    cooldown_reg.record_success(scope_key)
                    probe_settled = True
                    diag_ok = {
                        "provider": self._provider_id,
                        "model": model,
                        "error_classification": "SUCCESS",
                        "attempts_made": attempt,
                        "max_attempts": max_attempts,
                        "retry_exhaustion_reason": None,
                        "cooldown_active": False,
                        "next_eligible_retry_utc": None,
                        "usage_certainty": "unknown" if usage_missing else "confirmed",
                        "uncertain_execution": False,
                    }
                    self.last_reliability_diagnostics = diag_ok
                    if hasattr(parsed, "raw_metadata"):
                        if parsed.raw_metadata is None:
                            parsed.raw_metadata = {}
                        if isinstance(parsed.raw_metadata, dict):
                            parsed.raw_metadata["reliability_diagnostics"] = diag_ok
                    logger.info(
                        "LLM provider request succeeded (provider=%s, status=200, attempt=%d/%d, elapsed_ms=%.1f)",
                        self._provider_id,
                        attempt,
                        max_attempts,
                        latency_ms,
                    )
                    return parsed

                cls = classify_gemini_http_failure(resp)
                req_id_hdr = _extract_provider_request_id(resp)
                last_provider_failure = cls
                last_retry_after_seconds = cls.retry_after_seconds
                last_provider_req_id = req_id_hdr
                if active_res_id and callable(attempt_settle_fn):
                    if cls.potential_usage_incurred or cls.uncertain_execution:
                        attempt_settle_fn(active_res_id, "UNCERTAIN_USAGE", {"reason": cls.category})
                    else:
                        attempt_settle_fn(active_res_id, "RELEASED", {"reason": cls.category})
                if cls.potential_usage_incurred:
                    potential_usage_seen = True

                if cls.retryable and attempt < max_attempts:
                    if not has_retry_coverage:
                        eff_cd = max(policy.cooldown_seconds, cls.retry_after_seconds or 0.0)
                        next_utc = cooldown_reg.record_cooldown(scope_key, eff_cd, cls.category)
                        probe_settled = True
                        err = self._parse_http_error(resp, request.task_id)
                        raise _attach_diag(
                            err,
                            category=cls.category,
                            attempts_made=attempt,
                            exhaustion_reason="MISSING_RETRY_BUDGET_AUTHORIZATION",
                            cooldown_active=bool(next_utc),
                            next_eligible=next_utc,
                            uncertain=cls.uncertain_execution,
                            retry_after_seconds=cls.retry_after_seconds,
                            provider_request_id=req_id_hdr,
                        )
                    if cls.retry_after_seconds is not None:
                        delay = cls.retry_after_seconds
                    else:
                        delay = policy.compute_backoff(attempt, rng=self._rng)

                    rem_after = overall_deadline - self._monotonic()
                    if delay >= rem_after:
                        eff_cd = max(policy.cooldown_seconds, cls.retry_after_seconds or 0.0)
                        exh_reason = (
                            "RETRY_AFTER_EXCEEDS_DEADLINE"
                            if cls.retry_after_seconds is not None
                            else "TIME_BUDGET_EXHAUSTED"
                        )
                        next_utc = cooldown_reg.record_cooldown(scope_key, eff_cd, exh_reason)
                        probe_settled = True
                        err = self._parse_http_error(resp, request.task_id)
                        raise _attach_diag(
                            err,
                            category=cls.category,
                            attempts_made=attempt,
                            exhaustion_reason=exh_reason,
                            cooldown_active=bool(next_utc),
                            next_eligible=next_utc,
                            uncertain=cls.uncertain_execution,
                            retry_after_seconds=cls.retry_after_seconds,
                            provider_request_id=req_id_hdr,
                        )

                    if callable(retry_budget_check) and not retry_budget_check(attempt + 1):
                        eff_cd = max(policy.cooldown_seconds, cls.retry_after_seconds or 0.0)
                        next_utc = cooldown_reg.record_cooldown(scope_key, eff_cd, cls.category)
                        probe_settled = True
                        err = self._parse_http_error(resp, request.task_id)
                        raise _attach_diag(
                            err,
                            category=cls.category,
                            attempts_made=attempt,
                            exhaustion_reason="FINANCIAL_BUDGET_EXHAUSTED",
                            cooldown_active=bool(next_utc),
                            next_eligible=next_utc,
                            uncertain=cls.uncertain_execution,
                            retry_after_seconds=cls.retry_after_seconds,
                            provider_request_id=req_id_hdr,
                        )

                    logger.warning(
                        "Gemini transient HTTP %d (%s); backing off %.2fs (attempt=%d/%d, elapsed_ms=%.1f)",
                        resp.status_code,
                        cls.category,
                        delay,
                        attempt,
                        max_attempts,
                        latency_ms,
                    )
                    self._sleep(delay)
                    continue

                # Non-retryable error or retries exhausted
                if cls.retryable:
                    eff_cd = max(policy.cooldown_seconds, cls.retry_after_seconds or 0.0)
                    next_utc = cooldown_reg.record_cooldown(scope_key, eff_cd, cls.category)
                    cd_active = bool(next_utc)
                    exh_reason = "MAX_ATTEMPTS_EXHAUSTED"
                else:
                    cooldown_reg.release_probe_without_cooldown(scope_key)
                    next_utc = None
                    cd_active = False
                    exh_reason = "NON_RETRYABLE_UNCERTAIN" if cls.uncertain_execution else "NON_RETRYABLE"

                logger.error(
                    "Gemini request failed (status=%d, category=%s, exhaustion=%s, attempt=%d/%d, elapsed_ms=%.1f)",
                    resp.status_code,
                    cls.category,
                    exh_reason,
                    attempt,
                    max_attempts,
                    latency_ms,
                )
                probe_settled = True
                err = self._parse_http_error(resp, request.task_id)
                raise _attach_diag(
                    err,
                    category=cls.category,
                    attempts_made=attempt,
                    exhaustion_reason=exh_reason,
                    cooldown_active=cd_active,
                    next_eligible=next_utc,
                    uncertain=cls.uncertain_execution,
                    retry_after_seconds=cls.retry_after_seconds,
                    provider_request_id=req_id_hdr,
                )
        finally:
            if not probe_settled:
                cooldown_reg.release_probe_without_cooldown(scope_key)

        raise LLMProviderUnavailableError(
            message="Gemini service temporarily unavailable (retries exhausted)",
            provider=self._provider_id,
            task_id=request.task_id,
        )

    async def generate_async(self, request: LLMRequest) -> LLMResponse:
        """Asynchronous generation using httpx.AsyncClient."""
        api_key = self._get_api_key()
        model = self._resolve_model(request)
        payload = self._build_payload(request, model)

        endpoint = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SalesAI-Gateway/2.2",
        }
        if self.extra_headers:
            headers.update(self.extra_headers)
        if self._provider_id == "openrouter" and "HTTP-Referer" not in headers:
            headers["HTTP-Referer"] = "https://pybim.it/salesai"
            headers["X-Title"] = "SalesAI"

        timeout = httpx.Timeout(
            timeout=request.timeout_seconds,
            connect=10.0,
            read=request.timeout_seconds,
            write=10.0,
        )

        client_kwargs = {
            "timeout": timeout,
            "follow_redirects": False,  # Security: never follow redirects
        }
        if self._async_transport:
            client_kwargs["transport"] = self._async_transport

        t0 = time.perf_counter()
        try:
            if self._injected_async_client:
                resp = await self._injected_async_client.post(endpoint, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.post(endpoint, json=payload, headers=headers)
            t1 = time.perf_counter()
        except httpx.TimeoutException as e:
            cat = classify_httpx_timeout(e)
            raise LLMTimeoutError(
                message=f"Request timed out after {request.timeout_seconds}s ({cat}).",
                provider=self._provider_id,
                task_id=request.task_id,
                timeout_category=cat,
            ) from e
        except httpx.NetworkError as e:
            raise LLMProviderUnavailableError(
                message="Network connectivity error connecting to OpenAI API.",
                provider=self._provider_id,
                task_id=request.task_id,
            ) from e

        latency_ms = (t1 - t0) * 1000.0

        if resp.status_code != 200:
            raise self._parse_http_error(resp, request.task_id)

        return self._parse_response_body(resp, request, model, latency_ms)

    def probe_models(self, timeout_seconds: float = 15.0) -> Dict[str, Any]:
        """
        Perform a read-only metadata probe (GET /models) to verify authentication and endpoint connectivity.
        Does NOT initiate any text generation or token consumption.
        Returns safe summary dictionary with model IDs and status.
        Raises LLMAuthenticationError, LLMProviderUnavailableError, LLMTimeoutError, etc. on failure.
        Never exposes API keys or sensitive error bodies.
        """
        api_key = self._get_api_key()
        endpoint = f"{self.base_url}/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "SalesAI-Gateway/2.2",
        }
        if self.extra_headers:
            headers.update(self.extra_headers)
        if self._provider_id == "openrouter" and "HTTP-Referer" not in headers:
            headers["HTTP-Referer"] = "https://pybim.it/salesai"
            headers["X-Title"] = "SalesAI"
        timeout = httpx.Timeout(
            timeout=timeout_seconds,
            connect=10.0,
            read=timeout_seconds,
            write=10.0,
        )
        client_kwargs = {
            "timeout": timeout,
            "follow_redirects": False,
        }
        if self._transport:
            client_kwargs["transport"] = self._transport

        t0 = time.perf_counter()
        try:
            if self._injected_client:
                resp = self._injected_client.get(endpoint, headers=headers)
            else:
                with httpx.Client(**client_kwargs) as client:
                    resp = client.get(endpoint, headers=headers)
            t1 = time.perf_counter()
        except httpx.TimeoutException as e:
            cat = classify_httpx_timeout(e)
            raise LLMTimeoutError(
                message=f"Model probe timed out after {timeout_seconds}s ({cat}).",
                provider=self._provider_id,
                task_id="probe_models",
                timeout_category=cat,
            ) from e
        except httpx.NetworkError as e:
            raise LLMProviderUnavailableError(
                message=f"Network error connecting to {self._provider_id} API at {self.base_url}.",
                provider=self._provider_id,
                task_id="probe_models",
            ) from e

        if resp.status_code != 200:
            raise self._parse_http_error(resp, "probe_models")

        model_ids = []
        try:
            data = resp.json()
            raw_list = []
            if isinstance(data, dict):
                raw_list = data.get("data") or data.get("models") or data.get("result") or []
            elif isinstance(data, list):
                raw_list = data
            for item in raw_list:
                if isinstance(item, dict):
                    m_id = item.get("id") or item.get("name")
                    if m_id:
                        model_ids.append(str(m_id))
                elif isinstance(item, str):
                    model_ids.append(item)
        except Exception:
            pass

        return {
            "provider_id": self._provider_id,
            "base_url": self.base_url,
            "status": "AUTHENTICATED",
            "status_code": resp.status_code,
            "latency_ms": round((t1 - t0) * 1000.0, 2),
            "model_count": len(model_ids),
            "model_ids": sorted(model_ids),
        }

    async def probe_models_async(self, timeout_seconds: float = 15.0) -> Dict[str, Any]:
        """Asynchronous metadata probe (GET /models)."""
        api_key = self._get_api_key()
        endpoint = f"{self.base_url}/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "SalesAI-Gateway/2.2",
        }
        if self.extra_headers:
            headers.update(self.extra_headers)
        if self._provider_id == "openrouter" and "HTTP-Referer" not in headers:
            headers["HTTP-Referer"] = "https://pybim.it/salesai"
            headers["X-Title"] = "SalesAI"
        timeout = httpx.Timeout(
            timeout=timeout_seconds,
            connect=10.0,
            read=timeout_seconds,
            write=10.0,
        )
        client_kwargs = {
            "timeout": timeout,
            "follow_redirects": False,
        }
        if self._async_transport:
            client_kwargs["transport"] = self._async_transport

        t0 = time.perf_counter()
        try:
            if self._injected_async_client:
                resp = await self._injected_async_client.get(endpoint, headers=headers)
            else:
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.get(endpoint, headers=headers)
            t1 = time.perf_counter()
        except httpx.TimeoutException as e:
            cat = classify_httpx_timeout(e)
            raise LLMTimeoutError(
                message=f"Model probe timed out after {timeout_seconds}s ({cat}).",
                provider=self._provider_id,
                task_id="probe_models",
                timeout_category=cat,
            ) from e
        except httpx.NetworkError as e:
            raise LLMProviderUnavailableError(
                message=f"Network error connecting to {self._provider_id} API at {self.base_url}.",
                provider=self._provider_id,
                task_id="probe_models",
            ) from e

        if resp.status_code != 200:
            raise self._parse_http_error(resp, "probe_models")

        model_ids = []
        try:
            data = resp.json()
            raw_list = []
            if isinstance(data, dict):
                raw_list = data.get("data") or data.get("models") or data.get("result") or []
            elif isinstance(data, list):
                raw_list = data
            for item in raw_list:
                if isinstance(item, dict):
                    m_id = item.get("id") or item.get("name")
                    if m_id:
                        model_ids.append(str(m_id))
                elif isinstance(item, str):
                    model_ids.append(item)
        except Exception:
            pass

        return {
            "provider_id": self._provider_id,
            "base_url": self.base_url,
            "status": "AUTHENTICATED",
            "status_code": resp.status_code,
            "latency_ms": round((t1 - t0) * 1000.0, 2),
            "model_count": len(model_ids),
            "model_ids": sorted(model_ids),
        }

