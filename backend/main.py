"""FastAPI Gateway for pyBIM-LLM.
Coordinates requests from Revit Addin (C# / pyRevit) with local ChromaDB RAG and Ollama LLM.
"""

import os
import sys
import io
import json
import threading
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional, List, Dict, Any, Union, Tuple

# Ensure UTF-8 stdout encoding for Windows console
if hasattr(sys.stdout, "buffer") and getattr(sys.stdout, "encoding", "") != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, JSONResponse

# Safe optional import guards for Sales-AI LLM and website analysis modules
try:
    from sales_engine.llm_client import SalesLLMClient, SalesLLMRequest
except ImportError:
    SalesLLMClient = None  # type: ignore
    SalesLLMRequest = None  # type: ignore

try:
    from sales_engine.web.website_fetcher import WebsiteFetcher
except ImportError:
    WebsiteFetcher = None  # type: ignore

try:
    from sales_engine.analysis.website_analyzer import WebsiteAnalyzer
except ImportError:
    WebsiteAnalyzer = None  # type: ignore

from backend.auth import authenticate_admin, create_access_token
from backend.db_path import BackendDbMode, backend_db_mode_for_policy
from backend.schemas import (
    HealthResponse,
    LoginRequest,
    TokenResponse,
    SalesLLMTestRequest,
    WebsiteAnalyzeRequest,
    WebsiteAnalyzeResponse,
    DiscoveryRequest,
    DiscoveryResponse,
    ExtractJobsRequest,
    ExtractJobsResponse,
    BuildLeadsRequest,
    BuildLeadsResponse,
    EnrichLeadsRequest,
    EnrichLeadsResponse,
)
from sales_engine.db_resolver import (
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    DatabaseRuntimeConfig,
    DatabaseRuntimeConfigHolder,
)
from sales_engine.discovery_v2.bridges import SuppressionLookupError
from sales_engine.outreach.schemas import GenerateDraftsRequest

# Request-scoped active HTTP DatabaseRuntimeConfig (populated ONLY by app middleware
# from app.state.db_runtime_holder after lifespan validation and per-request drift checks).
_ACTIVE_HTTP_DB_RUNTIME: ContextVar[Optional[DatabaseRuntimeConfig]] = ContextVar(
    "salesai_active_http_db_runtime",
    default=None,
)


def get_active_http_db_runtime() -> Optional[DatabaseRuntimeConfig]:
    """Return the active request-scoped DatabaseRuntimeConfig, or None in legacy mode."""
    return _ACTIVE_HTTP_DB_RUNTIME.get()


def _backend_mode_to_discovery_mode(mode: BackendDbMode):
    from sales_engine.discovery_v2.db_path import DiscoveryDbMode

    mapping = {
        BackendDbMode.CENTRALIZED_OPERATIONAL: DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        BackendDbMode.CENTRALIZED_STRICT: DiscoveryDbMode.CENTRALIZED_STRICT,
        BackendDbMode.CENTRALIZED_LEGACY: DiscoveryDbMode.CENTRALIZED_LEGACY,
    }
    return mapping.get(mode)


def _get_runtime_auth_service(runtime_config: DatabaseRuntimeConfig):
    from backend.operator_auth import get_auth_service

    runtime_config.validate_consistency()
    return get_auth_service(
        db_path=runtime_config.db_path_str,
        db_mode=backend_db_mode_for_policy(runtime_config.policy),
        protected_roots=runtime_config.protected_roots,
    )


def _validate_session_with_auth_service(request: Request, auth_svc: Any):
    from backend.operator_auth import SESSION_COOKIE_NAME

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        user = auth_svc.validate_session(token)
        if user:
            return user

    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        raw = auth_header[7:].strip()
        user = auth_svc.validate_session(raw)
        if user:
            return user

    return None


async def _require_authenticated_operator_runtime(request: Request):
    from backend.operator_auth import require_authenticated_operator

    active_cfg = get_active_http_db_runtime()
    if active_cfg is None:
        return await require_authenticated_operator(request)

    auth_svc = _get_runtime_auth_service(active_cfg)
    user = _validate_session_with_auth_service(request, auth_svc)
    if user:
        return user

    accept = request.headers.get("accept", "").lower()
    is_browser = "text/html" in accept or (
        request.url.path.startswith("/sales") and not request.url.path.startswith("/api/")
    )
    if is_browser and request.method == "GET":
        next_url = request.url.path
        if request.url.query:
            next_url += f"?{request.url.query}"
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": f"/sales/login?next={next_url}"},
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Please log in.",
        headers={"WWW-Authenticate": "Cookie"},
    )


def _initialize_app_db_runtime(target_app: FastAPI) -> Optional[DatabaseRuntimeConfig]:
    """
    Validate and activate app-owned DatabaseRuntimeConfig during FastAPI lifespan startup.
    Unconfigured apps (db_runtime_spec is None) remain legacy.
    """
    spec = getattr(target_app.state, "db_runtime_spec", None)
    if spec is None:
        return None

    holder: DatabaseRuntimeConfigHolder = target_app.state.db_runtime_holder
    try:
        if "config" in spec:
            cfg: DatabaseRuntimeConfig = spec["config"]
            cfg.validate_consistency()
            active_cfg = holder.initialize(cfg)
        else:
            active_cfg = holder.initialize_from_resolution(
                db_path=spec.get("db_path"),
                policy=spec["policy"],
                protected_roots=spec.get("protected_roots"),
                repo_root=spec.get("repo_root"),
            )

        if active_cfg.policy is not ResolutionPolicy.CENTRALIZED_OPERATIONAL:
            raise ValueError(
                "Active HTTP runtime composition requires ResolutionPolicy.CENTRALIZED_OPERATIONAL, "
                f"got {active_cfg.policy.value!r}."
            )

        if spec.get("require_existing_db", True) and not active_cfg.canonical_db_path.is_file():
            raise DatabaseResolutionError(
                f"Configured primary database does not exist: '{active_cfg.canonical_db_path}'."
            )

        # Validate authentication singleton compatibility at startup before serving any request
        _get_runtime_auth_service(active_cfg)

        target_app.state.db_runtime_started = True
        target_app.state.db_runtime_failed = None
        return active_cfg
    except Exception as exc:
        target_app.state.db_runtime_started = False
        target_app.state.db_runtime_failed = exc
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle manager: validates DB runtime first, then initializes SalesAI AI services without blocking on Ollama."""
    _initialize_app_db_runtime(app)
    print("🚀 Initializing SalesAI services...")
    with _llm_client_lock:
        try:
            app.state.llm_client = (
                SalesLLMClient(default_model="qwen2.5-coder:1.5b")
                if SalesLLMClient is not None
                else None
            )
        except Exception as e:
            print(f"ℹ️ Local LLM (Ollama) not available at startup ({e}). Deterministic operation ready.")
            app.state.llm_client = None
    with _sales_llm_client_lock:
        try:
            app.state.sales_llm_client = (
                SalesLLMClient() if SalesLLMClient is not None else None
            )
        except Exception as e:
            print(f"ℹ️ Native SalesLLMClient initialization skipped at startup ({e}).")
            app.state.sales_llm_client = None
    print("🎉 SalesAI Gateway is ready to serve requests.")
    try:
        yield
    finally:
        print("🛑 Shutting down SalesAI Gateway.")
        app.state.db_runtime_started = False
        with _llm_client_lock:
            app.state.llm_client = None
        with _sales_llm_client_lock:
            app.state.sales_llm_client = None


app = FastAPI(
    title="SalesAI Lead Intelligence API",
    description="SalesAI Backend with External & Local LLM Integration",
    version="0.2.0",
    lifespan=lifespan,
)
app.state.db_runtime_holder = DatabaseRuntimeConfigHolder()
app.state.db_runtime_spec = None
app.state.db_runtime_started = False
app.state.db_runtime_failed = None

# Enable CORS for local Revit clients and development tools
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def operator_security_middleware(request: Request, call_next):
    from backend.operator_auth import (
        get_auth_service,
        get_current_user_optional,
    )

    path = request.url.path

    # 1. Exact public endpoints and static asset directory prefix only
    is_public = (
        path in ("/health", "/sales/login", "/sales/logout", "/api/auth/login")
        or path.startswith("/static/")
    )

    # 1b. Explicitly configured centralized HTTP runtime gate (fail closed; zero legacy fallback)
    app_obj = getattr(request, "app", None)
    app_state = getattr(app_obj, "state", None) if app_obj is not None else None
    runtime_spec = getattr(app_state, "db_runtime_spec", None) if app_state is not None else None
    if runtime_spec is not None:
        holder: Optional[DatabaseRuntimeConfigHolder] = getattr(
            app_state, "db_runtime_holder", None
        )
        started = bool(getattr(app_state, "db_runtime_started", False))
        active_cfg = holder.active_config if holder is not None else None
        if not started or active_cfg is None:
            request.state.current_user = None
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Database runtime configuration is not initialized."},
            )
        try:
            active_cfg.validate_consistency()
        except Exception:
            request.state.current_user = None
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Service database configuration is unavailable."},
            )

        token = _ACTIVE_HTTP_DB_RUNTIME.set(active_cfg)
        try:
            try:
                auth_svc = _get_runtime_auth_service(active_cfg)
                user_count = auth_svc.get_user_count()
            except Exception:
                request.state.current_user = None
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Operator authentication service is unavailable."},
                )

            if is_public:
                request.state.current_user = _validate_session_with_auth_service(request, auth_svc)
                try:
                    return await call_next(request)
                except (
                    DatabaseResolutionError,
                    DatabaseConfigurationConflictError,
                    ProtectedDatabasePathError,
                ):
                    return JSONResponse(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"detail": "Service database configuration is unavailable."},
                    )
                except SuppressionLookupError:
                    return JSONResponse(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"detail": "Authoritative suppression service is unavailable."},
                    )

            if user_count <= 0:
                request.state.current_user = None
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={
                        "detail": (
                            "Operator authentication is not initialized. "
                            "Administrator setup via CLI is required before accessing protected routes."
                        )
                    },
                )

            try:
                user = _validate_session_with_auth_service(request, auth_svc)
            except Exception:
                request.state.current_user = None
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Operator authentication service is unavailable."},
                )

            if not user:
                accept = request.headers.get("accept", "").lower()
                is_html_req = "text/html" in accept or path.startswith("/sales") and not path.startswith("/api/")
                if is_html_req and request.method == "GET":
                    next_url = path
                    if request.url.query:
                        next_url += f"?{request.url.query}"
                    return RedirectResponse(
                        url=f"/sales/login?next={next_url}",
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Authentication required. Please log in."},
                    headers={"WWW-Authenticate": "Cookie"},
                )

            request.state.current_user = user
            try:
                return await call_next(request)
            except (
                DatabaseResolutionError,
                DatabaseConfigurationConflictError,
                ProtectedDatabasePathError,
            ):
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Service database configuration is unavailable."},
                )
            except SuppressionLookupError:
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Authoritative suppression service is unavailable."},
                )
        finally:
            _ACTIVE_HTTP_DB_RUNTIME.reset(token)

    # 2. Legacy unconfigured path: preserve baseline public-route & auth order
    try:
        auth_svc = get_auth_service()
        user_count = auth_svc.get_user_count()
    except Exception:
        if not is_public:
            request.state.current_user = None
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Operator authentication service is unavailable."},
            )
        raise

    if is_public:
        request.state.current_user = await get_current_user_optional(request)
        return await call_next(request)

    if user_count <= 0:
        request.state.current_user = None
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": (
                    "Operator authentication is not initialized. "
                    "Administrator setup via CLI is required before accessing protected routes."
                )
            },
        )

    try:
        user = await get_current_user_optional(request)
    except Exception:
        request.state.current_user = None
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Operator authentication service is unavailable."},
        )

    if not user:
        # Check if this is a browser navigation to HTML view
        accept = request.headers.get("accept", "").lower()
        is_html_req = "text/html" in accept or path.startswith("/sales") and not path.startswith("/api/")

        if is_html_req and request.method == "GET":
            next_url = path
            if request.url.query:
                next_url += f"?{request.url.query}"
            return RedirectResponse(
                url=f"/sales/login?next={next_url}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

        # API or non-GET requests receive 401 Unauthorized
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": "Authentication required. Please log in."},
            headers={"WWW-Authenticate": "Cookie"},
        )

    # Attach authenticated user to request.state for downstream views & audits
    request.state.current_user = user
    return await call_next(request)


app.middleware("http")(operator_security_middleware)

static_path = Path(__file__).parent / "static"
if static_path.exists():
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

# Phase 10.5: Local Sales Operator Console static assets & router
sales_static_path = Path(__file__).parent.parent / "static" / "sales"
if sales_static_path.exists():
    app.mount("/static/sales", StaticFiles(directory=str(sales_static_path)), name="sales_static")

from backend.sales_ui.router import router as sales_ui_router
from backend.sales_inbox_api import router as sales_inbox_api_router
from backend.sales_analytics_api import router as sales_analytics_api_router
app.include_router(sales_ui_router)
app.include_router(sales_inbox_api_router)
app.include_router(sales_analytics_api_router)


@app.get("/", tags=["UI"])
def root_endpoint():
    """Serve the SalesAI Operator Console."""
    return RedirectResponse(url="/sales", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@app.get("/ui", tags=["UI"])
def ui_endpoint():
    """Dedicated endpoint redirecting to SalesAI Operator Console."""
    return RedirectResponse(url="/sales", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


_llm_client_lock = threading.Lock()
_sales_llm_client_lock = threading.Lock()


def _ensure_ollama_dependency_available() -> None:
    """Verify optional `ollama` dependency and required client symbols are importable."""
    if SalesLLMClient is None or SalesLLMRequest is None:
        raise HTTPException(
            status_code=503,
            detail="Local LLM client dependencies (Ollama) not installed or available.",
        )
    try:
        import ollama

        if not (hasattr(ollama, "Client") and hasattr(ollama, "AsyncClient")):
            raise ImportError("ollama.Client or ollama.AsyncClient unavailable")
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail="Local LLM client dependencies (Ollama) not installed or available.",
        ) from exc


def get_llm_client():
    """Safely get or lazy-initialize the native gateway LLM client."""
    _ensure_ollama_dependency_available()
    with _llm_client_lock:
        if not hasattr(app.state, "llm_client") or app.state.llm_client is None:
            app.state.llm_client = SalesLLMClient(default_model="qwen2.5-coder:1.5b")
        return app.state.llm_client


def get_sales_llm_client():
    """Safely get or lazy-initialize the native Sales-AI LLM client."""
    from sales_engine.llm_client import SalesLLMClient as _SalesLLMClient

    with _sales_llm_client_lock:
        if not hasattr(app.state, "sales_llm_client") or app.state.sales_llm_client is None:
            app.state.sales_llm_client = _SalesLLMClient()
        return app.state.sales_llm_client


@app.get("/health", response_model=HealthResponse, tags=["Health"])
def health_check():
    """Verify connectivity to local Ollama LLM."""
    llm_client: SalesLLMClient = get_llm_client()

    ollama_ok = llm_client.is_healthy()
    models = []
    if ollama_ok:
        try:
            models = llm_client.list_available_models()
        except Exception:
            ollama_ok = False

    overall_status = "healthy" if ollama_ok else "unhealthy"

    return HealthResponse(
        status=overall_status,
        ollama_connected=ollama_ok,
        available_models=models,
        version="0.1.0",
    )


@app.post(
    "/api/auth/login",
    response_model=TokenResponse,
    summary="Admin Login to obtain JWT Bearer Token",
    description="Authenticates administrator and issues a signed JWT bearer token.",
    tags=["Authentication"],
)
async def login_admin(credentials: LoginRequest):
    """Authenticate administrator and issue signed JWT bearer token."""
    active_cfg = get_active_http_db_runtime()
    if active_cfg is not None:
        auth_svc = _get_runtime_auth_service(active_cfg)
        authenticated = authenticate_admin(
            credentials.username,
            credentials.password,
            auth_service=auth_svc,
        )
    else:
        authenticated = authenticate_admin(credentials.username, credentials.password)

    if not authenticated:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid administrative username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = create_access_token({"sub": credentials.username, "role": "admin"})
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        role="admin",
        username=credentials.username,
        expires_in_minutes=1440,
    )


@app.post("/api/sales/test-llm", tags=["SalesAI"])
async def test_sales_llm(request: SalesLLMTestRequest):
    prompt = f"""
You are a B2B sales research assistant.

Analyze the following business description:

{request.text}

Return a concise explanation of:
- what the business sells
- who its likely customers are
- what problems it solves
"""

    llm_client = get_llm_client()
    llm_req = SalesLLMRequest(
        user_prompt=prompt,
        task="sales_analysis",
        output_format="text",
    )

    try:
        response = await llm_client.generate_async(llm_req, model_name="llama3")
        content = (response.content or "").strip()
        if not content:
            return {
                "status": "error",
                "model": "llama3",
                "response": "LLM provider returned an empty or malformed response.",
            }
        return {
            "status": "ok",
            "model": "llama3",
            "response": content,
        }
    except Exception as e:
        return {
            "status": "error",
            "model": "llama3",
            "response": str(e)
        }

@app.post("/api/sales/analyze-website", tags=["SalesAI"], response_model=WebsiteAnalyzeResponse)
async def analyze_website(request: WebsiteAnalyzeRequest):
    fetcher = WebsiteFetcher()
    analyzer = WebsiteAnalyzer()
    
    try:
        fetch_result = fetcher.fetch_website_content(str(request.url))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    try:
        profile = await analyzer.analyze_website(fetch_result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
        
    return WebsiteAnalyzeResponse(
        status="ok",
        url=str(request.url),
        pages_analyzed=len(fetch_result.get("pages", [])),
        profile=profile
    )

@app.post("/api/sales/discover", tags=["SalesAI"], response_model=DiscoveryResponse)
async def discover_jobs(request: DiscoveryRequest):
    fetcher = WebsiteFetcher()
    analyzer = WebsiteAnalyzer()
    
    # Reuse Phase 2 Website Analyzer
    try:
        fetch_result = fetcher.fetch_website_content(str(request.website_url))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Website fetch failed: {e}")
        
    try:
        profile = await analyzer.analyze_website(fetch_result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Website analysis failed: {e}")
        
    # Phase 3: Discovery Orchestrator
    try:
        from sales_engine.discovery.discovery_orchestrator import DiscoveryOrchestrator
        orchestrator = DiscoveryOrchestrator()
        return await orchestrator.discover(
            website_url=str(request.website_url),
            profile=profile,
            countries=request.countries,
            max_queries=request.max_queries,
            results_per_query=request.results_per_query
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Discovery failed: {e}")

@app.post("/api/sales/extract-jobs", tags=["SalesAI"], response_model=ExtractJobsResponse)
async def extract_jobs(request: ExtractJobsRequest):
    try:
        from sales_engine.sources.job_extraction_orchestrator import JobExtractionOrchestrator
        orchestrator = JobExtractionOrchestrator()
        
        url_strings = [str(url) for url in request.urls]
        return await orchestrator.extract_jobs(url_strings, profile=request.profile)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Extraction failed: {e}")

@app.post("/api/sales/build-leads", tags=["SalesAI"], response_model=BuildLeadsResponse)
async def build_leads(request: BuildLeadsRequest):
    try:
        from sales_engine.leads.lead_orchestrator import process_leads
        return process_leads(request.jobs)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lead building failed: {e}")

@app.post("/api/sales/enrich-leads", tags=["SalesAI"], response_model=EnrichLeadsResponse)
async def enrich_leads(request: EnrichLeadsRequest):
    try:
        from sales_engine.enrichment.enrichment_orchestrator import EnrichmentOrchestrator
        orchestrator = EnrichmentOrchestrator()
        return await orchestrator.enrich_leads(
            leads=request.leads,
            website_profile=request.website_profile,
            qualified_only=request.qualified_only,
            max_contacts_per_lead=request.max_contacts_per_lead,
            providers=request.providers
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lead enrichment failed: {e}")

@app.post("/api/sales/export", tags=["SalesAI"])
async def export_leads(request: dict):
    """
    Phase 7: Export human-reviewable Excel workbook, CSVs, CRM-ready JSON,
    and optional Google Sheets sync.
    """
    from sales_engine.exports.schemas import ExportRequest
    from sales_engine.exports.export_orchestrator import ExportOrchestrator
    try:
        req_obj = ExportRequest(**request)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid export request schema: {e}")

    try:
        orchestrator = ExportOrchestrator()
        result = orchestrator.export(req_obj)
        return result.model_dump()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {e}")


@app.post("/api/sales/generate-drafts", tags=["SalesAI"])
async def generate_email_drafts(request: GenerateDraftsRequest):
    """
    Phase 8: Generate grounded, personalized cold email drafts for qualified leads.
    """
    from sales_engine.outreach.outreach_orchestrator import OutreachOrchestrator
    try:
        llm = get_sales_llm_client()
        from sales_engine.outreach.email_generator import EmailGenerator
        gen = EmailGenerator(llm_client=llm)
        orchestrator = OutreachOrchestrator(email_generator=gen)
        result = orchestrator.generate_drafts(request, jobs=request.jobs)
        return result.model_dump()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Draft generation failed: {e}")









# =========================================================================
# PHASE 9: HUMAN REVIEW, APPROVAL, SAFE EMAIL SENDING & AUDIT TRAIL
# =========================================================================

from sales_engine.sending import (
    ReviewStore,
    ApprovalService,
    SuppressionStore,
    SendOrchestrator,
    AuditService,
    DraftImportRequest,
    DraftImportResponse,
    DraftEditRequest,
    DraftApprovalRequest,
    DraftRejectRequest,
    DraftRequestChangesRequest,
    DraftSendRequest,
    BatchSendRequest,
    BatchSendResponse,
    SuppressionAddRequest,
)

# Global store & services instances for the FastAPI app
def get_sending_services(
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Any] = None,
    protected_roots: Optional[Any] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    from backend.db_path import BackendDbMode, resolve_backend_db_path

    active_runtime = runtime_config if runtime_config is not None else get_active_http_db_runtime()
    if active_runtime is not None:
        if not isinstance(active_runtime, DatabaseRuntimeConfig):
            raise TypeError(
                f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(active_runtime).__name__}"
            )
        if db_mode is not None:
            if not isinstance(db_mode, BackendDbMode):
                raise TypeError(f"db_mode must be a BackendDbMode or None, not {type(db_mode).__name__}")
            expected_mode = backend_db_mode_for_policy(active_runtime.policy)
            if db_mode is not expected_mode:
                raise DatabaseConfigurationDriftError(
                    f"Sending service db_mode {db_mode.value!r} conflicts with active runtime "
                    f"policy mode {expected_mode.value!r}."
                )
        active_runtime.validate_consistency(db_path=db_path, protected_roots=protected_roots)
        resolved_db = active_runtime.db_path_str
    else:
        effective_mode = BackendDbMode.LEGACY_P4 if db_mode is None else db_mode
        if not isinstance(effective_mode, BackendDbMode):
            raise TypeError(f"db_mode must be a BackendDbMode or None, not {type(db_mode).__name__}")

        centralized_modes = (
            BackendDbMode.CENTRALIZED_OPERATIONAL,
            BackendDbMode.CENTRALIZED_STRICT,
            BackendDbMode.CENTRALIZED_LEGACY,
        )
        if effective_mode not in centralized_modes and effective_mode is not BackendDbMode.LEGACY_P4:
            raise ValueError(
                f"Unsupported db_mode {effective_mode!r} for get_sending_services; "
                "use None/LEGACY_P4 or a centralized BackendDbMode."
            )
        if db_path is not None and effective_mode not in centralized_modes:
            raise ValueError(
                "Explicit db_path in get_sending_services requires a centralized db_mode "
                "(CENTRALIZED_OPERATIONAL, CENTRALIZED_STRICT, or CENTRALIZED_LEGACY)."
            )

        if effective_mode in centralized_modes:
            resolved_db = resolve_backend_db_path(
                db_path,
                mode=effective_mode,
                allow_memory=False,
                protected_roots=protected_roots,
            )
        else:
            resolved_db = resolve_backend_db_path(
                mode=BackendDbMode.LEGACY_P4,
                protected_roots=protected_roots,
            )

    store = ReviewStore(db_path=resolved_db)
    approval_svc = ApprovalService(store)
    suppression_svc = SuppressionStore(store)
    orchestrator = SendOrchestrator(review_store=store, suppression_store=suppression_svc)
    audit_svc = AuditService(store)
    return store, approval_svc, suppression_svc, orchestrator, audit_svc


@app.post("/api/sales/drafts/import", response_model=DraftImportResponse, tags=["Sending"])
def import_drafts_endpoint(req: DraftImportRequest):
    """Import Phase 8 EmailDrafts into the human review queue."""
    _, approval_svc, _, _, _ = get_sending_services()
    imported = approval_svc.import_drafts(req.drafts)
    return DraftImportResponse(
        imported_count=len(imported),
        draft_ids=[d.draft_id for d in imported],
        drafts=imported,
    )


@app.get("/api/sales/drafts", tags=["Sending"])
def list_drafts_endpoint(
    approval_status: Optional[str] = None,
    send_status: Optional[str] = None,
    lead_id: Optional[str] = None,
    contact_id: Optional[str] = None,
    recipient_email: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
):
    """List drafts in review queue with filtering."""
    store, _, _, _, _ = get_sending_services()
    filters = {}
    if approval_status:
        filters["approval_status"] = approval_status
    if send_status:
        filters["send_status"] = send_status
    if lead_id:
        filters["lead_id"] = lead_id
    if contact_id:
        filters["contact_id"] = contact_id
    if recipient_email:
        filters["recipient_email"] = recipient_email

    drafts, total = store.list_drafts(filters=filters, limit=limit, offset=offset)
    return {"total": total, "limit": limit, "offset": offset, "drafts": [d.model_dump() for d in drafts]}


@app.get("/api/sales/drafts/{draft_id}", tags=["Sending"])
def get_draft_endpoint(draft_id: str, revision: Optional[int] = None):
    """Retrieve a specific draft by ID and optional revision."""
    store, _, _, _, _ = get_sending_services()
    draft = store.get_draft(draft_id, revision)
    if not draft:
        raise HTTPException(status_code=404, detail=f"Draft not found: {draft_id}")
    return draft.model_dump()


@app.post("/api/sales/drafts/{draft_id}/edit", tags=["Sending"])
def edit_draft_endpoint(draft_id: str, req: DraftEditRequest):
    """Human edit on draft content. Creates a new revision and invalidates approval."""
    _, approval_svc, _, _, _ = get_sending_services()
    try:
        new_draft = approval_svc.edit_draft(draft_id, req)
        return new_draft.model_dump()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sales/drafts/{draft_id}/approve", tags=["Sending"])
def approve_draft_endpoint(draft_id: str, req: DraftApprovalRequest):
    """Explicit human approval. Computes and locks approval fingerprint. DOES NOT SEND."""
    _, approval_svc, _, _, _ = get_sending_services()
    try:
        approved = approval_svc.approve_draft(
            draft_id=draft_id,
            revision=req.revision,
            reviewer=req.reviewer,
            note=req.note,
        )
        return approved.model_dump()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sales/drafts/{draft_id}/reject", tags=["Sending"])
def reject_draft_endpoint(draft_id: str, req: DraftRejectRequest):
    """Reject draft from sending."""
    _, approval_svc, _, _, _ = get_sending_services()
    try:
        rejected = approval_svc.reject_draft(
            draft_id=draft_id,
            revision=req.revision,
            reviewer=req.reviewer,
            note=req.note,
        )
        return rejected.model_dump()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sales/drafts/{draft_id}/request-changes", tags=["Sending"])
def request_changes_endpoint(draft_id: str, req: DraftRequestChangesRequest):
    """Request changes on a draft revision."""
    _, approval_svc, _, _, _ = get_sending_services()
    try:
        updated = approval_svc.request_changes(
            draft_id=draft_id,
            revision=req.revision,
            reviewer=req.reviewer,
            note=req.note,
        )
        return updated.model_dump()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sales/drafts/{draft_id}/send", tags=["Sending"])
def send_single_draft_endpoint(draft_id: str, req: DraftSendRequest):
    """Explicitly send an approved draft revision (dry-run by default)."""
    _, _, _, orchestrator, _ = get_sending_services()
    result = orchestrator.send_draft(
        draft_id=draft_id,
        revision=req.revision,
        dry_run=req.dry_run,
        reviewer=req.reviewer,
    )
    return result.model_dump()


@app.post("/api/sales/send-batch", response_model=BatchSendResponse, tags=["Sending"])
def send_batch_endpoint(req: BatchSendRequest):
    """Explicit batch send for listed draft IDs with partial failure isolation."""
    _, _, _, orchestrator, _ = get_sending_services()
    try:
        response = orchestrator.send_batch(
            draft_ids=req.draft_ids,
            dry_run=req.dry_run,
            reviewer=req.reviewer,
        )
        return response
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/sales/suppression", tags=["Sending"])
def list_suppression_endpoint(limit: int = 100, offset: int = 0):
    """List entries on the do-not-contact suppression list."""
    _, _, suppression_svc, _, _ = get_sending_services()
    entries = suppression_svc.list_suppressed(limit=limit, offset=offset)
    return {"total": len(entries), "entries": [e.model_dump() for e in entries]}


@app.post("/api/sales/suppression", tags=["Sending"])
def add_suppression_endpoint(req: SuppressionAddRequest):
    """Add email address to suppression list."""
    _, _, suppression_svc, _, _ = get_sending_services()
    entry = suppression_svc.add_suppression(
        email=req.email,
        reason=req.reason,
        source=req.source,
        company_domain=req.company_domain,
    )
    return entry.model_dump()


@app.delete("/api/sales/suppression/{email}", tags=["Sending"])
def remove_suppression_endpoint(email: str):
    """Remove email from suppression list."""
    _, _, suppression_svc, _, _ = get_sending_services()
    success = suppression_svc.remove_suppression(email)
    if not success:
        raise HTTPException(status_code=404, detail="Email not found in suppression list")
    return {"status": "removed", "email": email}


@app.get("/api/sales/drafts/{draft_id}/events", tags=["Sending"])
def list_draft_events_endpoint(draft_id: str):
    """List immutable audit events for a draft."""
    _, _, _, _, audit_svc = get_sending_services()
    events = audit_svc.get_draft_events(draft_id)
    return {"draft_id": draft_id, "events": [e.model_dump() for e in events]}


# ---------------------------------------------------------------------------
# Phase 10 Discovery & Candidate Intelligence API Endpoints
# Strictly zero sends: none of these trigger outbound communications.
# ---------------------------------------------------------------------------
from pydantic import BaseModel as _PydanticBaseModel
from sales_engine.candidates.models import (
    CandidateCompany as _CandidateCompany,
    DiscoveryObservation as _DiscoveryObservation,
    MarketEvidence as _MarketEvidence,
)
from sales_engine.candidates.candidate_store import CandidateStore as _CandidateStore
from sales_engine.candidates.classifier import CompanyClassifier as _CompanyClassifier
from sales_engine.discovery_v2.source_registry import SourceRegistry as _SourceRegistry
from sales_engine.discovery_v2.discovery_engine import DiscoveryEngineV2 as _DiscoveryEngineV2
from sales_engine.discovery_v2.bridges import Phase10ConsoleBridge as _Phase10ConsoleBridge
from sales_engine.historical.importer import HistoricalImporter as _HistoricalImporter

_discovery_store_inst: Optional[_CandidateStore] = None
_discovery_registry_inst: Optional[_SourceRegistry] = None
_discovery_classifier_inst: Optional[_CompanyClassifier] = None
_discovery_engine_inst: Optional[_DiscoveryEngineV2] = None
_discovery_cache_key: Optional[Tuple[str, str, str]] = None
_discovery_cache_lock = threading.Lock()


def _prepare_discovery_cache_target(raw_path: str) -> Tuple[str, str]:
    """Return (stable_db_path, cache_key_token) without blindly normalizing memory or URI targets."""
    from sales_engine.db_resolver import DatabaseResolutionError

    if not isinstance(raw_path, str):
        raise TypeError(f"raw_path must be str, not {type(raw_path).__name__}")
    stripped = raw_path.strip()
    if not stripped:
        raise DatabaseResolutionError("Discovery database target cannot be empty or whitespace-only.")
    if stripped.lower() == ":memory:":
        return ":memory:", ":memory:"
    if stripped.lower().startswith("file:") or "?" in stripped:
        return raw_path, raw_path
    try:
        resolved = str(Path(raw_path).resolve())
    except (OSError, RuntimeError) as exc:
        raise DatabaseResolutionError(
            f"Unable to normalize Discovery database target '{raw_path}'"
        ) from exc
    return resolved, os.path.normcase(resolved)


def _normalize_discovery_cache_target(raw_path: str) -> str:
    """Normalize a Discovery database target for singleton cache comparison."""
    _, cache_key = _prepare_discovery_cache_target(raw_path)
    return cache_key


def get_discovery_services(
    *,
    db_path: Optional[object] = None,
    db_mode: Optional[object] = None,
    protected_roots: Optional[object] = None,
    runtime_config: Optional[object] = None,
):
    global _discovery_store_inst, _discovery_registry_inst, _discovery_classifier_inst, _discovery_engine_inst, _discovery_cache_key
    import sys as _sys
    from backend.db_path import BackendDbMode, backend_db_mode_for_policy, resolve_backend_db_path
    from sales_engine.db_resolver import DatabaseConfigurationConflictError
    from sales_engine.db_runtime import DatabaseConfigurationDriftError, DatabaseRuntimeConfig
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge
    from sales_engine.discovery_v2.db_path import (
        DiscoveryDbMode,
        discovery_db_mode_for_policy,
        resolve_discovery_db_path,
    )

    if runtime_config is not None:
        active_runtime = runtime_config
    else:
        _rt_getter = globals().get("get_active_http_db_runtime")
        if _rt_getter is None:
            _main_mod = _sys.modules.get("backend.main")
            _rt_getter = getattr(_main_mod, "get_active_http_db_runtime", None) if _main_mod is not None else None
        active_runtime = _rt_getter() if callable(_rt_getter) else None

    effective_bridge_mode = None
    effective_protected_roots = protected_roots

    if active_runtime is not None:
        if not isinstance(active_runtime, DatabaseRuntimeConfig):
            raise TypeError(
                f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(active_runtime).__name__}"
            )
        expected_backend_mode = backend_db_mode_for_policy(active_runtime.policy)
        if db_mode is not None:
            if not isinstance(db_mode, BackendDbMode):
                raise TypeError(f"db_mode must be a BackendDbMode or None, not {type(db_mode).__name__}")
            if db_mode is not expected_backend_mode:
                raise DatabaseConfigurationDriftError(
                    f"Discovery service db_mode {db_mode.value!r} conflicts with active runtime "
                    f"policy mode {expected_backend_mode.value!r}."
                )
        active_runtime.validate_consistency(db_path=db_path, protected_roots=protected_roots)
        effective_bridge_mode = discovery_db_mode_for_policy(active_runtime.policy)
        effective_protected_roots = (
            (*active_runtime.protected_roots, *protected_roots)
            if protected_roots is not None
            else active_runtime.protected_roots
        )
        with _discovery_cache_lock:
            store_db, store_key = _prepare_discovery_cache_target(active_runtime.db_path_str)
            registry_db, registry_key = store_db, store_key
            mode_token = expected_backend_mode.value
            current_key = (mode_token, store_key, registry_key)

            if _discovery_cache_key is not None:
                if current_key != _discovery_cache_key:
                    raise DatabaseConfigurationConflictError(
                        "Discovery singleton cache already initialized for "
                        f"{_discovery_cache_key}, cannot rebind to {current_key}"
                    )
                return (
                    _discovery_store_inst,
                    _discovery_registry_inst,
                    _discovery_classifier_inst,
                    _discovery_engine_inst,
                )

            cand_store = _CandidateStore(db_path=store_db)
            registry = _SourceRegistry(db_path=registry_db)
            authority_bridge = Phase9AuthorityBridge(
                db_path=cand_store.db_path,
                db_mode=effective_bridge_mode,
                protected_roots=effective_protected_roots,
            )
            classifier = _CompanyClassifier(suppression_store=authority_bridge)
            engine = _DiscoveryEngineV2(
                candidate_store=cand_store,
                classifier=classifier,
                source_registry=registry,
            )
            _discovery_store_inst = cand_store
            _discovery_registry_inst = registry
            _discovery_classifier_inst = classifier
            _discovery_engine_inst = engine
            _discovery_cache_key = current_key
            return cand_store, registry, classifier, engine

    if db_mode is not None and not isinstance(db_mode, BackendDbMode):
        raise TypeError(f"db_mode must be a BackendDbMode or None, not {type(db_mode).__name__}")

    centralized_modes = (
        BackendDbMode.CENTRALIZED_OPERATIONAL,
        BackendDbMode.CENTRALIZED_STRICT,
        BackendDbMode.CENTRALIZED_LEGACY,
    )
    if db_mode is not None and db_mode not in centralized_modes and db_mode is not BackendDbMode.LEGACY_P3:
        raise ValueError(
            f"Unsupported db_mode {db_mode!r} for get_discovery_services; "
            "use None/LEGACY_P3 or a centralized BackendDbMode."
        )
    if db_path is not None and db_mode not in centralized_modes:
        raise ValueError(
            "Explicit db_path in get_discovery_services requires a centralized db_mode "
            "(CENTRALIZED_OPERATIONAL, CENTRALIZED_STRICT, or CENTRALIZED_LEGACY)."
        )

    with _discovery_cache_lock:
        # Resolve and validate targets before opening SQLite or updating cache
        if db_mode in centralized_modes:
            resolved_db = resolve_backend_db_path(
                db_path,
                mode=db_mode,
                allow_memory=False,
                protected_roots=protected_roots,
            )
            store_db, store_key = _prepare_discovery_cache_target(resolved_db)
            registry_db, registry_key = store_db, store_key
            mode_token = db_mode.value
            effective_bridge_mode = {
                BackendDbMode.CENTRALIZED_OPERATIONAL: DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                BackendDbMode.CENTRALIZED_STRICT: DiscoveryDbMode.CENTRALIZED_STRICT,
                BackendDbMode.CENTRALIZED_LEGACY: DiscoveryDbMode.CENTRALIZED_LEGACY,
            }.get(db_mode)
        else:
            raw_store_db = resolve_backend_db_path(
                mode=BackendDbMode.LEGACY_P3,
                allow_memory=True,
                protected_roots=protected_roots,
            )
            raw_registry_db = resolve_discovery_db_path(
                include_candidates_env=False,
                allow_memory=True,
                protected_roots=protected_roots,
            )
            store_db, store_key = _prepare_discovery_cache_target(raw_store_db)
            registry_db, registry_key = _prepare_discovery_cache_target(raw_registry_db)
            mode_token = "legacy_split" if db_mode is None else db_mode.value

        current_key = (mode_token, store_key, registry_key)

        if _discovery_cache_key is not None:
            if current_key != _discovery_cache_key:
                raise DatabaseConfigurationConflictError(
                    "Discovery singleton cache already initialized for "
                    f"{_discovery_cache_key}, cannot rebind to {current_key}"
                )
            return (
                _discovery_store_inst,
                _discovery_registry_inst,
                _discovery_classifier_inst,
                _discovery_engine_inst,
            )

        cand_store = _CandidateStore(db_path=store_db)
        registry = _SourceRegistry(db_path=registry_db)
        if effective_bridge_mode is not None:
            authority_bridge = Phase9AuthorityBridge(
                db_path=cand_store.db_path,
                db_mode=effective_bridge_mode,
                protected_roots=protected_roots,
            )
        else:
            authority_bridge = Phase9AuthorityBridge(db_path=cand_store.db_path)
        classifier = _CompanyClassifier(suppression_store=authority_bridge)
        engine = _DiscoveryEngineV2(
            candidate_store=cand_store,
            classifier=classifier,
            source_registry=registry,
        )

        # Publish initialized bundle atomically so failed initialization leaves cache empty
        _discovery_store_inst = cand_store
        _discovery_registry_inst = registry
        _discovery_classifier_inst = classifier
        _discovery_engine_inst = engine
        _discovery_cache_key = current_key
        return cand_store, registry, classifier, engine


class DiscoveryScopeApiRequest(_PydanticBaseModel):
    scope_name: str
    discovery_modes: Optional[List[str]] = None
    markets: Optional[List[str]] = None
    source_ids: Optional[List[str]] = None
    relationship_types: Optional[List[str]] = None
    opportunity_types: Optional[List[str]] = None
    company_tiers: Optional[List[str]] = None
    bim_maturity: Optional[List[str]] = None
    max_results: int = 50
    company_name_keywords: Optional[List[str]] = None
    required_signals: Optional[List[str]] = None
    excluded_keywords: Optional[List[str]] = None
    languages: Optional[List[str]] = None
    notes: Optional[str] = ""
    enabled: bool = True
    scope_id: Optional[str] = None


class DiscoveryScopeApiUpdateRequest(_PydanticBaseModel):
    scope_name: Optional[str] = None
    discovery_modes: Optional[List[str]] = None
    markets: Optional[List[str]] = None
    source_ids: Optional[List[str]] = None
    relationship_types: Optional[List[str]] = None
    opportunity_types: Optional[List[str]] = None
    company_tiers: Optional[List[str]] = None
    bim_maturity: Optional[List[str]] = None
    max_results: Optional[int] = None
    company_name_keywords: Optional[List[str]] = None
    required_signals: Optional[List[str]] = None
    excluded_keywords: Optional[List[str]] = None
    languages: Optional[List[str]] = None
    notes: Optional[str] = None
    enabled: Optional[bool] = None


class DiscoveryRunApiRequest(_PydanticBaseModel):
    scope_id: Optional[str] = None
    sources: Optional[List[str]] = None
    query: str = "BIM"
    discovery_mode: str = "company_first"


class WatchlistAddApiRequest(_PydanticBaseModel):
    reason: str
    signals: Optional[List[str]] = None


class HistoricalImportApiRequest(_PydanticBaseModel):
    file_path: str
    sheet_name: Optional[str] = None


class SourceImportApiRequest(_PydanticBaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    type: Optional[str] = None
    sources: Optional[List[Dict[str, Any]]] = None
    api_secret: Optional[str] = None
    client_secret: Optional[str] = None
    password: Optional[str] = None
    extra_fields: Optional[Dict[str, Any]] = None
    model_config = {"extra": "allow"}


@app.get("/api/sales/discovery/scopes", tags=["Phase10-Discovery"])
def list_discovery_scopes_endpoint(enabled_only: bool = False):
    """List stored discovery search scopes."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    store, _, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    scopes = scope_store.list_scopes(enabled_only=enabled_only)
    return {"total": len(scopes), "scopes": [s.to_dict() for s in scopes]}


@app.post("/api/sales/discovery/scopes", tags=["Phase10-Discovery"])
def save_discovery_scope_endpoint(req: DiscoveryScopeApiRequest):
    """Create or update a discovery search scope."""
    from sales_engine.discovery_v2.scope import DiscoveryScope, DiscoveryScopeStore, validate_scope_payload
    store, registry, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    payload = req.model_dump()
    errors = validate_scope_payload(payload, registry=registry)
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    scope = DiscoveryScope(
        scope_name=req.scope_name,
        discovery_modes=req.discovery_modes or ["company_first"],
        markets=req.markets or ["Italy"],
        source_ids=req.source_ids or [],
        relationship_types=req.relationship_types or ["service_buyer"],
        opportunity_types=req.opportunity_types or ["direct_bim_delivery"],
        company_tiers=req.company_tiers or ["tier1", "tier2", "tier3"],
        bim_maturity=req.bim_maturity or ["high", "medium", "low"],
        max_results=req.max_results,
        company_name_keywords=req.company_name_keywords or [],
        required_signals=req.required_signals or [],
        excluded_keywords=req.excluded_keywords or [],
        languages=req.languages or [],
        notes=req.notes or "",
        enabled=req.enabled,
        scope_id=req.scope_id or "",
    )
    saved = scope_store.save_scope(scope)
    return saved.to_dict()


@app.get("/api/sales/discovery/scopes/{scope_id}", tags=["Phase10-Discovery"])
def get_discovery_scope_endpoint(scope_id: str):
    """Get a discovery search scope by ID."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    store, _, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    scope = scope_store.get_scope(scope_id)
    if not scope:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")
    return scope.to_dict()


@app.post("/api/sales/discovery/scopes/{scope_id}/update", tags=["Phase10-Discovery"])
def update_discovery_scope_endpoint(scope_id: str, req: DiscoveryScopeApiUpdateRequest):
    """Update an existing discovery search scope preserving identity."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore, validate_scope_payload
    store, registry, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    existing = scope_store.get_scope(scope_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    merged = existing.to_dict()
    merged.update(updates)
    errors = validate_scope_payload(merged, registry=registry)
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))
    updated = scope_store.update_scope(scope_id, updates)
    return updated.to_dict()


@app.post("/api/sales/discovery/scopes/{scope_id}/duplicate", tags=["Phase10-Discovery"])
def duplicate_discovery_scope_endpoint(scope_id: str):
    """Duplicate an existing search profile with a new ID."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    store, _, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    try:
        cloned = scope_store.duplicate_scope(scope_id)
        return cloned.to_dict()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")


@app.post("/api/sales/discovery/scopes/{scope_id}/enable", tags=["Phase10-Discovery"])
def enable_discovery_scope_endpoint(scope_id: str):
    """Enable a search profile."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    store, _, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    try:
        updated = scope_store.enable_scope(scope_id)
        return updated.to_dict()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")


@app.post("/api/sales/discovery/scopes/{scope_id}/disable", tags=["Phase10-Discovery"])
def disable_discovery_scope_endpoint(scope_id: str):
    """Disable a search profile."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    store, _, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    try:
        updated = scope_store.disable_scope(scope_id)
        return updated.to_dict()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")


@app.post("/api/sales/discovery/scopes/{scope_id}/preview", tags=["Phase10-Discovery"])
def preview_discovery_scope_endpoint(scope_id: str):
    """Preview the execution plan for a scope without performing any external calls."""
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore, preview_discovery_plan
    store, registry, _, _ = get_discovery_services()
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    scope = scope_store.get_scope(scope_id)
    if not scope:
        raise HTTPException(status_code=404, detail=f"Discovery scope {scope_id} not found")
    plan = preview_discovery_plan(scope, registry=registry)
    return plan


@app.post("/api/sales/discovery/run", tags=["Phase10-Discovery"])
def trigger_discovery_run_endpoint(req: DiscoveryRunApiRequest):
    """Trigger a discovery run with strict zero-send invariant. Supports scope_id execution."""
    store, registry, _, engine = get_discovery_services()
    if req.scope_id:
        from sales_engine.discovery_v2.scope import DiscoveryScopeStore, DiscoveryRunner
        scope_store = DiscoveryScopeStore(db_path=store.db_path)
        runner = DiscoveryRunner(
            scope_store=scope_store,
            candidate_store=store,
            source_registry=registry,
            engine=engine,
        )
        run_rec = runner.run(req.scope_id)
        return run_rec.to_dict()
    sources_to_run = req.sources or [s.id for s in registry.list_sources(enabled_only=True)]
    run_rec = engine.run_multi_source_discovery(
        sources=sources_to_run,
        query=req.query,
        discovery_mode=req.discovery_mode,
    )
    return run_rec.model_dump() if hasattr(run_rec, "model_dump") else run_rec.__dict__


@app.get("/api/sales/discovery/runs", tags=["Phase10-Discovery"])
def list_discovery_runs_endpoint(limit: int = 50):
    """List recent discovery run executions."""
    store, _, _, _ = get_discovery_services()
    from sales_engine.discovery_v2.scope import DiscoveryScopeStore
    scope_store = DiscoveryScopeStore(db_path=store.db_path)
    scope_runs = [r.to_dict() for r in scope_store.list_runs(limit=limit)]
    candidate_runs = store.list_discovery_runs(limit=limit)
    seen_ids = {sr["run_id"] for sr in scope_runs}
    all_runs = scope_runs + [r for r in candidate_runs if r.get("run_id") not in seen_ids]
    all_runs.sort(key=lambda x: str(x.get("started_at") or ""), reverse=True)
    return {"total": len(all_runs[:limit]), "runs": all_runs[:limit]}


@app.get("/api/sales/discovery/runs/{run_id}", tags=["Phase10-Discovery"])
def get_discovery_run_endpoint(run_id: str):
    """Get status and details of a specific discovery run."""
    store, _, _, _ = get_discovery_services()
    run = store.get_discovery_run(run_id)
    if not run:
        from sales_engine.discovery_v2.scope import DiscoveryScopeStore
        scope_store = DiscoveryScopeStore(db_path=store.db_path)
        scope_run = scope_store.get_run(run_id)
        if scope_run:
            return scope_run.to_dict()
        raise HTTPException(status_code=404, detail=f"Discovery run {run_id} not found")
    return run


@app.get("/api/sales/candidates", tags=["Phase10-Candidates"])
def list_candidates_endpoint(
    status: Optional[str] = None,
    tier: Optional[str] = None,
    country: Optional[str] = None,
    relationship_type: Optional[str] = None,
    limit: int = 100,
):
    """List candidate companies with optional filtering."""
    store, registry, _, _ = get_discovery_services()
    bridge = _Phase10ConsoleBridge(store=store, registry=registry)
    candidates = bridge.get_candidate_list_summary(
        status=status,
        relationship_type=relationship_type,
        tier=tier,
        limit=limit,
    )
    if country:
        candidates = [c for c in candidates if c.get("country", "").lower() == country.lower()]
    return {"total": len(candidates), "candidates": candidates[:limit]}


@app.get("/api/sales/candidates/{candidate_id}", tags=["Phase10-Candidates"])
def get_candidate_detail_endpoint(candidate_id: str):
    """Get detailed candidate profile, observations, evidence, and historical outreach."""
    store, registry, _, _ = get_discovery_services()
    bridge = _Phase10ConsoleBridge(store=store, registry=registry)
    detail = bridge.get_candidate_detail(candidate_id)
    if not detail:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    detail["historical_outreach"] = store.get_historical_outreach_for_candidate(candidate_id)
    detail["evidence"] = [e.model_dump() if hasattr(e, "model_dump") else e.__dict__ for e in store.get_evidence(candidate_id)]
    return detail


@app.post("/api/sales/candidates/{candidate_id}/qualify", tags=["Phase10-Candidates"])
def qualify_candidate_endpoint(candidate_id: str):
    """Run company qualification classification on candidate."""
    store, _, classifier, _ = get_discovery_services()
    cand = store.get_by_id(candidate_id)
    if not cand:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    obs = store.get_observations_for_company(candidate_id)
    ev = store.get_evidence(candidate_id)
    qual = classifier.classify_company(cand, observations=obs, evidence=ev)
    store.save_candidate(cand)
    return qual.model_dump() if hasattr(qual, "model_dump") else qual.__dict__


@app.post("/api/sales/candidates/{candidate_id}/research", tags=["Phase10-Candidates"])
def research_candidate_endpoint(candidate_id: str):
    """Trigger deep research on candidate."""
    store, _, _, _ = get_discovery_services()
    cand = store.get_by_id(candidate_id)
    if not cand:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    cand.last_researched_at = datetime.now(timezone.utc).isoformat()
    store.save_candidate(cand)
    return {
        "candidate_id": candidate_id,
        "company_name": cand.name,
        "status": "researched",
        "last_researched_at": cand.last_researched_at,
    }


@app.post("/api/sales/candidates/{candidate_id}/watch", tags=["Phase10-Candidates"])
def add_to_watchlist_endpoint(candidate_id: str, req: WatchlistAddApiRequest):
    """Add a candidate to the watchlist with monitoring signals."""
    store, _, _, _ = get_discovery_services()
    cand = store.get_by_id(candidate_id)
    if not cand:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    entry = store.add_to_watchlist(candidate_id, reason=req.reason, signals=req.signals)
    return entry.model_dump() if hasattr(entry, "model_dump") else entry.__dict__


@app.get("/api/sales/watchlist", tags=["Phase10-Candidates"])
def list_watchlist_endpoint():
    """List active watchlist candidates."""
    store, registry, _, _ = get_discovery_services()
    bridge = _Phase10ConsoleBridge(store=store, registry=registry)
    entries = bridge.get_watchlist_summary()
    return {"total": len(entries), "watchlist": entries}


@app.get("/api/sales/sources", tags=["Phase10-Discovery"])
def list_sources_endpoint(enabled_only: bool = False):
    """List all registered discovery sources with real-time health metrics and credential status."""
    _, registry, _, _ = get_discovery_services()
    sources = registry.list_sources(enabled_only=enabled_only)
    health = registry.get_health_summary()
    res = []
    for s in sources:
        h = health.get(s.id, health.get(s.name, {}))
        d = s.to_dict()
        d["health"] = h
        res.append(d)
    return {"total": len(res), "sources": res}


@app.get("/api/sales/sources/export", tags=["Phase10-Discovery"])
def export_sources_endpoint(format: str = "json"):
    """Export discovery source configurations with zero secrets."""
    from fastapi.responses import Response
    _, registry, _, _ = get_discovery_services()
    exported_str = registry.export_sources(format=format)
    media_type = "application/x-yaml" if format.lower() == "yaml" else "application/json"
    return Response(content=exported_str, media_type=media_type)


@app.get("/api/sales/sources/{source_id}", tags=["Phase10-Discovery"])
def get_source_endpoint(source_id: str):
    """Get single source configuration and health."""
    _, registry, _, _ = get_discovery_services()
    s = registry.get_source(source_id)
    if not s:
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found")
    health = registry.get_health_summary().get(s.id, {})
    d = s.to_dict()
    d["health"] = health
    return d


@app.post("/api/sales/sources", tags=["Phase10-Discovery"])
async def create_source_endpoint(request: Request):
    """Create a new discovery source with taxonomy and URL validation."""
    _, registry, _, _ = get_discovery_services()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    payload_str = json.dumps(payload)
    forbidden_tokens = ["sk-", "Bearer ", "password", "api_secret", "client_secret"]
    for tok in forbidden_tokens:
        if tok in payload_str:
            raise HTTPException(status_code=400, detail=f"Source configuration payload must not contain secrets or credentials: '{tok}'")

    try:
        sc = registry.register_source(payload)
        return sc.to_dict()
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@app.post("/api/sales/sources/{source_id}/update", tags=["Phase10-Discovery"])
async def update_source_endpoint(source_id: str, request: Request):
    """Update an existing discovery source."""
    _, registry, _, _ = get_discovery_services()
    if not registry.get_source(source_id):
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    payload_str = json.dumps(payload)
    forbidden_tokens = ["sk-", "Bearer ", "password", "api_secret", "client_secret"]
    for tok in forbidden_tokens:
        if tok in payload_str:
            raise HTTPException(status_code=400, detail=f"Source configuration payload must not contain secrets or credentials: '{tok}'")

    try:
        sc = registry.update_source(source_id, payload)
        return sc.to_dict()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@app.post("/api/sales/sources/{source_id}/enable", tags=["Phase10-Discovery"])
def enable_source_endpoint(source_id: str):
    """Enable a discovery source."""
    _, registry, _, _ = get_discovery_services()
    try:
        sc = registry.enable_source(source_id)
        return {"status": "enabled", "source_id": source_id, "source": sc.to_dict()}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found")


@app.post("/api/sales/sources/{source_id}/disable", tags=["Phase10-Discovery"])
def disable_source_endpoint(source_id: str):
    """Disable a discovery source."""
    _, registry, _, _ = get_discovery_services()
    try:
        sc = registry.disable_source(source_id)
        return {"status": "disabled", "source_id": source_id, "source": sc.to_dict()}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found")


@app.post("/api/sales/sources/{source_id}/test", tags=["Phase10-Discovery"])
def test_source_endpoint(source_id: str):
    """Safely test connection and availability of a discovery source."""
    _, registry, _, _ = get_discovery_services()
    res = registry.test_source(source_id)
    if res.get("status") == "NOT_AVAILABLE" and "not found" in res.get("error", "").lower():
        raise HTTPException(status_code=404, detail=res.get("error"))
    return res


@app.post("/api/sales/sources/import", tags=["Phase10-Discovery"])
async def import_source_config_endpoint(request: Request):
    """Import or reload source configuration with taxonomy and secrets validation."""
    _, registry, _, _ = get_discovery_services()
    try:
        payload = await request.json()
    except Exception:
        payload = None

    if not payload:
        registry._load_configs()
        return {"status": "reloaded", "total_sources": len(registry.sources)}

    # Check for secrets or token leakage in payload
    payload_str = json.dumps(payload)
    forbidden_tokens = ["sk-", "Bearer ", "password", "api_secret", "client_secret"]
    for tok in forbidden_tokens:
        if tok in payload_str:
            raise HTTPException(status_code=400, detail=f"Source configuration payload must not contain secrets or credentials: '{tok}'")

    sources_list = payload.get("sources", [payload] if "id" in payload or "name" in payload else [])
    registered = []
    for s_dict in sources_list:
        if isinstance(s_dict, dict) and ("id" in s_dict or "name" in s_dict):
            try:
                sc = registry.register_source(s_dict)
                registered.append(sc.id)
            except ValueError as ve:
                raise HTTPException(status_code=400, detail=str(ve))

    return {"status": "imported", "registered_sources": registered, "total_sources": len(registry.sources)}


@app.post("/api/sales/history/import", tags=["Phase10-Historical"])
def import_historical_data_endpoint(req: HistoricalImportApiRequest):
    """Import historical spreadsheet (CSV/XLSX) with idempotency, root restriction, and safety guards."""
    store, _, _, _ = get_discovery_services()
    importer = _HistoricalImporter(store=store)

    # Path traversal protection: resolve path and verify within allowed roots
    raw_path_str = req.file_path.strip()
    if not raw_path_str:
        raise HTTPException(status_code=400, detail="file_path cannot be empty")

    base_dir = Path(__file__).resolve().parent.parent
    try:
        resolved_path = Path(raw_path_str).resolve()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid file path")

    # Allowed roots: workspace base directory or data directory
    allowed_roots = [base_dir.resolve(), (base_dir / "data").resolve()]
    is_allowed = False
    for root in allowed_roots:
        try:
            resolved_path.relative_to(root)
            is_allowed = True
            break
        except ValueError:
            continue

    if not is_allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Access denied: file_path must reside within repository or data directory. Path traversal outside root is forbidden."
        )

    if not resolved_path.exists():
        raise HTTPException(status_code=404, detail=f"File {req.file_path} not found")

    if resolved_path.suffix.lower() == ".csv":
        records = importer.parse_csv(resolved_path)
        is_lead_res = False
    elif resolved_path.suffix.lower() in (".xlsx", ".xlsm"):
        records = importer.parse_xlsx(resolved_path)
        is_lead_res = importer.is_lead_research_workbook(resolved_path)
    else:
        raise HTTPException(status_code=400, detail="Only CSV and XLSX files are supported")

    if is_lead_res:
        result = importer.import_lead_research_records(records, source_file_name=resolved_path.name)
    else:
        result = importer.import_records(records)
    return {
        "status": "completed",
        "file": resolved_path.name,
        "rows_read": result.total_rows_read,
        "records_parsed": result.records_parsed,
        "companies_created": result.companies_created,
        "companies_updated": result.companies_updated,
        "contacts_extracted": result.contacts_extracted,
        "duplicates_skipped": result.duplicates_skipped,
        "errors": result.errors,
    }


def create_app(
    *,
    db_runtime_config: Optional[DatabaseRuntimeConfig] = None,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    repo_root: Optional[Union[str, os.PathLike[str]]] = None,
    require_existing_db: bool = True,
) -> FastAPI:
    """
    Trusted internal FastAPI application composition factory (DB-FINAL-B5B).

    - Default (`create_app()` with no arguments): preserves legacy application
      behavior identical to `uvicorn backend.main:app`.
    - Explicit centralized composition (`db_runtime_config` or `db_mode` set to
      `CENTRALIZED_OPERATIONAL`): binds an app-owned `DatabaseRuntimeConfigHolder`
      validated during lifespan startup before storage initialization and propagated
      across authentication, discovery, sending, inbox, analytics, console, and
      direct Mail-Ops routes.
    """
    from backend.operator_auth import require_authenticated_operator

    spec: Optional[Dict[str, Any]] = None
    if db_runtime_config is not None:
        if not isinstance(db_runtime_config, DatabaseRuntimeConfig):
            raise TypeError(
                "db_runtime_config must be a DatabaseRuntimeConfig or None, "
                f"not {type(db_runtime_config).__name__}"
            )
        if db_runtime_config.policy is not ResolutionPolicy.CENTRALIZED_OPERATIONAL:
            raise ValueError(
                "create_app centralized composition requires ResolutionPolicy.CENTRALIZED_OPERATIONAL, "
                f"got {db_runtime_config.policy.value!r}."
            )
        if db_path is not None or db_mode is not None or protected_roots is not None or repo_root is not None:
            raise ValueError(
                "Cannot combine db_runtime_config with separate db_path/db_mode/protected_roots/repo_root."
            )
        spec = {
            "config": db_runtime_config,
            "require_existing_db": bool(require_existing_db),
        }
    elif db_mode is not None:
        if db_mode is ResolutionPolicy.CENTRALIZED_OPERATIONAL or db_mode is BackendDbMode.CENTRALIZED_OPERATIONAL:
            selected_policy = ResolutionPolicy.CENTRALIZED_OPERATIONAL
        elif isinstance(db_mode, (ResolutionPolicy, BackendDbMode)):
            raise ValueError(
                "create_app centralized composition requires CENTRALIZED_OPERATIONAL, "
                f"got {db_mode.value!r}."
            )
        else:
            raise TypeError(
                f"db_mode must be ResolutionPolicy, BackendDbMode, or None, not {type(db_mode).__name__}"
            )
        spec = {
            "db_path": db_path,
            "policy": selected_policy,
            "protected_roots": protected_roots,
            "repo_root": repo_root,
            "require_existing_db": bool(require_existing_db),
        }
    elif db_path is not None or protected_roots is not None or repo_root is not None:
        raise ValueError(
            "Explicit db_path/protected_roots/repo_root in create_app requires explicit "
            "db_runtime_config or db_mode=CENTRALIZED_OPERATIONAL."
        )

    instance = FastAPI(
        title=app.title,
        description=app.description,
        version=app.version,
        lifespan=lifespan,
    )
    instance.state.db_runtime_holder = DatabaseRuntimeConfigHolder()
    instance.state.db_runtime_spec = spec
    instance.state.db_runtime_started = False
    instance.state.db_runtime_failed = None

    instance.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    instance.middleware("http")(operator_security_middleware)

    instance.include_router(sales_ui_router)
    instance.include_router(sales_inbox_api_router)
    instance.include_router(sales_analytics_api_router)

    included_keys = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", ()) or ()))
        for r in instance.router.routes
    }
    builtin_doc_paths = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    for route in app.router.routes:
        r_path = getattr(route, "path", None)
        if r_path in builtin_doc_paths:
            continue
        r_key = (r_path, frozenset(getattr(route, "methods", ()) or ()))
        if r_key in included_keys:
            continue
        instance.router.routes.append(route)

    instance.dependency_overrides[require_authenticated_operator] = _require_authenticated_operator_runtime
    return instance


OPERATIONAL_DB_PATH_ENV_VAR = "SALESAI_OPERATIONAL_DB_PATH"


def create_centralized_operational_app() -> FastAPI:
    """
    Explicit zero-argument ASGI factory for centralized operational HTTP startup.

    Intended for Uvicorn ``--factory`` / ``factory=True`` launch paths
    (``backend.main:create_centralized_operational_app``). Always activates
    ``ResolutionPolicy.CENTRALIZED_OPERATIONAL`` with ``require_existing_db=True``
    and never falls back to the legacy module-level ``app``.
    """
    explicit_db_path = os.environ.get(OPERATIONAL_DB_PATH_ENV_VAR)
    return create_app(
        db_path=explicit_db_path,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        require_existing_db=True,
    )

