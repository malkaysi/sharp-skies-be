import ctypes
import gc
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
import cv2
from botocore.exceptions import ClientError

from app.services.stack_pipeline import run_stack

# Lambda's root logger already has a handler; it just defaults to WARNING.
logging.getLogger().setLevel(logging.INFO)
logger = logging.getLogger(__name__)

# Match Render for the parity check — threading gets re-tested in M8.
cv2.setNumThreads(1)

BUCKET = os.environ["STACK_BUCKET"]
TABLE = os.environ["STACK_JOBS_TABLE"]
# Current RSS above this after a job recycles the environment (M4.5).
# Jobs peak ~540MB, so crossing it means memory is being left behind.
RSS_LIMIT_MB = int(os.environ.get("RSS_LIMIT_MB", "1024"))
# Keep in sync with the function's timeout: a `processing` job older than
# this can't have a live run, so a retry may reclaim it (see _claim_job).
JOB_TIMEOUT_S = 300

# Created once per container and reused across warm invocations.
s3 = boto3.client("s3")
sqs = boto3.client("sqs")
table = boto3.resource("dynamodb").Table(TABLE)


def handler(event, context):
    """Entry point for SQS-triggered and manual invocations.

    SQS event: {"Records": [{"body": "{\"job_id\": \"...\"}"}, ...]} —
    the event source mapping uses batch size 1, so there is one record.
    Manual test invoke: {"job_id": "..."}.

    Errors that retrying can't fix (bad video, missing job or upload) mark
    the job `failed` and return normally, so SQS deletes the message.
    Anything else is re-raised: SQS makes the message visible again,
    retries it, and moves it to the DLQ after maxReceiveCount attempts.

    After every job, the memory guard may recycle the environment (see
    `_recycle_if_over_limit`).
    """
    if "Records" not in event:
        return _run_guarded(event["job_id"], record=None)

    results = []
    for record in event["Records"]:
        job_id = json.loads(record["body"])["job_id"]
        logger.info(
            "job %s: message %s, receive count %s",
            job_id,
            record.get("messageId"),
            record.get("attributes", {}).get("ApproximateReceiveCount"),
        )
        results.append(_run_guarded(job_id, record))
    return results


def _run_guarded(job_id: str, record: dict | None) -> dict:
    logger.info("job %s: rss before %s MB", job_id, _current_rss_mb())
    try:
        result = process_job(job_id)
    except Exception:
        # Don't delete the message — SQS should retry this job as usual,
        # just in a fresh environment if this one is over the limit.
        _recycle_if_over_limit(job_id, record=None)
        raise
    _recycle_if_over_limit(job_id, record)
    return result


def process_job(job_id: str) -> dict:
    """Stack one uploaded video for a job.

    Filename and top_percent come from the job's `stack_jobs` row. Input
    is uploads/{job_id}{ext}, output is results/{job_id}.png.
    """
    job = table.get_item(Key={"job_id": job_id}).get("Item")
    if job is None:
        # Nothing to update and retrying won't help.
        logger.error("job not found: %s", job_id)
        return {"job_id": job_id, "status": "failed", "error": "job not found"}
    if not _claim_job(job_id):
        return {"job_id": job_id, "status": job.get("status"), "skipped": True}

    filename = job["filename"]
    top_percent = float(job.get("top_percent", 0))
    ext = os.path.splitext(filename)[1].lower()
    upload_key = f"uploads/{job_id}{ext}"
    result_key = f"results/{job_id}.png"
    local_path = f"/tmp/{job_id}{ext}"

    try:
        t0 = time.time()
        try:
            s3.download_file(BUCKET, upload_key, local_path)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey"):
                raise
            # Upload never arrived — retrying won't make it appear.
            error = "uploaded video not found"
            _update_job(job_id, status="failed", error=error, finished_at=_now())
            return {"job_id": job_id, "status": "failed", "error": error}
        download_ms = _ms_since(t0)

        t0 = time.time()
        with open(local_path, "rb") as f:
            data = f.read()
        png, stats = run_stack(
            data,
            filename,
            top_percent,
            on_phase=lambda phase, **selection: _set_phase(job_id, phase, **selection),
        )
        stack_ms = _ms_since(t0)
    except ValueError as e:
        # Unreadable/unsupported video — a user error, not worth retrying.
        _update_job(job_id, status="failed", error=str(e), finished_at=_now())
        return {"job_id": job_id, "status": "failed", "error": str(e)}
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)

    _set_phase(job_id, "uploading")
    t0 = time.time()
    s3.put_object(Bucket=BUCKET, Key=result_key, Body=png, ContentType="image/png")
    upload_ms = _ms_since(t0)

    _update_job(
        job_id,
        status="done",
        result_key=result_key,
        finished_at=_now(),
        frames_total=stats["frames_total"],
        frames_selected=stats["frames_selected"],
        top_percent_actual=stats["top_percent"],
        quality_curve=stats["quality_curve"],
        elapsed_ms=stats["elapsed_ms"],
        phase_ms={"download": download_ms, "stack": stack_ms, "upload": upload_ms},
    )
    return {"job_id": job_id, "status": "done", "result_key": result_key, **stats}


def _claim_job(job_id: str) -> bool:
    """Atomically move the job to `processing`; False if another run owns it.

    SQS delivers at least once, and the API could start a job twice, so two
    runs for one job can arrive — even at the same time. A conditional
    write lets exactly one of them in. Claimable states:
    - `queued`: the normal case.
    - `processing` that started over JOB_TIMEOUT_S ago: that run can't still
      be alive, so this is SQS retrying after a crash (OOM, timeout,
      re-raised error). Without this the retry would skip and the job would
      stay `processing` forever.
    Everything else is skipped: `done` and `failed` are final (to retry a
    failed job, set it back to `queued`), and a recent `processing` means
    another run is working on it right now.
    """
    now = datetime.now(timezone.utc)
    stale_before = (now - timedelta(seconds=JOB_TIMEOUT_S)).isoformat()
    try:
        table.update_item(
            Key={"job_id": job_id},
            UpdateExpression=(
                "SET #status = :processing, #phase = :downloading, "
                "#started_at = :now, #updated_at = :now"
            ),
            ConditionExpression=(
                "#status = :queued OR (#status = :processing AND #started_at < :stale_before)"
            ),
            ExpressionAttributeNames={
                "#status": "status",
                "#phase": "phase",
                "#started_at": "started_at",
                "#updated_at": "updated_at",
            },
            ExpressionAttributeValues={
                ":processing": "processing",
                ":downloading": "downloading",
                ":queued": "queued",
                ":now": now.isoformat(),
                ":stale_before": stale_before,
            },
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        old = e.response.get("Item", {})
        logger.info(
            "job %s: not claimable (status %s, started_at %s), skipping",
            job_id,
            _attr(old, "status"),
            _attr(old, "started_at"),
        )
        return False
    return True


def _set_phase(job_id: str, phase: str, **fields) -> None:
    """Report progress within `processing` for the frontend's poll.

    Phases, in order: downloading (set by the claim), scoring,
    aligning_stacking, encoding (from run_stack), uploading. The last one
    stays on the row after `done` / `failed`, which shows where a failed job
    stopped. `fields` are written in the same update: aligning_stacking
    brings the selection (frames_total, frames_selected, quality_curve).
    Best effort: a failed write shouldn't fail a working job.
    """
    logger.info("job %s: phase %s", job_id, phase)
    try:
        _update_job(job_id, phase=phase, **fields)
    except Exception:
        logger.warning("job %s: couldn't record phase %s", job_id, phase, exc_info=True)


def _attr(item: dict, name: str):
    # ALL_OLD on a failed condition comes back in low-level form: {"S": "..."}.
    value = item.get(name)
    return next(iter(value.values())) if isinstance(value, dict) else value


def _recycle_if_over_limit(job_id: str, record: dict | None) -> None:
    """Memory guard for warm environments (M4.5).

    Lambda reuses the same Python process for the next job, so memory left
    behind by one job carries into the next. If current RSS is over
    RSS_LIMIT_MB, try to give memory back; if that isn't enough, end the
    process so Lambda starts the next job in a fresh environment.

    With a successful job's SQS record, the message is deleted first: the
    exit makes this invocation report an error, and without the delete SQS
    would redeliver it after the visibility timeout (30 min). The `done`
    check in process_job covers the case where the delete fails.
    """
    rss = _current_rss_mb()
    if rss is None:  # no /proc (local runs outside Linux)
        return
    logger.info("job %s: rss after %s MB (limit %s MB)", job_id, rss, RSS_LIMIT_MB)
    if rss <= RSS_LIMIT_MB:
        return

    gc.collect()
    try:
        # glibc keeps freed memory in its heap; this hands it back to the OS.
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except OSError:
        pass
    rss = _current_rss_mb()
    logger.info("job %s: rss after gc + malloc_trim %s MB", job_id, rss)
    if rss <= RSS_LIMIT_MB:
        return

    if record is not None:
        try:
            sqs.delete_message(
                QueueUrl=_queue_url(record["eventSourceARN"]),
                ReceiptHandle=record["receiptHandle"],
            )
        except Exception:
            logger.exception("job %s: couldn't delete message before recycling", job_id)
    logger.warning(
        "job %s: rss %s MB still over %s MB, recycling environment", job_id, rss, RSS_LIMIT_MB
    )
    logging.shutdown()  # flush logs; os._exit skips normal cleanup
    os._exit(0)


def _current_rss_mb() -> int | None:
    """Current resident memory — not the ru_maxrss high-water mark."""
    try:
        with open("/proc/self/statm") as f:
            resident_pages = int(f.read().split()[1])
    except OSError:
        return None
    return resident_pages * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)


def _queue_url(queue_arn: str) -> str:
    # arn:aws:sqs:{region}:{account}:{name} -> https://sqs.{region}.amazonaws.com/{account}/{name}
    _, _, _, region, account, name = queue_arn.split(":")
    return f"https://sqs.{region}.amazonaws.com/{account}/{name}"


def _update_job(job_id: str, **fields) -> None:
    fields["updated_at"] = _now()
    # Placeholders for every name, since some fields (e.g. `status`) are
    # DynamoDB reserved words.
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
        ExpressionAttributeNames={f"#{k}": k for k in fields},
        ExpressionAttributeValues={f":{k}": _to_dynamo(v) for k, v in fields.items()},
    )


def _to_dynamo(value):
    # boto3's DynamoDB resource rejects Python floats; numbers must be Decimal.
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms_since(t0: float) -> int:
    return int((time.time() - t0) * 1000)
