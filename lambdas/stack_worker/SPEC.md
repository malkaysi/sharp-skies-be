# Stack Worker Spec

Move the video-stacking pipeline out of the FastAPI `/api/stack` route and into
an SQS-triggered container Lambda, so heavy jobs run in isolation and many
users can stack videos at the same time.

## Where we left off (2026-12-02)

**Done:** M0 and M1. The real pipeline runs in the Lambda container locally
(branch `lambda-m1`). `run_stack()` in `app/services/stack_pipeline.py` is
shared by the Render route and the Lambda handler. Local results (Mac,
`--memory=2g`):

| Video | Frames (scored / selected) | Time | Peak RSS (fresh process) |
|---|---|---|---|
| `moon2.mp4` 22.4MB | 237 / 47 (matches Render) | 15.5s | 461MB |
| `IMG_2036.MOV` 5.7MB HEVC | 316 / 63 | 21.5s | 543MB — can never fit Render's 512MB |

Also verified: a local request to `/api/stack` through the refactored route
(frontend → uvicorn, `moon2.mp4`: 237/47 frames, 200 OK, same response shape).

How to run it locally: see "Running the worker locally" below.

**Done: M2 — AWS resources** (2026-11-02, region `us-east-2`, account
`277775957682`). Mix of CLI and console; all verified with the CLI.

| Resource | Details | Identifier |
|---|---|---|
| S3 bucket | Public access blocked, SSE-S3, lifecycle `expire-job-files` = 7 days | `sharp-skies-stack-277775957682` |
| DynamoDB `stack_jobs` | PK `job_id` (String), on-demand, TTL on `expires_at` | `arn:aws:dynamodb:us-east-2:277775957682:table/stack_jobs` |
| ECR `stack-worker` | Mutable tags, AES256 | `277775957682.dkr.ecr.us-east-2.amazonaws.com/stack-worker` |
| IAM role `stack-worker-role` | Trusts `lambda.amazonaws.com`; `AWSLambdaBasicExecutionRole` + inline `stack-worker-access` (S3 GetObject `uploads/*`, PutObject `results/*`; DynamoDB GetItem/UpdateItem on `stack_jobs`) | `arn:aws:iam::277775957682:role/stack-worker-role` |
| Budget alert | Monthly cost budget, $15 | `Monthly Budget` |

Retention decided: 7 days (open question 4). SQS permissions get added to the
role in M4; S3 CORS in M5.

**Done: M3 — deployed, manually invoked** (2026-11-03). Handler reads
`{job_id}`, pulls the video from S3, runs `run_stack`, writes the PNG to
`results/` and updates the job row. Image `stack-worker:m3` pushed to ECR; function
`stack-worker` created (arm64, 2048MB, 300s timeout, 2GB `/tmp`). Manual test
runs on real Lambda:

| Video | Frames | Duration (billed) | Scoring | Align + stack | Max Memory Used |
|---|---|---|---|---|---|
| `moon2.mp4` 22.4MB | 237 / 47 ✅ | 31.9s (vs 51s on Render) | 11.2s | 16.9s | 554MB |
| `IMG_2036.MOV` 5.7MB HEVC | 316 / 63 ✅ | 43.7s (OOM on Render) | 19.8s | 21.9s | 554MB (warm container) |

Both result PNGs match the local container output (moon2: pixel-identical;
IMG_2036: same byte size). Job rows have status, stats, timestamps and
`phase_ms` (moon2: download 245ms, stack 28.7s, upload 76ms).

Cost at this size: 2GB × 31.9s ≈ 64 GB-s ≈ $0.00085/job on arm64 (~6,000
jobs/month inside the free tier). Note `cv2.setNumThreads(1)` means the job
uses ~1 vCPU, which Lambda reaches at ~1769MB — memory above that only adds
headroom, not speed, until threading is re-enabled (M8).

**Done: M4 — SQS + DLQ** (2026-11-30). Handler (image `stack-worker:m4`):
it reads the SQS event shape (one record, batch size 1) and still
accepts `{job_id}` for manual console invokes. A bad video, a missing upload
or a missing job row is marked `failed` and returns normally, so the message
is deleted. Any other error re-raises so SQS retries it, then sends it to the
DLQ. Checked offline with mocked S3/DynamoDB.

Account Lambda concurrency quota checked: 1000 in us-east-2, so the
"as low as 10" concern doesn't apply.

Function memory raised to 4096MB (2026-11-30). DLQ `stack-jobs-dlq`
created, 14-day retention
(`arn:aws:sqs:us-east-2:277775957682:stack-jobs-dlq`). Main queue
`stack-jobs` created: visibility timeout 1800s, redrive to the DLQ after
`maxReceiveCount` 2 (`arn:aws:sqs:us-east-2:277775957682:stack-jobs`).
Inline policy `stack-worker-sqs` added to `stack-worker-role`
(ReceiveMessage, DeleteMessage, GetQueueAttributes on `stack-jobs` only).

Image `stack-worker:m4` pushed and deployed (`m3` kept in ECR for
rollback); smoke-tested with a hand-written SQS-shaped event for a
nonexistent job → `job not found`, no error.

Event source mapping created: `stack-jobs` → `stack-worker`, batch size 1,
maximum concurrency 25, Enabled (UUID
`b1952d5a-5a58-4076-bfbd-1fd60d0b3dd0` — needed to change the cap or
disable it).

End-to-end via SQS ✅ (2026-11-30, job `test-m4`, `moon2.mp4`, 4096MB,
warm container): 237 / 47 frames, `done` on receive count 1, Duration
20.4s (stack 20.1s vs 28.7s at 2GB in M3 — likely extra vCPU at 4GB, partly
warm vs cold; measure properly in M8), Max Memory Used 536MB, both queues
empty afterwards.

Corrupt video via SQS ✅ (`test-m4-bad`, 2MB of random bytes): `failed`
with "No frames could be read from video file" in 372ms, receive count 1,
message deleted (not just hidden), DLQ empty.

Test rows `test-m4` / `test-m4-bad` and their S3 objects expire on their
own (7-day TTL and lifecycle rule).

**Done: M4.5 — memory guard for warm containers** (2026-11-30, image
`stack-worker:m4.5`). Checked offline with mocked AWS and fake RSS
readings:
- A redelivered message for a `done` job returns immediately (no download,
  no writes).
- After every job: log current RSS (`/proc/self/statm`); over `RSS_LIMIT_MB`
  (env var, default 1024) → `gc.collect()` + `malloc_trim(0)` → still over →
  delete the SQS message itself, then `os._exit(0)`. Deleting first avoids a
  30-minute wait for the redelivery (visibility timeout) — the `done` check
  is the backstop if the delete fails.
- If the job raised and RSS is over the limit, exit *without* deleting, so
  SQS retries the job as usual in a fresh environment.

Checked in the Lambda base image: 400MB of small Python allocations stayed
at 406MB RSS after `del`, and dropped to 9MB after `malloc_trim(0)` — the
trim alone should clear most job-to-job creep.

Done-when test on Lambda ✅ (`RSS_LIMIT_MB=100` temporarily, job `test-m45`,
`moon2.mp4`):
- Job ended `done` (237 / 47) exactly once. RSS 81MB before → 186MB after
  → 105MB after gc + `malloc_trim` → still over 100 → message deleted →
  `Runtime.ExitError` (expected). Queue and DLQ empty; no redelivery.
- Duplicate message for `test-m45` sent by hand: "already done, skipping",
  459ms, row untouched (`updated_at` unchanged). It ran in a fresh process:
  RSS before 82MB and Max Memory Used 154MB, vs 538MB on the recycled run.
- `RSS_LIMIT_MB` removed afterwards (back to the 1024MB default).

Real numbers for sizing the limit: after a full `moon2` job, RSS is ~186MB
and trimming brings it to ~105MB — far below 1024MB, so at the default the
guard should only fire on a real leak.

Observation: the first invocation on the new image logged `INIT_REPORT Init
Duration: 10000.02 ms … Status: timeout` — init hit Lambda's 10s limit and
was re-run inside the invoke (the job still succeeded; M3's cold init was
4.9s). Likely first-pull image loading right after a deploy; watch for it
on ordinary cold starts. If it recurs, look at module-level import time
(cv2, boto3, the pipeline).

**Added after M4.5: job claim** (2026-11-30, image `stack-worker:m4.6`). The `done` check only stopped *finished* duplicates; two runs
arriving while a job was still `processing` would both stack it. The worker
now claims the job with a DynamoDB conditional write before starting —
`status = queued`, or `processing` with `started_at` older than
`JOB_TIMEOUT_S` (300s, = function timeout) so SQS retries after a crash can
still reclaim it. Anything else is skipped: `done` / `failed` are final (to
retry a failed job, set it back to `queued`), recent `processing` means
another run owns it. Checked offline across all states plus a two-claim
race; boto3 1.42.97 supports `ReturnValuesOnConditionCheckFailure`.
Consequence for M5: the start endpoint must set `queued` before sending
the message, or the worker will skip the job.

Race test on Lambda ✅ (job `test-m46`, two messages in one
`send-message-batch`): both runs started within 1ms in separate
environments. One claimed the job and stacked it (237 / 47, `done`, 31.1s
cold); the other logged "not claimable (status processing, started_at …)"
40ms after the claim and finished in 74ms. Queue and DLQ empty. Cold init
was ~1.6s on both, so the 10s init timeout seen on m4.5's first run didn't
recur.

**Added: job phases** (2026-12-01, `m4.7`).
`run_stack` takes an optional `on_phase` callback ("scoring",
"aligning_stacking", "encoding"); the Render route doesn't pass one. The
worker writes `phase` to the job row: `downloading` in the same conditional
write as the claim, then the pipeline's phases, then `uploading`. Phase
writes are best effort (a failed write logs a warning, the job carries on).
Checked: real pipeline on `moon2.mp4` locally fires the phases in order and
the PNG is byte-identical to a run without the callback; mocked worker run
writes the full sequence, and survives a failed phase write. The frontend
gets phases by polling `GET /api/jobs/{id}` (M5) — no push needed.

Deployed as `stack-worker:m4.7`; phases verified end-to-end through the
API in M5's Render test.

**Done: M6 — Frontend + cutover** (2026-12-02, `sharp-skies-fe`
branch `lambda-stack`). `stackVideo` now does create → S3
presigned POST (with upload progress) → start → poll every 2s (15 min max
wait, tolerates 3 failed polls in a row, stops on a 4xx) → fetch the PNG
from `result_url`. UI states: Uploading (with %) → Starting (queued under
10s) → Waiting in line (queued over 10s) → Processing, with pipeline steps
driven by `phase`. Steps stay pending until `processing`. The 3s simulated
minimum and step timers are gone. Errors show the API's `detail` or the
job's `error`. Fixed the `client.ts` base-URL fallback. Client timings are
logged to the console as `stack timings`.

Tested locally in Chromium (Playwright, local API + Vite, real AWS):
two browser contexts stacking different videos at once both got correct
results; a corrupt video showed "Stacking failed: No frames could be read
from video file" ~5s in. End-to-end baseline (home connection):

| Video | Upload | Start → done | Worker `elapsed_ms` | Click → result |
|---|---|---|---|---|
| `moon2.mp4` 22.4MB | 7.6–9.7s | 16.6–18.6s | 14.7–15.7s | 25–31s |
| `IMG_2036.MOV` 5.7MB (concurrent with moon2) | 2.8s | 27.6s | 24.7s | 32s |

**Real frame-quality chart** (2026-12-02, worker `stack-worker:m4.8`).
Both charts used to be decorative (processing: shimmering flat bars;
result: a generated curve with only the cutoff line real). Now
`quality_curve()` (`quality_service.py`) sorts the scores best-first, samples
48 evenly spaced points and scales them so the best frame is 1.0. `run_stack`
passes `frames_total`, `frames_selected` and `quality_curve` with the
`aligning_stacking` phase; the worker writes them in the same update as the
phase and again at `done`; `GET /api/jobs/{id}` returns them while
processing (once present) and when done. The processing chart switches from
the shimmer to the real curve + cutoff + "47 of 237 frames selected" as Align
starts; the result chart draws the real curve. Jobs without a curve fall back
to the generated one. Memory: no change (moon2 peak 492MB locally; the
scores list was already in memory). Verified in the browser against m4.8:
moon2's curve is 1.0, 0.758, then ~0.65 sloping to 0.40.

**M6 done ✅** (2026-12-02) — frontend on Vercel, API on Render, worker
`m4.8`. Production test (www.sharp-skies.com, two browser contexts at once):

| Video | Upload | Start → done | Worker `elapsed_ms` | Click → result |
|---|---|---|---|---|
| `moon2.mp4` 22.4MB | 9.6s | 20.8s | 18.4s | 34s |
| `IMG_2036.MOV` 5.7MB | 3.1s | 25.0s | 24.1s | 30s |

Both got correct results (237 / 47 and 316 / 63), the real quality curve
showed during Align on prod, and every poll to Render returned 200 while both
ran. `POST /api/stack` and `_cv2_pipeline_lock` removed from the API
(`app/routes/stack.py` deleted; `stack_pipeline.py` stays until M7 since the
worker imports it) — needs a Render deploy.

**Next: M7 — Separate worker repo** (or M8 / M9; see below).

Nothing gets created in AWS without an explicit go-ahead.

### Running the worker locally
From the repo root, with Docker running and videos in `test-videos/`:

```bash
docker build -f lambdas/stack_worker/Dockerfile -t stack-worker .
docker run --rm -p 9000:8080 --memory=2g -e AWS_LAMBDA_FUNCTION_TIMEOUT=900 -e OUTPUT_DIR=/output -v "$PWD/test-videos:/videos:ro" -v "$PWD/test-output:/output" stack-worker
# second terminal:
curl -XPOST "http://localhost:9000/2015-03-31/functions/function/invocations" -d '{"video_path": "/videos/moon2.mp4", "top_percent": 0}'
```

Start it from the terminal, not Docker Desktop's Run button (that skips the
port, volumes and env). Restart between runs for clean `peak_rss` numbers —
a warm container carries over its high-water mark, just like real Lambda.

## Problem

`POST /api/stack` (`app/routes/stack.py`) runs 30s–2min of CPU/memory-heavy
OpenCV work inside the web request on a single Render instance:

- Large videos have caused OOM kills and native segfaults, taking the whole API
  down with them.
- `_cv2_pipeline_lock` serializes all stacking, so concurrent users queue
  behind each other inside one process (and hold the HTTP connection open the
  whole time).
- The raw upload is read fully into API memory.

## Goals

1. A stacking job can never crash or stall the API.
2. Multiple users can stack at once, each in their own isolated environment.
3. Same output as today: stacked PNG + `frames_total`, `frames_selected`,
   `top_percent`, `elapsed_ms`.
4. Reuse the existing pipeline code (`app/services/*`) — no fork of the
   algorithm.

## Non-goals

- Changing the stacking algorithm or quality.
- Moving `/enhance` or `/background` to Lambda (revisit later if needed).
- Real-time progress percentages (status states are enough for v1).

## Target architecture

```
Browser ──1. POST /api/jobs──────────────▶ API (Render)
        ◀── job_id + presigned upload URL ─┘   │ creates job row (status=pending_upload)
        ──2. PUT video ───────────────────▶ S3  uploads/{job_id}.mp4
        ──3. POST /api/jobs/{id}/start ───▶ API ── sends {job_id} ──────────────▶ SQS
                                                                                  │
                                         Lambda (stack_worker) ◀──────────────────┘
                                           - status=processing
                                           - download uploads/{job_id}.mp4 → /tmp
                                           - run pipeline
                                           - upload results/{job_id}.png
                                           - status=done + stats  (or failed + error)
        ──4. GET /api/jobs/{id} (poll) ───▶ API ── reads job row
        ◀── status, stats, presigned result URL when done
```

The browser uploads straight to S3 via a presigned URL, so the video never
passes through API memory.

### Components

| Component | Choice | Notes |
|---|---|---|
| Worker | Lambda, container image (`public.ecr.aws/lambda/python:3.13`) | Container needed for OpenCV/numpy size |
| Queue | SQS standard queue, batch size **1** | One video per invocation; message body is `{"job_id": ...}` |
| Dead-letter queue | SQS DLQ, `maxReceiveCount` = 2 | Poison videos stop retrying |
| Storage | One S3 bucket, `uploads/` and `results/` prefixes | Lifecycle rule deletes both after N days |
| Job status | DynamoDB table `stack_jobs`, PK `job_id` | On-demand billing |
| Image registry | ECR repo `stack-worker` | |

### Job record (`stack_jobs`)

| Field | Type | Notes |
|---|---|---|
| `job_id` | string (uuid4) | PK |
| `status` | `pending_upload` \| `queued` \| `processing` \| `done` \| `failed` | |
| `phase` | `downloading` \| `scoring` \| `aligning_stacking` \| `encoding` \| `uploading` | Progress within `processing`, written by the worker; the last one stays after `done`/`failed` |
| `top_percent` | number | From request |
| `filename` | string | Original name, for download naming |
| `result_key` | string | `results/{job_id}.png`, set when done |
| `frames_total`, `frames_selected`, `top_percent_actual`, `elapsed_ms` | number | Set when done |
| `error` | string | Set when failed (user-safe message) |
| `created_at`, `updated_at` | ISO string | |
| `queued_at`, `started_at`, `finished_at` | ISO string | Stage timestamps for end-to-end timing |
| `phase_ms` | map | Per-phase worker timings: `download`, `stack`, `upload` (M3); `stack` splits into `score`/`align_stack` in M8 |
| `expires_at` | epoch number | DynamoDB TTL |

### API contract (replaces `POST /api/stack`)

- `POST /api/jobs` — body `{filename, top_percent}` → `{job_id, upload_url}`.
  Validates `top_percent` in [0, 100] (same rule as today).
- `POST /api/jobs/{job_id}/start` → `202 {job_id, status: "queued"}`.
  Rejects if the upload object doesn't exist.
- `GET /api/jobs/{job_id}` → `{status, phase?, ...stats, result_url?, error?}`.
  `result_url` is a short-lived presigned GET for the PNG.

### Lambda configuration (starting values, tune with real videos)

- Memory: 4096 MB (raised from 2048 after M3; observed peak ~554MB); raise
  toward 10 GB if peak RSS needs it
- Timeout: 5 min (pipeline is 30s–2min today); SQS visibility timeout ≥ 6× this
- Ephemeral storage (`/tmp`): 2 GB
- Concurrency cap: 25 to start (worst case ~$5/hour at 4GB; lower it
  if that's too loose before upload limits/auth exist in M5), set as the SQS event source mapping's
  **maximum concurrency** rather than reserved concurrency. With reserved
  concurrency, a throttled invoke returns the message to the queue and still
  counts as a receive, so with `maxReceiveCount` = 2 a burst can push jobs
  that never ran into the DLQ. Maximum concurrency makes the poller hold
  messages back instead. Reserved concurrency also needs ≥100 unreserved in
  the account, which isn't possible on a new account with a quota of 10.
- `cv2.setNumThreads(1)` is no longer required (no shared process) — benchmark
  with OpenCV threading on, since Lambda gets multiple vCPUs at higher memory

## Milestones

Each milestone ends with something you can run and check.

### M0 — Hello-world container ✅
Handler + Dockerfile run under the Lambda Runtime Interface Emulator locally.

### M1 — Real pipeline, local file ✅
- Docker build context = repo root; image copies `app/services/` and installs
  the pipeline deps (`numpy`, `opencv-python-headless`, `pillow`).
- Extract the pipeline body of `stack_video` into a plain function, e.g.
  `run_stack(data, filename, top_percent) -> (png_bytes, stats)` in
  `app/services/`, used by both the route and the Lambda.
- Handler accepts `{"video_path": "/tmp/test.mp4", "top_percent": 10}` and
  writes the PNG to `/tmp`.

**Done when:** invoking the emulator with a test video mounted into the
container produces the same PNG/stats as the current `/api/stack` route.

### M2 — AWS resources
S3 bucket (with lifecycle rule), DynamoDB table (with TTL), ECR repo, IAM role
for the Lambda (S3 read `uploads/*`, write `results/*`; DynamoDB update on
`stack_jobs`; CloudWatch logs; SQS consume).

**Done when:** resources exist and are written down (console steps or IaC —
see open questions).

### M3 — Deployed, manually invoked
- Handler reads `{job_id, top_percent}`, downloads from S3, runs `run_stack`,
  uploads result, updates DynamoDB.
- Image pushed to ECR, function created.

**Done when:** a test video put in `uploads/` by hand + a console test invoke
produces `results/{job_id}.png` and a `done` job row.

### M4 — SQS + DLQ
- First: raise function memory from 2048MB to 4096MB —
  `aws lambda update-function-configuration --function-name stack-worker --memory-size 4096 --region us-east-2`
  — and record the 4GB timing on the first SQS-triggered test job.
- Queue + DLQ, event source mapping with batch size 1.
- Handler parses the SQS event shape; on unrecoverable errors (bad video)
  marks the job `failed` and returns success so it isn't retried; on
  unexpected errors re-raises so SQS retries, then DLQ.

**Done when:** sending a message to the queue processes a job end-to-end, and a
corrupt video ends up `failed` (not retried forever).

### M4.5 — Memory guard for warm containers
Warm environments reuse the same Python process, so memory left over from one
job carries into the next (seen on Render, and on Lambda: high-water mark rose
448MB → 474MB across two warm runs). Keep a long-lived environment from
creeping toward the limit.

- Idempotency first: at the start of a job, if its row is already `done`,
  return success without reprocessing. SQS delivers at-least-once anyway, and
  the exit below relies on it.
- After each job (result uploaded and row marked `done`), measure **current**
  RSS (`/proc/self/statm`, not the `ru_maxrss` high-water mark).
- Above **1GB**: first try to give memory back — `gc.collect()` then glibc
  `malloc_trim(0)` via `ctypes` — and re-measure.
- Still above 1GB: log it and `os._exit(0)` so Lambda discards the environment
  and the next job gets a fresh one. That invocation reports an error, so SQS
  redelivers the message; the retry sees `done` and returns immediately.
- Log current RSS before/after each job so the creep is visible in CloudWatch.

**Done when:** a test that forces RSS over 1GB (e.g. a temporary env var that
lowers the threshold) recycles the environment, the job still ends `done`
exactly once, the redelivered message is a no-op, and nothing lands in the
DLQ.

### M5 — API job endpoints
- Add `boto3`, the three `/api/jobs` endpoints, and AWS config via env vars
  (`AWS_REGION`, `STACK_BUCKET`, `STACK_QUEUE_URL`, `STACK_JOBS_TABLE`).
- Render gets an IAM user/keys scoped to: presign S3, `SendMessage`, DynamoDB
  read/write on `stack_jobs`.
- S3 bucket CORS allows `POST` (presigned POST, see below) from the frontend
  origins.
- `queued` status: nothing sets it today (the worker only writes
  `processing` / `done` / `failed`). `POST /api/jobs/{id}/start` sets
  `status=queued` and `queued_at` *before* `SendMessage`, so a job waiting
  behind the concurrency cap (25) reads as `queued`, not stuck.
  `GET /api/jobs/{id}` returns it as-is. The stale-job check (`processing`
  older than the Lambda timeout → `failed`) must not apply to `queued` —
  a queued job can legitimately wait minutes during a burst.

**Progress (2026-12-01):** code done, checked offline (FastAPI TestClient,
fake DynamoDB/SQS, real presigning with fake credentials).
- `app/services/stack_jobs.py` — all AWS calls + settings (env:
  `AWS_REGION`, `STACK_BUCKET`, `STACK_QUEUE_URL`, `STACK_JOBS_TABLE`,
  optional `MAX_UPLOAD_MB`, default 500). Clients are lazy: without the env
  vars the API still starts and `/api/jobs*` return 503.
- `app/routes/jobs.py` — the three endpoints.
- Upload is a **presigned POST** (not PUT) so S3 enforces
  `content-length-range` ≤ `MAX_UPLOAD_MB`. `POST /api/jobs` returns
  `{job_id, upload: {url, fields}, max_upload_bytes}`; the client sends a
  multipart form with all `fields` then `file`. URL is regional
  (`bucket.s3.us-east-2.amazonaws.com`) to avoid a CORS-breaking redirect.
- Extensions allowed: `.avi .ser .mov .mp4` (same as the frontend).
- `start` is idempotent: `pending_upload → queued` is a conditional write,
  so repeated calls return 202 with the current status and send one message.
  If `SendMessage` fails, the row goes back to `pending_upload` (502).
  `failed` jobs → 409 (create a new job).
- `GET` reports `processing` jobs with no update for 300s + 60s as
  `failed` ("processing timed out") without writing it, so a later SQS
  retry that finishes the job still wins.
- `boto3==1.42.97` (+ deps) added to the API's `requirements.txt`.

IAM user `sharp-skies-api` created (2026-12-01), inline policy
`stack-jobs-api`: S3 PutObject+GetObject on `uploads/*`, GetObject on
`results/*`, SQS SendMessage on `stack-jobs`, DynamoDB Put/Get/UpdateItem
on `stack_jobs`. Verified with `iam simulate-principal-policy` (needed
actions allowed; delete/scan/list/receive/DLQ denied); no console login.
No `s3:ListBucket`, so HEAD on a missing upload returns 403 — the "is it
uploaded" check treats 403 like 404.

Curl test against local uvicorn ✅ (2026-12-01, running as
`sharp-skies-api` via `.env`, job `36033946-…`): start before upload → 409;
presigned POST upload of `moon2.mp4` → 204 (7.7s); start → 202 `queued`,
second start → 202, one message; poll → `processing` → `done` after ~17s
(237 / 47, 19.8%, elapsed 20.1s); `result_url` → 200, `image/png`,
`attachment; filename="moon2_stacked.png"`, 2,206,157 bytes (same as M4's
`test-m4.png`). No `phase` in the poll: function still on `m4.6`.

S3 CORS set (2026-12-01): origins `http://localhost:5173` and
`https://www.sharp-skies.com` (apex redirects to www), methods POST + GET,
max age 3600. Verified with preflights: prod origin → 200 with the allow
headers; an unlisted origin → 403.

Worker `m4.7` (phases) deployed. Render (`https://sharp-skies-be.onrender.com`)
has the AWS env vars.

**M5 done ✅** (2026-12-01) — curl test against Render, job `35795a30-…`:
start before upload → 409; presigned POST of `moon2.mp4` → 204 (7.7s); start →
202 `queued`, again → 202; poll every 0.5s saw `queued` → `downloading`
(+1.6s) → `scoring` (+2.3s) → `aligning_stacking` (+6.3s) → `uploading`
(+17.6s) → `done` (+18.4s) — `encoding` is under a second, between polls;
237 / 47, 19.8%, worker elapsed 15.9s; download 200, `moon2_stacked.png`,
byte-identical to the local-API run. API CORS allows the prod origin.

**Done when:** the full flow works with curl: create job → POST video → start →
poll until `done` → download PNG.

### M6 — Frontend + cutover
- `sharp-skies-fe` `stackVideo` service switches to create → upload → start →
  poll (e.g. every 2s, with a max wait). Processing phase UI stays the same.
- Pipeline steps follow the job's real `phase` instead of timers
  (`pipeline-steps.tsx`): downloading → "Extract Frames" active;
  scoring → "Score Frames"; aligning_stacking → "Select Best" done and
  "Align Frames"/"Stack" active; encoding/uploading → all but the last
  done; `done` → all done.
- Show a separate "waiting in line" state while the job is `queued`. Today
  the UI has only `"processing" | "result"` phases (`types/stacker.ts`) and
  the pipeline steps are timer-simulated (`pipeline-steps.tsx`), so a long
  queue wait would look like a stalled pipeline. Start the simulated steps
  only once status turns `processing`.
- Max wait covers queue time + processing, not just processing: a burst
  above the concurrency cap queues jobs for ~40s per round (at a cap of 25,
  200 jobs ≈ 5 min and 500 jobs ≈ 13 min for the last ones). Start around
  15 min, and revisit if the cap changes.
- Remove the inline `POST /api/stack` route and `_cv2_pipeline_lock` once the
  frontend no longer calls it.

- Frontend records client-side timings: upload duration, time from start to
  `done`, and result download — so a full end-to-end number exists, not just
  the worker's `elapsed_ms`.

**Done when:** two browsers stacking different videos at the same time both
get correct results, the API stays responsive throughout, and an end-to-end
baseline is recorded for the reference videos (see M8).

### M7 — Separate worker repo
After cutover the stack pipeline is only used by the Lambda, so it moves to
its own repo (e.g. `sharp-skies-stack-worker`), fully separate from the Render
API. Done after M6 so the pipeline never lives in two places while Render
still runs it.

- New repo containing: `handler.py`, the pipeline (`stack_pipeline.py`,
  `video_reader_service.py`, `quality_service.py`, `alignment_service.py`,
  `stack_service.py`, `image_encode.py`), `requirements.txt`, `Dockerfile`,
  `.dockerignore`, README and this spec. Imports change from
  `app.services.*` to the worker's own package.
- Preserve history for the moved files (`git filter-repo` on a clone, or start
  fresh and link back to this repo — either is fine).
- Remove from `sharp-skies-be`: `lambdas/`, the stack pipeline modules in
  `app/services/` (keep `image_encode.py` if `image_io` still uses it).
- Worker repo gets its own deploy (script or GitHub Action: build → push to
  ECR → update function) and its own secrets.
- Infra ownership: the worker repo owns the Lambda, SQS, DLQ and ECR; S3 and
  `stack_jobs` are shared — decide which repo defines them (see open
  questions).

The API ↔ worker contract (SQS message shape, `stack_jobs` fields, S3 key
layout) lives in the worker repo's spec; the API repo links to it. Any
contract change ships worker-first, in a backwards-compatible way, then API.

**Done when:** `sharp-skies-be` has no stack pipeline or Lambda code, the
worker repo builds and deploys on its own, and both reference videos still
produce the same output end-to-end through the API.

### M8 — Faster pipeline (after cutover)
Done after the Lambda path is live, since finding the right speed/quality
balance takes experimentation and shouldn't block the migration.

Reference videos (keep these fixed for every comparison):
- `moon2.mp4` — 22.4MB, 1080x1920, 237 frames. Render: 51s (score 14s,
  align+stack 37s).
- `IMG_2036.MOV` — 5.7MB HEVC, 1080x1920, 316 frames. Render: OOM during
  align+stack.

Candidates, tried one at a time:
- Optical flow at reduced resolution in `align_frames` (try 0.5 and 0.75),
  upsample the flow, warp full-res frames. Then `DISOPTICAL_FLOW_PRESET_FAST`.
- Cheaper scoring: BGR→gray directly, score on a downscaled gray frame.
- Read the video from a file path instead of holding upload bytes in RAM.
- Lambda tuning: 2048 / 3008 / 4096 MB, with OpenCV threading re-enabled.

Output resolution never changes — reduced resolution is only used for the
alignment and scoring *decisions*.

**End-to-end timing table** — fill in at M6 (baseline) and after each change:

| Stage | Source |
|---|---|
| Upload (browser → S3) | Frontend timing |
| Queue wait (`queued_at` → `started_at`) | Job record |
| Download (S3 → `/tmp`) | `phase_ms.download` |
| Scoring | `phase_ms.score` |
| Align + stack | `phase_ms.align_stack` |
| Result upload | `phase_ms.upload` |
| Poll detection lag | Frontend timing |
| Result download | Frontend timing |
| **Total: click → image shown** | Frontend timing |

**Done when:** for each kept change,
- align+stack is faster on both reference videos (target ≥2×),
- the final image's `score_frame` sharpness is within a few percent of the
  baseline, with a side-by-side check at 100% zoom on crater edges,
- ≥90% of selected frames match the full-resolution scoring,
- the end-to-end table is updated.

### M9 — Protect job creation (rate limiting) — to be designed
`POST /api/jobs` has no auth, so anyone can create jobs and get upload URLs
(storage + compute abuse). Existing backstops: 500MB upload cap, concurrency
cap 25 (~$5/hour worst case), 7-day lifecycle/TTL, $15 budget alert. Parked
on 2026-12-01 to think through; notes so far:

- **A frontend reverse proxy doesn't help**: the proxy is public too, and the
  Render URL stays reachable directly. Protection has to live where requests
  are handled (API or an edge firewall in front of it).
- **Per-IP limits hit shared IPs**: households (fine), but colleges/offices,
  mobile carrier NAT and VPNs/iCloud Private Relay put many people behind one
  IP. So limits should catch scripts, not heavy use — draft numbers:
  20 job creations/minute and 100/hour per IP; no limit on `/start` (one per
  job already) or on polling.
- Return **429 + `Retry-After`** and a friendly frontend message ("Too many
  uploads from your network…"); log every 429 with the IP so real users
  hitting it are visible.
- **Client IP on Render**: read `X-Forwarded-For` from the *right* (the entry
  Render's proxy added); left-hand entries are client-supplied and can be
  faked. Verify Render's actual header behavior before relying on it.
- **IPv6**: group by /64 — one home/phone often gets a whole /64.
- In-memory limiter is enough for one Render instance (resets on deploy,
  not shared across instances); Redis/DynamoDB if the API scales out.
- Alternatives / additions: edge rate limiting (Cloudflare or Vercel
  firewall), Cloudflare Turnstile on job creation (no shared-IP problem),
  per-user quotas once accounts exist (open question 3 — the real fix).
- Related small hardening: shorten the upload URL expiry from 1h to ~15 min
  (S3 checks it at upload start, so slow uploads still finish); never log
  full presigned URLs (signature is in the query string).

## Error handling

| Case | Behavior |
|---|---|
| Invalid `top_percent` | 400 at `POST /api/jobs` |
| Start called before upload | 409, job stays `pending_upload` |
| Unreadable/unsupported video (`ValueError` from pipeline) | Job `failed`, message shown to user, no retry |
| Lambda timeout / OOM / unexpected exception | SQS retries once, then DLQ; job left `processing` → API reports `failed` if `updated_at` is older than the Lambda timeout |
| Unknown `job_id` | 404 |

## Limits to enforce

- Max upload size (presigned URL condition) — pick based on M1/M3 memory
  measurements.
- Lambda hard limits: 15 min runtime, 10 GB memory, 10 GB `/tmp`.
- Check the account's Lambda concurrent-execution quota (new accounts can be
  as low as 10) before relying on parallelism.

## Open questions

1. **Infra as code or console?** Console is faster to learn on; AWS SAM or
   CDK makes M2–M5 reproducible. Recommendation: console for M2–M3, then
   capture in SAM before M6.
2. **Does the `oom` branch get merged first?** Its streaming changes reduce
   Lambda memory too, so merging it before M1 means the Lambda starts from the
   leaner pipeline.
3. **Auth:** jobs are currently guessable only by uuid. Fine for v1; needs
   per-user ownership once accounts exist.
4. **Retention:** how many days to keep uploads/results (lifecycle + TTL)?
5. **Polling vs push:** polling is simplest for v1; WebSockets/SSE later if
   needed.
6. **Shared infra after the repo split:** which repo defines the S3 bucket and
   `stack_jobs` table, since both the API and the worker use them?
