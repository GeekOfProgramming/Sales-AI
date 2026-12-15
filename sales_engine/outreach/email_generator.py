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
        Enforces fail-closed provider and financial admission before any external dispatch.
        Returns: (draft, error_code, error_message)
        """
        eff_pid = (provider_id or self.provider_id or "").strip().lower()
        if eff_pid and eff_pid != "ollama":
            from sales_engine.llm_gateway.budget_ledger import BudgetLedger
            from sales_engine.llm_gateway.provider_governance import (
                ProviderAccountStore,
                ProviderQuotaStore,
                evaluate_pre_dispatch_admission,
            )

            rc_db = self.research_db_path or Path(
                os.environ.get("SALESAI_RESEARCH_CACHE_DB") or Path("data") / "research_snapshots" / "research_cache.sqlite3"
            )
            acct_store = ProviderAccountStore(rc_db, init_db=False)
            quota_store = ProviderQuotaStore(rc_db, init_db=False)
            acct_cfg = acct_store.get_effective_config(eff_pid, is_draft=False)
            adm = evaluate_pre_dispatch_admission(
                provider_id=eff_pid,
                model_id=self.model_name,
                account_cfg=acct_cfg,
                quota_store=quota_store,
                serialized_input_chars=4000,
                max_output_tokens=600,
                company_available_micro_usd=company_available_micro_usd,
            )
            if not adm.get("admitted"):
                return None, "BLOCKED_GOVERNANCE", adm.get("reason") or "Provider admission blocked."

            llm_db = self.llm_db_path or Path(os.environ.get("SALESAI_LLM_USAGE_DB") or Path("data") / "llm_usage.db")
            if llm_db.exists():
                summary = BudgetLedger(db_path=llm_db).get_budget_summary()
                if summary.daily_remaining_usd <= 0.0 or summary.monthly_remaining_usd <= 0.0:
                    return None, "BUDGET_EXHAUSTED", "Global daily or monthly financial budget exhausted."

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

        # 2. Single repair retry if JSON parse failed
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
