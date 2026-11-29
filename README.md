# Fiddling sheet reader

**Licence: AGPL-3.0-or-later (see LICENSE).** This service runs
[homr](https://github.com/liebharc/homr), whose code and model weights are AGPL-3.0, so
the service is AGPL too: anyone who uses it over a network may have its source, and
`GET /source` says where. The Fiddling app is a separate program that talks to this
service only over HTTP. Nothing from this folder may be copied into the app.

The app sends photos of printed sheet music; the service returns one MusicXML document
for the piece. Recognition is slow and CPU-bound, so the API is job-based: submit the
pages, poll, fetch the score, delete the job. `openapi.yaml` is the contract.

## Build and run

From this folder:

```
docker build -t fiddling-omr .
docker run --rm -p 8080:8080 fiddling-omr                          # open, for local use
docker run --rm -p 8080:8080 -e OMR_TOKEN=secret fiddling-omr       # bearer token required
```

The image carries every model, so it never downloads anything at run time (the build
proves it by loading them with the network switched off). The Dockerfile has nothing
tied to arm64: `docker build --platform linux/amd64` builds (checked under emulation, not run).

## Call it

```
curl -s -F pages=@page1.jpg -F pages=@page2.jpg localhost:8080/v1/jobs     # 202, {"id": ..., "status": "queued"}
curl -s localhost:8080/v1/jobs/ID                                          # poll until status is done or failed
curl -s localhost:8080/v1/jobs/ID/musicxml -o piece.musicxml
curl -s -X DELETE localhost:8080/v1/jobs/ID
curl -s localhost:8080/health
```

Add `-H "Authorization: Bearer $OMR_TOKEN"` when a token is set. Errors are JSON,
`{"error": {"code": ..., "message": ...}}`, with a message fit to show the user.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `OMR_TOKEN` | unset | Bearer token. Unset means open, for local development only. |
| `OMR_MAX_PAGES` | 10 | Pages per job. |
| `OMR_MAX_PAGE_MB` | 20 | Bytes per page. |
| `OMR_MAX_PIXELS` | 60000000 | Pixels per page (a 48 MP iPhone photo fits). |
| `OMR_MAX_SIDE` | 4032 | Downscale pages whose long side is larger. A 12 MP photo is untouched; a 48 MP one is halved, which took it from 31 to 45 s down to 23 s and peak memory from 2.9 to 2.2 GB, with the same notes read. 0 keeps every page as sent. |
| `OMR_JOB_TTL_SECONDS` | 600 | How long a finished job and its score are kept. |
| `OMR_MAX_WAITING_JOBS` | 20 | Queue length before new jobs get `queue_full`. |
| `OMR_MAX_PAGES_PER_DAY` | 0 | Pages accepted in any 24 hours before new jobs get `daily_limit`. 0 means no ceiling. Counted in memory, so it starts again when the service does. |
| `OMR_PAGE_TIMEOUT_SECONDS` | 300 | A job gets this much per page before it's stopped. With 2 CPUs a full page can pass 120 s. |
| `OMR_IDLE_EXIT_SECONDS` | 0 | Exit after this long with no requests and no jobs (for scale to zero). 0 never exits. |
| `OMR_TITLE_DETECTION` | 1 | Read the title off the page (about 3 s a page). |
| `OMR_SOURCE_URL` | unset | Where the source is published, for `GET /source`. |
| `OMR_ENGINE` | homr | The recognition engine. homr is the only one so far. |

## How it works

- `app/main.py`: the HTTP API, the job table, the queue, expiry, and the upload limits.
  Jobs live in memory, so there must only ever be one server process and one machine.
- `app/worker.py`: one child process runs recognition, one job at a time. It's
  restarted if it crashes, runs out of memory, or passes the timeout. homr prints what
  it reads (the title, for one) to stdout and stderr, so the child silences both.
- `app/engine.py`: the engine behind a small interface (`warm_up`, `recognise`), so
  homr can be swapped for another engine such as copisteria.
- `app/prepare.py`: checks each upload from its header alone, then before recognition
  applies the EXIF orientation, strips all metadata, downscales very large photos, and
  writes a PNG. homr scales every page to 1920 pixels wide itself, so nothing more is
  done; homr also finds and crops the paper on its own.
- `app/homr_fixes.py`: repairs two habits of homr's MusicXML writer that break repeats
  in any reader: start-repeat signs written one bar late, and ends of first and second
  endings written as extra empty bars.

Privacy: uploads go to a per-job folder that's deleted as soon as recognition ends,
whether it worked or not. Scores are deleted with the job, on expiry or on `DELETE`.
Logs carry a shortened job id, page counts, timings, and error codes, never anything
read off a page. onnxruntime 1.32 sends Microsoft usage telemetry by default; the image
sets `ORT_DISABLE_TELEMETRY=1` to stop it.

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
```

`check_e2e.py` starts the image, sends each case over HTTP, imports every result with
`fiddle_score`, compares the notes with the source, and prints accuracy, mistake
kinds, repaired bars, timing, and peak memory. `run_copisteria.py` reads the same
images with copisteria, and `check_e2e.py --score-only` scores its output the same way.

## Measured so far (19 November 2026, homr 0.7.1, Docker on an M1 Pro)

All numbers come from `tools/check_e2e.py`; `results/final.log` has the full table.

- Notes right (pitch and duration both): Twinkle 100% clean and in every degraded
  version; features 100% after the repeat repairs; the waltz 5 of 7, because homr read
  its 3/4 as 2/4 and the importer then dropped the note that overflowed each bar.
  Seven real phone photos of printed songs (voice line): 327 of 328.
- Time a page: 18 to 25 s for these short synthetic pages, 30 to 40 s for full real
  pages of 8 to 10 staves. No cold-start penalty beyond 2.5 s to start the container.
- Peak memory: 2.4 GB.
- Rendered images are far cleaner than real photos of real pages. Treat the
  synthetic numbers as an upper bound and the seven real photos as the better guide.

## Hosting

`fly.toml` runs it on Fly.io. Read the notes at its top first: set `OMR_TOKEN`, and
deploy with `--ha=false` so there's exactly one machine. The source is published at
https://github.com/sahilNaran/fiddling-omr, which `GET /source` reports.
