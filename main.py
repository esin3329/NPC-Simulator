import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from orchestrator import GENERATION_FAILED_MESSAGE, ActiveJobLimitError, Orchestrator, public_error_message
from schemas import ExportBundleRequest, GenerateNpcRequest
from unity_export import ExportError, ExportTooLargeError, build_unity_export

logger = logging.getLogger("npc_simulator")
app = FastAPI(title="XPRIZE NPC Multi-Agent Server")
orchestrator = Orchestrator()
BASE_DIR = Path(__file__).resolve().parent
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
    expose_headers=["Content-Disposition"],
)

@app.get("/")
def dashboard():
    return FileResponse(BASE_DIR / "index.html")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(BASE_DIR / "favicon.svg", media_type="image/svg+xml")


@app.get("/api/v1/health")
def health():
    return orchestrator.health_status()


@app.post("/api/v1/generate")
def generate_npc_assets(body: GenerateNpcRequest):
    if not orchestrator.has_model_api_key(body):
        raise HTTPException(
            status_code=503,
            detail="Provide client_api_key or configure GEMINI_API_KEY/GOOGLE_API_KEY before generating NPC assets.",
        )

    try:
        return orchestrator.run_pipeline_with_limit(body)
    except ActiveJobLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except Exception as exc:
        logger.exception("Synchronous generation failed")
        message = public_error_message(exc)
        status_code = 502 if message != GENERATION_FAILED_MESSAGE else 500
        raise HTTPException(status_code=status_code, detail=message)


@app.post("/api/v1/generation-jobs", status_code=202)
def create_generation_job(body: GenerateNpcRequest):
    if not orchestrator.has_model_api_key(body):
        raise HTTPException(
            status_code=503,
            detail="Provide client_api_key or configure GEMINI_API_KEY/GOOGLE_API_KEY before generating NPC assets.",
        )

    job = orchestrator.create_generation_job(body)
    if job.get("status") == "REJECTED":
        raise HTTPException(status_code=429, detail=job["error"])
    return job


@app.get("/api/v1/generation-jobs/{job_id}")
def get_generation_job(job_id: str):
    job = orchestrator.get_generation_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return job


@app.get("/api/v1/generations")
def list_generations():
    return {"generations": orchestrator.list_generations()}


@app.get("/api/v1/generations/{generation_id}")
def get_generation(generation_id: str):
    generation = orchestrator.get_generation(generation_id)
    if generation is None:
        raise HTTPException(status_code=404, detail="Generation not found")
    return generation


def _unity_zip_response(bundle: dict) -> Response:
    try:
        filename, content = build_unity_export(bundle)
    except ExportTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except ExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/v1/generations/{generation_id}/export.zip")
def export_generation(generation_id: str):
    generation = orchestrator.get_generation(generation_id)
    if generation is None:
        raise HTTPException(status_code=404, detail="Generation not found")
    return _unity_zip_response(generation)


@app.post("/api/v1/export.zip")
def export_bundle(body: ExportBundleRequest):
    """Export a bundle held by the client, for deployments that do not store generations."""
    return _unity_zip_response(body.model_dump())
