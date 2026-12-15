import json
import logging
import os
import re
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

from sales_engine.llm_client import SalesLLMClient, SalesLLMRequest
from sales_engine.outreach.schemas import (
    EmailDraft,
    LLMEmailResponse,
    OutreachContext,
)
from sales_engine.outreach.email_prompt_builder import EmailPromptBuilder, PROMPT_VERSION, resolve_email_language
from sales_engine.outreach.draft_validator import DraftValidator

logger = logging.getLogger(__name__)


class EmailGenerator:
    """
    Invokes SalesLLMClient with sales_outreach task profile to generate EmailDrafts.
    Handles JSON parsing with exactly one repair retry on syntax error.
    """

    def __init__(
        self,
        llm_client: Optional[SalesLLMClient] = None,
        model_name: Optional[str] = None,
        provider_id: Optional[str] = None,
        research_db_path: Optional[str | Path] = None,
        llm_db_path: Optional[str | Path] = None,
    ):
        self.llm_client = llm_client or SalesLLMClient()
        self.model_name = (
            model_name
            or os.environ.get("OUTREACH_LLM_MODEL")
            or os.environ.get("SALES_LLM_MODEL")
            or "qwen2.5:1.5b"
        )
        self.provider_id = (provider_id or "").strip().lower() or None
        self.research_db_path = Path(research_db_path) if research_db_path else None
        self.llm_db_path = Path(llm_db_path) if llm_db_path else None

    @classmethod
    def _clean_json_str(cls, raw: str) -> str:
        """Strip markdown fences and whitespace from model response."""
        text = raw.strip()
        # Look for ```json ... ``` or ``` ... ```
        fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
        if fence_match:
            return fence_match.group(1).strip()
        # Or locate first { and last }
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return text[start : end + 1].strip()
        return text

    def _parse_llm_response(self, raw_text: str) -> Tuple[Optional[LLMEmailResponse], Optional[str]]:
        """Parse raw LLM output into LLMEmailResponse Pydantic model."""
        cleaned = self._clean_json_str(raw_text)
        try:
            data = json.loads(cleaned)
            if not isinstance(data, dict):
                return None, "Response is not a JSON object"
            parsed = LLMEmailResponse(**data)
            return parsed, None
        except Exception as e:
            return None, str(e)

    def _governed_generate(
        self,
        req: SalesLLMRequest,
        *,
        eff_pid: str,
        lead_id: str,
        revision: int,
        attempt_tag: str,
        company_available_micro_usd: Optional[int],
    ) -> Tuple[Optional[Any], Optional[str], Optional[str]]:
        """
        Execute a single governed LLM dispatch with atomic quota and monetary reservation.
        Returns: (gen_resp, error_code, error_message)
        """
        import uuid
        from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
        from sales_engine.llm_gateway.errors import LLMUncertainUsageError
        from sales_engine.llm_gateway.interface import LLMNotConfiguredError
        from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse, ModelTier
        from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
        from sales_engine.llm_gateway.provider_governance import (
            ProviderAccountStore,
            ProviderQuotaStore,
            evaluate_pre_dispatch_admission,
        )

        rc_db = self.research_db_path or Path(
            os.environ.get("SALESAI_RESEARCH_CACHE_DB") or Path("data") / "research_snapshots" / "research_cache.sqlite3"
        )
        acct_store = ProviderAccountStore(rc_db, init_db=False)
        quota_store = ProviderQuotaStore(rc_db, init_db=rc_db.exists())
        acct_cfg = acct_store.get_effective_config(eff_pid, is_draft=False)

        adm = evaluate_pre_dispatch_admission(
            provider_id=eff_pid,
            model_id=self.model_name,
            account_cfg=acct_cfg,
            quota_store=quota_store,
            serialized_input_chars=len(req.user_prompt),
            max_output_tokens=600,
            company_available_micro_usd=company_available_micro_usd,
        )
        if not adm.get("admitted"):
            return None, "BLOCKED_GOVERNANCE", adm.get("reason") or "Provider admission blocked."

        frozen_pricing = adm.get("frozen_pricing")
        in_rate = frozen_pricing.get("input_usd_per_1m") if isinstance(frozen_pricing, dict) else getattr(frozen_pricing, "input_usd_per_1m", None)
        out_rate = frozen_pricing.get("output_usd_per_1m") if isinstance(frozen_pricing, dict) else getattr(frozen_pricing, "output_usd_per_1m", None)
        if frozen_pricing is None or in_rate is None or out_rate is None:
            return None, "BLOCKED_GOVERNANCE", f"Verified pricing missing for '{eff_pid}:{self.model_name}'."

        projected_tokens = max(1, (len(req.user_prompt) + 3) // 4) + 600
        ok_q, err_q, quota_ev_id = quota_store.reserve_quota_slot(
            provider_id=eff_pid,
            model_id=self.model_name,
            quota_cfg=acct_cfg.quota,
            projected_tokens=projected_tokens,
            require_known_limits=True,
        )
        if not ok_q or not quota_ev_id:
            return None, "BLOCKED_GOVERNANCE", err_q or "Provider quota reservation failed."

        llm_db = self.llm_db_path or Path(os.environ.get("SALESAI_LLM_USAGE_DB") or Path("data") / "llm_usage.db")
        req_id = f"email_{attempt_tag}_{uuid.uuid4().hex[:12]}"
        eff_date = (frozen_pricing.get("effective_date") if isinstance(frozen_pricing, dict) else getattr(frozen_pricing, "effective_date", None)) or "2026-12-15"
        cand = ModelCandidate(
            candidate_id=f"{eff_pid}:{self.model_name}",
            tier=ModelTier.TIER_1_BUDGET,
            priority=1,
            provider_id=eff_pid,
            exact_model_id=self.model_name,
            enabled=True,
            allowed_tasks=["outreach_draft"],
            verified_capabilities={"json_mode": True},
            pricing=PricingMetadata(
                currency="USD",
                input_per_1m=float(in_rate),
                output_per_1m=float(out_rate),
                effective_date=eff_date,
            ),
        )
        ledger_req = LLMRequest(
            request_id=req_id,
            task_id="outreach_draft",
            prompt=req.user_prompt,
            max_output_tokens=600,
            provider=eff_pid,
            model=self.model_name,
            tier=ModelTier.TIER_1_BUDGET,
        )

        ledger = BudgetLedger(db_path=llm_db, config=BudgetPolicyConfig.from_env())
        try:
            reservation = ledger.reserve(
                ledger_req,
                cand,
                subtask_id=f"email:{lead_id}:r{revision}:{attempt_tag}",
            )
        except (LLMNotConfiguredError, Exception) as exc:
            quota_store.release_quota_slot(quota_ev_id)
            return None, "BUDGET_EXHAUSTED", str(exc)

        try:
            gen_resp = self.llm_client.generate(req, model_name=self.model_name)
        except (TimeoutError, TimeoutException if "TimeoutException" in globals() else TimeoutError) as e:
            ledger.mark_reservation_failed(reservation.reservation_id, error_code="TIMEOUT", dispatched=True)
            quota_store.settle_quota_slot(quota_ev_id, actual_tokens=0, paid_equivalent_micro_usd=0)
            logger.error(f"LLM call timed out: {e}")
            return None, "timeout", str(e)
        except Exception as e:
            ledger.mark_reservation_failed(reservation.reservation_id, error_code="PROVIDER_ERROR", dispatched=True)
            quota_store.settle_quota_slot(quota_ev_id, actual_tokens=0, paid_equivalent_micro_usd=0)
            err_str = str(e).lower()
            if "timeout" in err_str or "timed out" in err_str:
                logger.error(f"LLM call timed out: {e}")
                return None, "timeout", str(e)
            logger.error(f"LLM call failed: {e}")
            return None, "model_unavailable", str(e)

        raw_in = getattr(gen_resp, "input_tokens", None)
        raw_out = getattr(gen_resp, "output_tokens", None)
        in_tok = raw_in if isinstance(raw_in, int) and not isinstance(raw_in, bool) else None
        out_tok = raw_out if isinstance(raw_out, int) and not isinstance(raw_out, bool) else None
        try:
            reconciled = ledger.reconcile_response(
                reservation.reservation_id,
                LLMResponse(
                    request_id=req_id,
                    task_id="outreach_draft",
                    provider=eff_pid,
                    model=self.model_name,
                    content=gen_resp.raw_text,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                ),
                cand,
            )
            paid_eq_micro = int(round((reconciled.final_cost_usd or 0.0) * 1_000_000))
        except LLMUncertainUsageError:
            paid_eq_micro = int(round((reservation.reserved_usd or 0.0) * 1_000_000))
        quota_store.settle_quota_slot(
            quota_ev_id,
            actual_tokens=(in_tok or 0) + (out_tok or 0),
            paid_equivalent_micro_usd=paid_eq_micro,
        )
        return gen_resp, None, None

    def generate_draft(
        self,
        context: OutreachContext,
        revision: int = 1,
        *,
        provider_id: Optional[str] = None,
        company_available_micro_usd: Optional[int] = None,
    ) -> Tuple[Optional[EmailDraft], Optional[str], Optional[str]]:
        """
        Generate a validated EmailDraft.
        Enforces fail-closed provider and atomic financial admission before any external dispatch.
        Returns: (draft, error_code, error_message)
        """
        eff_pid = (provider_id or self.provider_id or "").strip().lower()

        resolved_lang, _ = resolve_email_language(context.verified_country)
        if context.verified_country is not None:
            context.language = resolved_lang
        elif context.language not in ("it", "en"):
            context.language = "en"

        user_prompt = EmailPromptBuilder.build_prompt(context)

        req = SalesLLMRequest(
            user_prompt=user_prompt,
            task="sales_outreach",
            output_format="text",
            model=self.model_name,
            temperature=0.2,
            num_ctx=4096,
        )

        # 1. Primary generation call
        if eff_pid and eff_pid != "ollama":
            gen_resp, err_code, err_msg = self._governed_generate(
                req,
                eff_pid=eff_pid,
                lead_id=context.lead_id,
                revision=revision,
                attempt_tag="primary",
                company_available_micro_usd=company_available_micro_usd,
            )
            if err_code:
                return None, err_code, err_msg
            raw_output = gen_resp.raw_text
        else:
            try:
                gen_resp = self.llm_client.generate(req, model_name=self.model_name)
                raw_output = gen_resp.raw_text
            except (TimeoutError, TimeoutException if "TimeoutException" in globals() else TimeoutError) as e:
                logger.error(f"LLM call timed out: {e}")
                return None, "timeout", str(e)
            except Exception as e:
                err_str = str(e).lower()
                if "timeout" in err_str or "timed out" in err_str:
                    logger.error(f"LLM call timed out: {e}")
                    return None, "timeout", str(e)
                logger.error(f"LLM call failed: {e}")
                return None, "model_unavailable", str(e)

        parsed, parse_err = self._parse_llm_response(raw_output)

        # 2. Single repair retry if JSON parse failed (individually authorized and accounted)
        if not parsed:
            logger.warning(f"Initial JSON parse failed: {parse_err}. Triggering single repair retry.")
            repair_prompt = (
                f"You previously returned invalid JSON. Convert the following text into STRICT VALID JSON with keys: "
                f"'subject', 'body', 'service_used', 'personalization_notes', 'evidence_refs', 'cta'.\n\n"
                f"Previous output:\n{raw_output}\n\nReturn ONLY the JSON object."
            )
            repair_req = SalesLLMRequest(
                user_prompt=repair_prompt,
                task="sales_outreach",
                output_format="text",
                model=self.model_name,
                temperature=0.0,
                num_ctx=4096,
            )
            if eff_pid and eff_pid != "ollama":
                repair_resp, r_code, r_msg = self._governed_generate(
                    repair_req,
                    eff_pid=eff_pid,
                    lead_id=context.lead_id,
                    revision=revision,
                    attempt_tag="repair",
                    company_available_micro_usd=company_available_micro_usd,
                )
                if r_code:
                    return None, r_code, f"Repair retry blocked: {r_msg}"
                parsed, parse_err = self._parse_llm_response(repair_resp.raw_text)
            else:
                try:
                    repair_resp = self.llm_client.generate(repair_req, model_name=self.model_name)
                    parsed, parse_err = self._parse_llm_response(repair_resp.raw_text)
                except Exception as e:
                    return None, "generation_failed", f"Repair retry failed: {e}"

            if not parsed:
                return None, "parse_failed", f"JSON parsing failed after repair retry: {parse_err}"

        # 3. Build EmailDraft object
        # Stable draft_id calculation
        draft_id = f"draft:{context.lead_id}:{context.contact_id}:{PROMPT_VERSION}:r{revision}"

        draft = EmailDraft(
            draft_id=draft_id,
            revision=revision,
            lead_id=context.lead_id,
            contact_id=context.contact_id,
            recipient_name=context.recipient_name,
            recipient_title=context.recipient_title,
            recipient_email=context.recipient_email,
            subject=parsed.subject,
            body=parsed.body,
            service_used=parsed.service_used,
            personalization_notes=parsed.personalization_notes,
            evidence_refs=parsed.evidence_refs,
            source_job_urls=context.source_job_urls,
            language=context.language,
            tone=context.tone,
            draft_type="initial_outreach",
            draft_status="generated",
            approval_status="pending_review",
            send_status="not_sent",
            generation_model=self.model_name,
            prompt_version=PROMPT_VERSION,
        )

        # 4. Deterministic validation
        is_valid, fatal_errors, warnings = DraftValidator.validate_draft(draft, context)
        draft.validation_warnings = warnings

        if not is_valid:
            err_msg = "; ".join(fatal_errors)
            logger.warning(f"Draft validation failed: {err_msg}")
            return None, "validation_failed", err_msg

        return draft, None, None
