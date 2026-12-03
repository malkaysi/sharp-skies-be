# Stack Worker (Lambda)

Runs the video-stacking pipeline (`app/services/video_reader_service.py`,
`quality_service.py`, `alignment_service.py`, `stack_service.py`,
`image_io.py`) as a container-image Lambda function, instead of inline in
the FastAPI `/stack` route.

Status: M1–M5 done — the API's `/api/jobs` endpoints (on Render) create
jobs, hand out presigned S3 upload/download URLs and queue jobs; the
`stack-jobs` SQS queue triggers this function, which reports progress
phases and has a memory guard + job claim. M6 (frontend + cutover) in progress: the frontend uses the job API locally, not deployed yet. See SPEC.md, "Where we
left off".

## Why this exists

The `/stack` route in the main API does 30s-2min of CPU/memory-heavy video
processing per request. That doesn't fit a synchronous web request well
(see the OOM/segfault history on that route). This Lambda is the eventual
target for that work: triggered by SQS, reads the uploaded video from S3,
runs the same pipeline, writes the result back to S3.

## Status of the pieces

- [x] Hello-world handler, Dockerfile, tested locally via the Lambda Runtime
      Interface Emulator (`docker run -p 9000:8080` + curl invoke) — confirmed
      the AWS Lambda base image, our handler shape, and a real invocation
      round-trip all work
- [x] Handler that runs the actual pipeline against a local test file
- [x] S3 bucket + IAM role (plus DynamoDB, ECR, budget — see SPEC.md)
- [x] Deployed to Lambda, manually invoked against a real test video
- [x] SQS wired in front of it (`stack-jobs` + DLQ `stack-jobs-dlq`)
- [x] `/api/jobs` endpoints (M5) enqueue jobs; `/stack` route removed in M6

## Changing the concurrency cap

The SQS trigger runs at most **25** jobs at once. Jobs beyond that wait on
the queue (status `queued`) and start as slots free up — they are not
rejected, retried or sent to the DLQ. The cap bounds how fast Lambda can
spend money, not the total: worst case ≈ cap × 4GB × 3600s per hour, about
**$0.19/hour per slot** on arm64 at 4096MB (25 ≈ $5/hour).

The cap lives on the event source mapping, not the function. Its UUID:

```bash
aws lambda list-event-source-mappings --function-name stack-worker --region us-east-2 \
  --query 'EventSourceMappings[].{UUID:UUID,State:State,MaxConcurrency:ScalingConfig.MaximumConcurrency}'
```

(currently `b1952d5a-5a58-4076-bfbd-1fd60d0b3dd0`). Change it — minimum 2:

```bash
aws lambda update-event-source-mapping --uuid b1952d5a-5a58-4076-bfbd-1fd60d0b3dd0 \
  --region us-east-2 --scaling-config MaximumConcurrency=50
```

Takes effect within a minute; jobs already running aren't affected. Re-run
the list command to confirm.

To **pause** all stacking (e.g. a runaway bill), disable the trigger instead.
Messages stay on the queue (up to 4 days, the queue's default retention)
and run once it's re-enabled:

```bash
aws lambda update-event-source-mapping --uuid b1952d5a-5a58-4076-bfbd-1fd60d0b3dd0 --region us-east-2 --no-enabled
aws lambda update-event-source-mapping --uuid b1952d5a-5a58-4076-bfbd-1fd60d0b3dd0 --region us-east-2 --enabled
```

Don't use the function's **reserved concurrency** as the cap: throttled
invokes still count as SQS receives, so a burst can push jobs that never ran
into the DLQ (see SPEC.md, "Lambda configuration").

When you change the cap, also update:
- SPEC.md — the cap in "Lambda configuration" and "Where we left off".
- The frontend's max polling wait (M6), which has to cover queue time: the
  last job in a burst of N waits about N ÷ cap × 40s.
