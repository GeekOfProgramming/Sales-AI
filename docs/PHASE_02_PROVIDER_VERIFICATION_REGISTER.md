# Phase 2 Provider Verification Register (STAB-02)

**Date:** 2026-12-15  
**Policy:** Fail-closed (`AccountTier=UNKNOWN`, `UsagePolicy=DISABLED`, `entitlement_verified=False`, `quota=UNKNOWN`) until explicit owner dashboard evidence is verified and applied. No live API probes were executed.

## 1. Six-Provider Status Matrix

| Provider | Registered Models | Supported Transports | Current Local Auth | External Evidence Required | Commercial / Privacy Verification | Quota Requiring Confirmation | Pricing Requiring Confirmation | Exact Activation Blockers |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Google Gemini** (`gemini`) | `gemini-3.5-flash-lite`, `gemini-2.5-flash-lite` | `openai_compatible` (active), `gemini_native` (contract only) | `UNKNOWN` / `DISABLED` (unconfigured) | AI Studio / GCP project billing tier & key entitlement | Confirm Paid Tier (no training on prompts) vs Free Tier | RPM, TPM, RPD | Confirm `gemini-3.5-flash-lite` ($0.30/$2.50) & `gemini-2.5-flash-lite` ($0.10/$0.40) | No persisted active policy; external tier/quota unverified |
| **GroqCloud** (`groq`) | `llama-3.3-70b-versatile` | `openai_compatible` | `UNKNOWN` / `DISABLED` | GroqCloud console account tier & limits | Confirm Developer/Enterprise commercial terms & data retention | RPM, TPM, RPD | `UNKNOWN` (no registered pricing) | `LIVE_VERIFICATION_PENDING`; pricing `UNKNOWN`; no active policy |
| **OpenAI** (`openai`) | `gpt-4o-mini`, `gpt-4.1-mini` | `openai_compatible` | `UNKNOWN` / `DISABLED` | OpenAI Platform tier, spend cap, model access | Confirm API data-usage opt-out / DPA | RPM, TPM, RPD | `gpt-4o-mini` ($0.15/$0.60); `gpt-4.1-mini` output `UNKNOWN` locally | `LIVE_VERIFICATION_PENDING`; `gpt-4.1-mini` output pricing `UNKNOWN`; no active policy |
| **OpenRouter** (`openrouter`) | `openai/gpt-4o-mini` | `openai_compatible` | `UNKNOWN` / `DISABLED` | OpenRouter credit balance & key limits | Confirm `data_collection: deny` & upstream ZDR routing | RPM, RPD, credit cap | `openai/gpt-4o-mini` ($0.15/$0.60) upstream confirmation | `LIVE_VERIFICATION_PENDING`; no active policy |
| **Cohere** (`cohere`) | `command-r-08-2024` | `cohere_v2` | `UNKNOWN` / `DISABLED` | Cohere Production vs Trial key proof | Trial keys are non-commercial only; Production key required | RPM, Monthly | `command-r-08-2024` ($0.15/$0.60) | `COMMERCIAL_ACTIVATION_BLOCKED` (Trial non-commercial); no active policy |
| **NVIDIA NIM** (`nvidia`) | `meta/llama-3.3-70b-instruct` | `openai_compatible` | `UNKNOWN` / `DISABLED` | NVIDIA AI Enterprise / paid inference proof | Free NIM tier prohibits commercial use; `json_schema` unsupported | RPM, RPD | `UNKNOWN` | `COMMERCIAL_ACTIVATION_BLOCKED`; `json_schema` unsupported; pricing `UNKNOWN` |

## 2. STAB-03 Financial Reporting Handoff (Preserved Open)

- `sales_engine/research/research_commits.py:364`: checks `st == "UNCERTAIN"` instead of `"UNCERTAIN_USAGE"`.
- `sales_engine/llm_gateway/provider_governance.py:642-643`: `build_admin_providers_view()` hardcodes `active_reserved_usd=0.0` and `uncertain_exposure_usd=0.0`.
