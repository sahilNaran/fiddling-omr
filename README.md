# Fiddling sheet reader

**Licence: AGPL-3.0-or-later (see LICENSE).** This service runs
[homr](https://github.com/liebharc/homr), whose code and model weights are AGPL-3.0, so
the service is AGPL too: anyone who uses it over a network may have its source, and
`GET /source` says where. The Fiddling app is a separate program that talks to this
service only over HTTP. Nothing from this folder may be copied into the app.

The app sends photos of printed sheet music; the service returns one MusicXML document
for the piece. Recognition is slow and CPU-bound, so the API is job-based: declare the
pages, upload each one, start the job, poll, fetch the score, delete the job.
`openapi.yaml` is the contract.

It runs on AWS Lambda, where nothing runs at rest, and the same image runs locally as
an ordinary server for development.

## Build and run locally

From this folder:

```
docker build -t fiddling-omr .
docker run --rm -p 8080:8080 fiddling-omr                          # open, for local use
docker run --rm -p 8080:8080 -e OMR_TOKEN=secret fiddling-omr       # bearer token required
```

The image carries every model, so it never downloads anything at run time (the build
proves it by loading them with the network switched off).

## Call it

```
curl -s localhost:8080/v1/jobs -H 'Content-Type: application/json' \
     -d '{"pages": [{"bytes": 2345678, "type": "image/jpeg"}]}'   # 201, with an upload address per page
curl -s -X PUT 'UPLOAD_URL' -H 'Content-Type: image/jpeg' --data-binary @page1.jpg
curl -s -X POST localhost:8080/v1/jobs/ID/start                     # 202, queued
curl -s localhost:8080/v1/jobs/ID                                   # poll until done or failed
curl -s localhost:8080/v1/jobs/ID/musicxml -o piece.musicxml
curl -s -X DELETE localhost:8080/v1/jobs/ID
```

Add `-H "Authorization: Bearer $OMR_TOKEN"` to every call except the upload when a
token is set. Errors are JSON, `{"error": {"code": ..., "message": ...}}`, with a
message fit to show the user.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `OMR_TOKEN` | unset | Bearer token. Unset means open, for local development only. |
| `OMR_MAX_PAGES` | 10 | Pages per job. |
| `OMR_MAX_PAGE_MB` | 20 | Bytes per page. |
| `OMR_MAX_PIXELS` | 60000000 | Pixels per page (a 48 MP iPhone photo fits). |
| `OMR_MAX_SIDE` | 4032 | Downscale pages whose long side is larger. A 48 MP photo is halved, which reads it faster with the same notes. 0 keeps every page as sent. |
| `OMR_JOB_TTL_SECONDS` | 600 (420 on AWS) | How long a finished job and its score are kept. |
| `OMR_MAX_WAITING_JOBS` | 20 locally | Jobs waiting before new ones get `queue_full`. Off on AWS. |
| `OMR_MAX_PAGES_PER_DAY` | 0 (60 on AWS) | Pages a UTC day before starts get `daily_limit`. 0 means no ceiling. |
| `OMR_MAX_GB_SECONDS_PER_MONTH` | 0 (350000 on AWS) | The worker's compute a UTC month, in the GB-seconds Lambda bills, before starts get `monthly_limit`. 0 means no ceiling. |
| `OMR_PAGE_TIMEOUT_SECONDS` | 300 (180 on AWS) | The most a page may take. |
| `OMR_WORKERS_PER_JOB` | 4 | The most lanes (Lambda invocations) reading one job's pages at once. |
| `OMR_WORKER_MEMORY_MB`, `OMR_WORKER_TIMEOUT_SECONDS` | 3008, 900 | The worker function's memory and timeout, which the compute count is reckoned in. |
| `OMR_JOBS_PER_PROCESS` | 50 (6 on AWS) | Restart the reading process after this many pages. |
| `OMR_CHILD_MAX_MB` | 0 (2000 on AWS) | Restart the reading process after a page once its peak memory passes this. 0 never does. |
| `OMR_TITLE_DETECTION` | 1 | Read the title off the page (about 3 s a page). |
| `OMR_SOURCE_URL` | unset | Where the source is published, for `GET /source`. |
| `OMR_ENGINE` | homr | The recognition engine. homr is the only one so far. |

On AWS the template (`aws/reader.yaml`) sets these from its parameters, along with
`OMR_BACKEND=aws` and the names of the table, bucket, and worker function.

## How it works

- `app/main.py`: the HTTP API, one FastAPI app for both places. On Lambda, Mangum
  adapts it to the function URL, so every route, error, and header is the same.
- `app/jobs.py`: the job record and the three interfaces everything goes through: a
  job store (state and the two spending counters), a blob store (uploads, pages read,
  scores), and a launcher (starts the work). `app/local.py` implements them in memory,
  on disk, and with a queue in the server process; `app/aws.py` with DynamoDB, S3, and
  asynchronous Lambda invocations.
- `app/lanes.py`: a job's pages are dealt across up to `OMR_WORKERS_PER_JOB` lanes.
  Each lane reads its pages in order; the last lane to finish (decided by a conditional
  write, so only one can) joins the pages, stores the score, and marks the job done. A
  failing page fails the job at once, and the other lanes stop at their next page.
- `app/worker.py`: a child process prepares and reads pages and joins them. It's
  restarted if it crashes, runs out of time, reads its allowance of pages, or grows past
  its memory threshold. homr prints what it reads (the title, for one) to stdout and
  stderr, so the child silences both.
- `app/engine.py`: the engine behind a small interface (`read_page`, `join`), so homr
  can be swapped for another engine.
- `app/prepare.py`: before reading, checks each page really is a JPEG or PNG of a size
  that can be read, applies the EXIF orientation, strips all metadata, downscales very
  large photos, and writes a PNG.
- `app/homr_fixes.py`: repairs two habits of homr's MusicXML writer that break repeats
  in any reader: start-repeat signs written one bar late, and ends of first and second
  endings written as extra empty bars.
- `app/handlers.py`: the two Lambda entry points.

Privacy: each upload is deleted as soon as its page has been prepared, the prepared
copy as soon as reading ends, and the score when the app deletes the job or ten minutes
after it finished at the latest (kept for 7 minutes, swept every 3). Jobs whose pages
never all arrive go after 15 minutes. DynamoDB's TTL and a one-day S3 lifecycle rule
are the last backstop. Logs carry a shortened job id, page counts, timings, and error
codes, never anything read off a page, and are kept for 14 days. onnxruntime 1.32 sends
Microsoft usage telemetry by default; the image sets `ORT_DISABLE_TELEMETRY=1`.

## On AWS

`aws/` holds four CloudFormation templates and one script, which needs only the AWS
CLI, Docker with buildx, and python3:

```
OMR_TOKEN=... aws/deploy.sh fiddling-reader eu-west-2          # build, push, deploy by digest
OMR_TOKEN=... aws/deploy.sh fiddling-reader eu-west-2 smoke    # check it end to end
aws/deploy.sh fiddling-reader eu-west-2 rearm                  # after the breaker trips
aws/deploy.sh fiddling-reader eu-west-2 destroy
```

- `registry.yaml`: the ECR repository, keeping only the newest two images.
- `reader.yaml`: everything else. The API function (1,024 MB, 30 s) sits behind a
  function URL and checks the bearer token itself. The worker function (3,008 MB,
  900 s) is invoked once per lane, asynchronously, and never retried. A DynamoDB table
  (on demand) holds jobs and counters; an S3 bucket, with all public access blocked,
  holds files. A rule calls the API's sweep every 3 minutes.
- `deploy-role.yaml`: the role GitHub Actions assumes through OIDC, deployed once by
  hand (see its top). Only main in the public repository can assume it.
- `edge.yaml`: optional, and deployed once by hand in us-east-1 (see its top). A
  CloudFront distribution in front of the function URL, so the app can call an address
  of your own that outlives any one deployment. It caches nothing and passes every
  request on, and its web ACL blocks an IP address that sends more than 600 requests in
  5 minutes.

Each deploy sets every template parameter to its default in `reader.yaml`, so the
template is the record of what's live. `READER_PARAMETERS` overrides some for one deploy
(for example `READER_PARAMETERS="MaxPagesPerDay=100"`); the next deploy without it puts
them back. The bearer token alone carries over when `OMR_TOKEN` is unset.

The deploy workflow (`.github/workflows/deploy.yml`) runs the tests, then this script
on an arm64 runner, then the smoke check. Uploads go straight to S3 by presigned URL,
signed for the page's exact size and type, so no request to Lambda carries a page:
Lambda takes no request over 6 MB. A score must fit in Lambda's 6 MB response too,
which a 10-page score does many times over.

### The spending guards

Nothing can sit running, and every invocation does one bounded thing. On top of that:

1. Pages a day: starts are refused once a UTC day has seen 60 pages, counted in
   DynamoDB and charged when the job starts.
2. Compute a month, in GB-seconds: a start reserves each lane's worst case (its time
   limit, or its pages times the page timeout plus a minute, whichever is less, plus
   10 s of cold start, times the worker's memory), all in one conditional write with
   the day's count. A start that would pass 350,000 is refused. When a lane ends it
   swaps its reservation for what it really used, cold start included; a lane that
   dies keeps its whole reservation. So the count never falls below what Lambda bills.
3. A breaker: an alarm on the API (more than 3,000 invocations in 5 minutes, or more
   than 20,000 in a day) or the worker (more than 150 in an hour) sets both functions'
   reserved concurrency to 0.
   Throttled requests aren't billed. Nothing undoes that but `deploy.sh ... rearm`,
   and the smoke check says plainly when the breaker has tripped.
4. No retries anywhere that could run work twice: the worker's asynchronous invocations
   have no retries and a 5-minute maximum age, the client that invokes it makes one
   attempt, and a lane delivered twice finds its lane already taken and stops. A job
   that never finishes is reported failed (`timeout`) once its deadline passes.

### What it costs

Prices are London's (eu-west-2), arm64: $0.0000133334 a GB-second and $0.20 a
million requests. Lambda's free allowance is 400,000 GB-seconds and a million requests a
month, shared by everything else in the AWS account.

- At rest: storage for the images in ECR, two of about 340 MB compressed sharing most
  of their layers, at $0.10 a GB-month: a few pence a month. Nothing else costs at rest
  beyond the sweep (below), and the three alarms, which are free within an account's
  first ten (otherwise $0.10 each a month).
- The stable address: the distribution is on CloudFront's flat-rate Free plan, which
  costs nothing and has no overage charges, and which covers the web ACL it requires.
  Cancel the plan and both are billed at ordinary rates, the web ACL from about $6 a
  month.
- A page: measured on a staging copy in the same region (2 December 2026, 3,008 MB). A page read in
  a sandbox that's already warm bills about 100 GB-seconds (35 s); ten real and
  photographed pages in one lane billed 1,030 GB-seconds in all. A one-page lane from
  cold billed 107 to 139 GB-seconds (36 to 47 s, cold start included). So a page costs
  about $0.0015, and the free allowance covers roughly 3,000 pages a month.
- What the ceilings bound: the worker. 60 pages a day at most is about 8,000
  GB-seconds a day; the monthly ceiling of 350,000 GB-seconds, inside the free
  allowance, also covers pages that run to their timeout. Past the free allowance it
  would be about $4.70 at most.
- What they don't: the API function itself. A poll bills about 5 ms at 1,024 MB, and a
  cold start about 2 s (5 s for the first after a new image). The sweep runs 14,400
  times a month, almost always warm and over in a few milliseconds. Nor do they count
  S3 and DynamoDB requests (a few dozen a page, fractions of a cent a hundred pages),
  CloudWatch logs (a few lines a page, kept 14 days), or ECR storage. The breaker
  bounds the API's share: it trips at 3,000 invocations in 5 minutes, which stops a
  flood, and at 20,000 in a day, which stops a trickle kept just under that. A month at
  the daily cap is 600,000 requests, inside the free million.

## Checking it

The unit tests need only the pinned packages: no Docker, no models, and no network. The
deploy workflow runs them before every deploy, the same way:

```
python3 -m venv .venv
.venv/bin/pip install -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests
```

`tools/` holds the end-to-end check. It needs Docker and `fiddle_score`, the app's score
tool, which lives in the app's own repository and isn't published here. From the app's
repository:

```
cmake -S . -B build/omr -G Ninja && cmake --build build/omr --target fiddle_score
cd omr-service
uv run --with verovio --with cairosvg --with numpy --with opencv-python-headless \
    python tools/make_test_images.py          # renders and degrades the test scores
python3 tools/fetch_real_photos.py             # seven real phone photos (CC0)
python3 tools/check_e2e.py --manifest testdata/manifest.json --manifest testdata/real/manifest.json
python3 tools/check_e2e.py --url https://FUNCTION_URL --token ... --only twinkle   # a deployed reader
```

`check_e2e.py` starts the image, sends each case over HTTP, imports every result with
`fiddle_score`, compares the notes with the source, and prints accuracy, mistake
kinds, repaired bars, timing, and peak memory. `check_api.py` checks the guard rails
(token, limits, uploads, expiry) against a fresh container. `run_copisteria.py` reads
the same images with copisteria, and `check_e2e.py --score-only` scores its output the
same way.

## Measured so far (19 November 2026, homr 0.7.1, Docker on an M1 Pro)

All numbers come from `tools/check_e2e.py`; `results/final.log` has the full table.

- Notes right (pitch and duration both): Twinkle 100% clean and in every degraded
  version; features 100% after the repeat repairs; the waltz 5 of 7, because homr read
  its 3/4 as 2/4 and the importer then dropped the note that overflowed each bar.
  Seven real phone photos of printed songs (voice line): 327 of 328.
- Rendered images are far cleaner than real photos of real pages. Treat the
  synthetic numbers as an upper bound and the seven real photos as the better guide.

The source is published at https://github.com/sahilNaran/fiddling-omr, which
`GET /source` reports.
