"""AWS access for stacking jobs: S3 presigning, the SQS queue, `stack_jobs`.

Everything AWS-specific for the `/api/jobs` routes lives here, so the
routes don't care where the API runs. On Render, credentials come from
AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY; on ECS/EC2 boto3 picks up the
task/instance role instead, with no code change.

The stacking itself runs in the worker Lambda, which lives in its own repo,
`sharp-skies-stacker`. Its SPEC.md owns the contract this module follows:
the SQS message ({"job_id"}), the `stack_jobs` fields and the S3 key layout.
Contract changes ship in the worker first, backwards-compatibly.

Clients are created on first use, so the API still starts (and /enhance,
/background keep working) when the AWS settings aren't configured.
"""

import json
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Lambda's function timeout. A `processing` job not updated for longer than
# this (plus a margin) has no live run — see `is_stale`.
JOB_TIMEOUT_S = 300
STALE_MARGIN_S = 60

# Files + job rows expire with the bucket lifecycle rule / table TTL.
RETENTION_S = 7 * 24 * 3600
UPLOAD_URL_EXPIRES_S = 3600  # time allowed to *start* the upload
RESULT_URL_EXPIRES_S = 900

ALLOWED_EXTENSIONS = {".avi", ".ser", ".mov", ".mp4"}


class NotConfigured(RuntimeError):
    pass


@cache
def settings() -> dict:
    names = ["AWS_REGION", "STACK_BUCKET", "STACK_QUEUE_URL", "STACK_JOBS_TABLE"]
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise NotConfigured(f"missing env vars: {', '.join(missing)}")
    s = {n: os.environ[n] for n in names}
    # The Lambda reads the whole upload into memory (4GB function), so keep
    # this well under that. Override with MAX_UPLOAD_MB.
    s["MAX_UPLOAD_BYTES"] = int(os.getenv("MAX_UPLOAD_MB", "500")) * 1024 * 1024
    return s


@cache
def _s3():
    # SigV4 + virtual-hosted style gives a regional URL
    # (bucket.s3.us-east-2.amazonaws.com), which avoids a redirect that
    # browsers won't follow on a CORS upload.
    return boto3.client(
        "s3",
        region_name=settings()["AWS_REGION"],
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


@cache
def _sqs():
    return boto3.client("sqs", region_name=settings()["AWS_REGION"])


@cache
def _table():
    s = settings()
    return boto3.resource("dynamodb", region_name=s["AWS_REGION"]).Table(s["STACK_JOBS_TABLE"])


def upload_key(job_id: str, filename: str) -> str:
    # Must match the worker: uploads/{job_id}{ext}.
    return f"uploads/{job_id}{os.path.splitext(filename)[1].lower()}"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def create_job(job_id: str, filename: str, top_percent: float) -> dict:
    now = now_iso()
    _table().put_item(
        Item={
            "job_id": job_id,
            "status": "pending_upload",
            "filename": filename,
            "top_percent": Decimal(str(top_percent)),
            "created_at": now,
            "updated_at": now,
            "expires_at": int(time.time()) + RETENTION_S,
        },
        # uuid4 collisions don't happen, but never overwrite a job.
        ConditionExpression="attribute_not_exists(job_id)",
    )
    s = settings()
    # A presigned POST (not PUT) so S3 itself enforces the size limit.
    return _s3().generate_presigned_post(
        Bucket=s["STACK_BUCKET"],
        Key=upload_key(job_id, filename),
        Conditions=[["content-length-range", 1, s["MAX_UPLOAD_BYTES"]]],
        ExpiresIn=UPLOAD_URL_EXPIRES_S,
    )


def get_job(job_id: str) -> dict | None:
    return _table().get_item(Key={"job_id": job_id}).get("Item")


def upload_exists(job_id: str, filename: str) -> bool:
    try:
        _s3().head_object(Bucket=settings()["STACK_BUCKET"], Key=upload_key(job_id, filename))
    except ClientError as e:
        # Without s3:ListBucket (deliberately not granted), S3 answers HEAD
        # on a missing key with 403, not 404, so callers can't probe which
        # keys exist. The API user has GetObject on uploads/*, so a 403 here
        # can only mean the object isn't there.
        if e.response.get("Error", {}).get("Code") in ("403", "404", "NoSuchKey", "NotFound"):
            return False
        raise
    return True


def mark_queued(job_id: str) -> bool:
    """pending_upload -> queued, atomically. False if it wasn't pending_upload,
    so a double-clicked or retried start can't queue the job twice."""
    now = now_iso()
    return _conditional_status(
        job_id,
        expected="pending_upload",
        new="queued",
        extra={"queued_at": now, "updated_at": now},
    )


def unmark_queued(job_id: str) -> None:
    """Undo mark_queued when the SQS send failed, so the client can retry."""
    _conditional_status(
        job_id, expected="queued", new="pending_upload", extra={"updated_at": now_iso()}
    )


def send_to_queue(job_id: str) -> None:
    _sqs().send_message(
        QueueUrl=settings()["STACK_QUEUE_URL"], MessageBody=json.dumps({"job_id": job_id})
    )


def result_url(job: dict) -> str:
    stem = os.path.splitext(job.get("filename", "result"))[0]
    return _s3().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": settings()["STACK_BUCKET"],
            "Key": job["result_key"],
            "ResponseContentDisposition": f'attachment; filename="{stem}_stacked.png"',
        },
        ExpiresIn=RESULT_URL_EXPIRES_S,
    )


def is_stale(job: dict) -> bool:
    """A `processing` job the worker stopped updating: it crashed or timed out.

    Only `processing` — a `queued` job can legitimately wait minutes behind
    the concurrency cap. The worker writes `updated_at` on every phase, so a
    live run never goes JOB_TIMEOUT_S without an update.
    """
    if job.get("status") != "processing" or not job.get("updated_at"):
        return False
    updated = datetime.fromisoformat(job["updated_at"])
    return (datetime.now(UTC) - updated).total_seconds() > JOB_TIMEOUT_S + STALE_MARGIN_S


def _conditional_status(job_id: str, expected: str, new: str, extra: dict) -> bool:
    fields = {"status": new, **extra}
    try:
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
            ConditionExpression="#status = :expected",
            ExpressionAttributeNames={f"#{k}": k for k in fields},
            ExpressionAttributeValues={
                **{f":{k}": v for k, v in fields.items()},
                ":expected": expected,
            },
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True
