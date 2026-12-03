"""Stacking jobs: create -> browser uploads to S3 -> start -> poll.

Replaced the old inline `POST /api/stack` (removed in M6). The video never passes
through this API: the browser uploads it straight to S3 with the presigned
POST from `create_job`, and downloads the PNG with a presigned GET.

Routes are plain `def`: boto3 calls block, and FastAPI runs sync routes in
a worker thread so they don't hold up the event loop.
"""

import logging
import os
import uuid
from contextlib import contextmanager
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.services import stack_jobs
from app.services.stack_jobs import NotConfigured

router = APIRouter()
logger = logging.getLogger(__name__)


class CreateJobRequest(BaseModel):
    filename: str
    top_percent: float = 0.0


@router.post("/jobs")
def create_job(body: CreateJobRequest):
    """Create a job and return where to upload its video.

    Response: {job_id, upload: {url, fields}, max_upload_bytes}. The client
    POSTs a multipart form to `upload.url` with every entry of
    `upload.fields`, then the file as the last field, named `file`. S3
    rejects files over `max_upload_bytes`.
    """
    if not 0.0 <= body.top_percent <= 100.0:
        raise HTTPException(status_code=400, detail="top_percent must be between 0 and 100")
    # Only the base name, capped: it ends up in the download filename.
    filename = os.path.basename(body.filename.replace("\\", "/"))[:200]
    ext = os.path.splitext(filename)[1].lower()
    if ext not in stack_jobs.ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(stack_jobs.ALLOWED_EXTENSIONS))
        raise HTTPException(status_code=400, detail=f"unsupported file type; use {allowed}")

    job_id = str(uuid.uuid4())
    with _aws():
        upload = stack_jobs.create_job(job_id, filename, body.top_percent)
        max_bytes = stack_jobs.settings()["MAX_UPLOAD_BYTES"]
    logger.info("job %s: created for %s", job_id, filename)
    return {"job_id": job_id, "upload": upload, "max_upload_bytes": max_bytes}


@router.post("/jobs/{job_id}/start", status_code=202)
def start_job(job_id: str):
    """Queue an uploaded job for the worker. Safe to call more than once:
    a job that's already queued/processing/done is returned as-is and is
    never sent to the queue again."""
    with _aws():
        job = _require_job(job_id)
        status = job.get("status")
        if status in ("queued", "processing", "done"):
            return JSONResponse({"job_id": job_id, "status": status}, status_code=202)
        if status != "pending_upload":
            raise HTTPException(status_code=409, detail=f"job is {status}; create a new job")
        if not stack_jobs.upload_exists(job_id, job["filename"]):
            raise HTTPException(status_code=409, detail="video hasn't been uploaded yet")

        if not stack_jobs.mark_queued(job_id):
            # Another start call got there first.
            job = _require_job(job_id)
            return JSONResponse({"job_id": job_id, "status": job.get("status")}, status_code=202)
        try:
            stack_jobs.send_to_queue(job_id)
        except Exception:
            logger.exception("job %s: couldn't send to queue", job_id)
            stack_jobs.unmark_queued(job_id)
            raise HTTPException(status_code=502, detail="couldn't queue job; try again") from None

    logger.info("job %s: queued", job_id)
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    """Poll a job. `phase` is set while `processing`, plus the frame
    selection (frames_total, frames_selected, quality_curve) once frames are
    picked; full stats and a short-lived `result_url` once `done`; `error`
    once `failed`."""
    with _aws():
        job = _require_job(job_id)
        status = job.get("status")
        out = {
            "job_id": job_id,
            "status": status,
            "filename": job.get("filename"),
            **{k: job[k] for k in ("created_at", "queued_at", "started_at", "finished_at") if k in job},
        }

        if stack_jobs.is_stale(job):
            # Reported, not written: if SQS's retry later reclaims the job
            # and finishes it, the row still ends up `done`.
            logger.warning("job %s: processing but not updated since %s", job_id, job.get("updated_at"))
            out["status"] = "failed"
            out["error"] = "processing timed out"
        elif status == "processing":
            out["phase"] = job.get("phase")
            # Written with the aligning_stacking phase, once frames are picked.
            if "quality_curve" in job:
                out.update(_selection(job))
        elif status == "done":
            out.update(
                **_selection(job),
                top_percent=_num(job.get("top_percent_actual")),
                elapsed_ms=_num(job.get("elapsed_ms")),
                result_url=stack_jobs.result_url(job),
            )
        elif status == "failed":
            out["error"] = job.get("error", "stacking failed")
    return out


def _require_job(job_id: str) -> dict:
    job = stack_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


def _selection(job: dict) -> dict:
    return {
        "frames_total": _num(job.get("frames_total")),
        "frames_selected": _num(job.get("frames_selected")),
        "quality_curve": [_num(v) for v in job.get("quality_curve", [])],
    }


def _num(value):
    # DynamoDB returns numbers as Decimal, which JSON can't encode.
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


@contextmanager
def _aws():
    """Turn missing AWS config into a 503 instead of a 500 traceback."""
    try:
        yield
    except NotConfigured as e:
        logger.error("stacking jobs unavailable: %s", e)
        raise HTTPException(status_code=503, detail="stacking is not configured") from e
