import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from api_limits import V2Limits
from api_security import RequestBodyLimitMiddleware, SessionCookieMiddleware
from api_v2 import BODY_LIMITS, create_store, router as v2_router
from gemini_client import GenerationDeadlineExceeded, deadline, get_sync_deadline_seconds
from orchestrator import GENERATION_FAILED_MESSAGE, QUOTA_EXCEEDED_MESSAGE, Orchestrator, log_generation_failure, public_error_message
from pipeline_v2 import create_v2_jobs
from schemas import GenerateNpcRequest

SYNC_DEADLINE_MESSAGE = (
    "Synchronous generation exceeded the server time limit. Use POST /api/v1/generation-jobs for long generations."
)
app = FastAPI(title="XPRIZE NPC Multi-Agent Server")
orchestrator = Orchestrator()
# Loaded after Orchestrator, which reads .env.
app.state.v2_store = create_store(orchestrator.persist_generations)
app.state.v2_limits = V2Limits.from_env()
app.state.v2_jobs = create_v2_jobs(orchestrator, lambda: app.state.v2_store)
BASE_DIR = Path(__file__).resolve().parent
MAX_REQUEST_BODY_BYTES = max(1, int(os.getenv("MAX_REQUEST_BODY_BYTES", "65536")))
SESSION_SECRET_CONFIGURED = bool(os.getenv("SESSION_SECRET"))
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "*").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag", "Content-Disposition", "Retry-After"],
)
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES, route_limits=BODY_LIMITS)
app.add_middleware(SessionCookieMiddleware)
app.include_router(v2_router)

PAGE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

DASHBOARD_HEADERS = {
    **PAGE_HEADERS,
    # The existing dashboard still uses inline scripts and styles.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    ),
}

LANDING_HEADERS = {
    **PAGE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
}


@app.get("/")
def landing():
    return FileResponse(BASE_DIR / "landing.html", headers=LANDING_HEADERS)


@app.get("/dashboard")
def dashboard():
    return FileResponse(BASE_DIR / "index.html", headers=DASHBOARD_HEADERS)


@app.get("/static/dashboard.css")
def dashboard_css():
    return FileResponse(
        BASE_DIR / "static" / "dashboard.css",
        media_type="text/css; charset=utf-8",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/static/landing.css")
def landing_css():
    return FileResponse(
        BASE_DIR / "static" / "landing.css",
        media_type="text/css; charset=utf-8",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/static/landing-hero.svg")
def landing_hero():
    return FileResponse(
        BASE_DIR / "static" / "landing-hero.svg",
        media_type="image/svg+xml",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/favicon.svg")
def favicon():
    return FileResponse(
        BASE_DIR / "favicon.svg",
        media_type="image/svg+xml",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/v1/health")
def health():
    result = orchestrator.health_status()
    result["config"]["max_request_body_bytes"] = MAX_REQUEST_BODY_BYTES
    result["config"]["session_secret_configured"] = SESSION_SECRET_CONFIGURED
    result["v2_storage"] = app.state.v2_store.mode
    return result


def _request_owner_id(request: Request) -> str:
    owner_id = getattr(request.state, "owner_id", None)
    if not owner_id:
        raise HTTPException(status_code=500, detail="Browser session is unavailable.")
    return owner_id


def _raise_generation_rejection(rejection: dict) -> None:
    raise HTTPException(
        status_code=429,
        detail=rejection["error"],
        headers={"Retry-After": str(rejection.get("retry_after", 2))},
    )


@app.post("/api/v1/generate")
def generate_npc_assets(body: GenerateNpcRequest, request: Request):
    if not orchestrator.has_model_api_key(body):
        raise HTTPException(
            status_code=503,
            detail="Provide client_api_key or configure GEMINI_API_KEY/GOOGLE_API_KEY before generating NPC assets.",
        )

    owner_id = _request_owner_id(request)
    rejection = orchestrator.try_acquire_generation(owner_id)
    if rejection is not None:
        _raise_generation_rejection({
            **rejection,
            "error": (
                "Generation rate limit exceeded. Please retry after the indicated delay."
                if rejection["reason"] == "rate_limit"
                else "Too many active generations. Please retry after another generation finishes."
            ),
        })
    try:
        with deadline(get_sync_deadline_seconds()):
            return orchestrator.execute_pipeline(body, owner_id=owner_id)
    except GenerationDeadlineExceeded as exc:
        log_generation_failure("Synchronous generation exceeded its deadline", exc, body.client_api_key)
        raise HTTPException(status_code=504, detail=SYNC_DEADLINE_MESSAGE)
    except Exception as exc:
        log_generation_failure("Synchronous generation failed", exc, body.client_api_key)
        message = public_error_message(exc)
        if message == QUOTA_EXCEEDED_MESSAGE:
            raise HTTPException(status_code=429, detail=message)
        status_code = 500 if message == GENERATION_FAILED_MESSAGE else 502
        raise HTTPException(status_code=status_code, detail=message)
    finally:
        orchestrator.release_generation_slot()


@app.post("/api/v1/generation-jobs", status_code=202)
def create_generation_job(body: GenerateNpcRequest, request: Request):
    if not orchestrator.has_model_api_key(body):
        raise HTTPException(
            status_code=503,
            detail="Provide client_api_key or configure GEMINI_API_KEY/GOOGLE_API_KEY before generating NPC assets.",
        )

    job = orchestrator.create_generation_job(body, owner_id=_request_owner_id(request))
    if job.get("status") == "REJECTED":
        _raise_generation_rejection(job)
    return job


@app.get("/api/v1/generation-jobs/{job_id}")
def get_generation_job(job_id: str, request: Request):
    job = orchestrator.get_generation_job(job_id, owner_id=_request_owner_id(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return job


@app.get("/api/v1/generations")
def list_generations(request: Request):
    return {"generations": orchestrator.list_generations(owner_id=_request_owner_id(request))}


@app.get("/api/v1/generations/{generation_id}")
def get_generation(generation_id: str, request: Request):
    generation = orchestrator.get_generation(generation_id, owner_id=_request_owner_id(request))
    if generation is None:
        raise HTTPException(status_code=404, detail="Generation not found")
    return generation
