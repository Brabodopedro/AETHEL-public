# AETHEL — Pipeline End-to-End Test (Phase 7A)

This document describes the Phase 7A end-to-end pipeline test: a shell-based integration test that uploads a real video file and validates the complete processing flow from upload through metadata generation.

---

## What the test does

1. **Health check** — confirms the API is reachable and postgres/redis are healthy.
2. **Upload** — sends the video via `POST /videos/upload`, which places it in `storage/input/`.
3. **Watcher registration** — polls `GET /videos?filename=<name>` until the filesystem watcher picks up the file and registers it in the database.
4. **Status polling** — polls `GET /videos/{id}` and prints each status transition in real time.
5. **Output polling** — once the video is rendered, polls `GET /outputs?video_id={id}` until all render outputs reach a terminal success status.
6. **EDL validation** — reads every EDL JSON from `storage/workdir/{video_id}/edl/` and verifies the presence of all required keys: `version`, `video_id`, `output_type`, `target`, `segments`, `captions`, `render`, `metadata`.
7. **Output file check** — verifies that each `output_path` reported by the API points to an existing file.
8. **Summary** — prints elapsed time, video_id, and per-output summary; exits 0 on success.

### Expected pipeline

```
Upload → Analysis Worker → Highlight Worker → Planning Worker
       → Render Worker → Quality Worker → Metadata Worker → READY_FOR_UPLOAD
```

### Expected video status transitions

```
DISCOVERED → QUEUED → ANALYZING → ANALYZED
→ QUEUED_FOR_HIGHLIGHT → HIGHLIGHTING → HIGHLIGHTED
→ QUEUED_FOR_PLANNING  → PLANNING    → PLANNED
→ QUEUED_FOR_RENDER    → RENDERING   → RENDERED
→ READY_FOR_METADATA   (→ DONE when all outputs are uploaded)
```

### Expected render output status transitions

```
PLANNED → QUEUED_FOR_RENDER → RENDERING → RENDERED
→ QUEUED_FOR_QUALITY → QUALITY_CHECKING → READY_FOR_METADATA
→ QUEUED_FOR_METADATA → GENERATING_METADATA → READY_FOR_UPLOAD
```

---

## Requirements

| Tool   | Purpose                                      |
| ------ | -------------------------------------------- |
| `curl` | HTTP requests to the API                     |
| `jq`   | JSON parsing                                 |
| `bash` | Script runtime (≥ 4.x; macOS ships bash 3.2) |

> On macOS, install bash 5 via Homebrew if you encounter issues:
> `brew install bash` then use `bash scripts/test_pipeline.sh …`

Docker services that must be running:

```
api, watcher, worker-analysis, worker-highlight, worker-planning,
worker-render, worker-quality, worker-metadata, postgres, redis
```

---

## Running the test

### via Makefile (recommended)

```bash
# Start all services first
make up

# Run migrations
make migrate

# Run the E2E test
make test-pipeline VIDEO=./samples/test-clip.mp4
```

### Directly

```bash
bash scripts/test_pipeline.sh ./samples/test-clip.mp4
```

### With custom settings

```bash
AETHEL_API_URL=http://localhost:8000 \
AETHEL_POLL_INTERVAL=3 \
AETHEL_TIMEOUT_SECONDS=600 \
bash scripts/test_pipeline.sh ./samples/test-clip.mp4
```

---

## Environment variables

| Variable                 | Default                 | Description                                    |
| ------------------------ | ----------------------- | ---------------------------------------------- |
| `AETHEL_API_URL`         | `http://localhost:8000` | Base URL of the AETHEL API                     |
| `AETHEL_POLL_INTERVAL`   | `5`                     | Seconds between status polls                   |
| `AETHEL_TIMEOUT_SECONDS` | `900`                   | Total timeout for the entire pipeline (15 min) |

---

## Expected output

```
═══ AETHEL E2E Pipeline Test ═══
[AETHEL] Video file : ./samples/test-clip.mp4
[AETHEL] API        : http://localhost:8000
[AETHEL] Timeout    : 900s
[AETHEL] Started    : 2025-05-25 14:00:00

Step 1 — Health check
[OK] API is healthy

Step 2 — Upload video
[OK] Uploaded as: test-clip.mp4

Step 3 — Waiting for watcher to register video
[AETHEL] Polling GET /videos?filename=test-clip.mp4 (max 60s) ...
[AETHEL] [+0m05s] Video registered — video_id=42

Step 4 — Polling pipeline status (video_id=42)
[AETHEL] [+0m05s] Video status → QUEUED
[AETHEL] [+0m10s] Video status → ANALYZING
...
[AETHEL] [+3m20s] Video status → RENDERED
[OK] [+3m20s] Video reached render-complete status: RENDERED

Step 5 — Polling render outputs (video_id=42)
...
[OK] [+5m45s] All render outputs reached terminal success status.

Step 6 — Validating EDL files
[OK] EDL validated: 42_short_1.json
[OK] EDL validated: 42_long_summary_2.json

Step 7 — Checking rendered output files
[OK] Output exists: storage/output/shorts/42_short_1.mp4

═══ Test Summary ═══
[OK] video_id        : 42
[OK] filename        : test-clip.mp4
[OK] elapsed time    : 5m45s

  output id=1 type=SHORT status=READY_FOR_UPLOAD path=storage/output/shorts/42_short_1.mp4
  output id=2 type=LONG_SUMMARY status=READY_FOR_UPLOAD path=storage/output/long/42_long_summary_2.mp4

[OK] Pipeline test PASSED ✔
```

---

## Exit codes

| Code | Meaning                                                           |
| ---- | ----------------------------------------------------------------- |
| `0`  | All pipeline stages passed                                        |
| `1`  | Failure (upload error, FAILED status, timeout, EDL invalid, etc.) |

---

## Common failures

### API not reachable

```
[FAIL] API is not reachable at http://localhost:8000. Is docker compose up?
```

Run `make up` and wait a few seconds for services to start, then retry.

### Watcher not registering the video

```
[FAIL] Watcher did not register the video within 60s.
```

Check that the `watcher` service is running and not in error:

```bash
docker compose logs watcher
```

Confirm that the file extension is accepted (`.mp4`, `.mov`, `.m4v`, `.avi`, `.mkv`, `.webm`).

### Pipeline timeout

```
[FAIL] Pipeline timed out after 900s. Last video status: ANALYZING
```

The workers may be stuck. Inspect logs:

```bash
docker compose logs worker-analysis worker-highlight worker-planning worker-render worker-quality worker-metadata
```

### Video entered FAILED status

```
[FAIL] Video entered terminal failure state: FAILED
[FAIL] Error: ffprobe failed — ...
```

The error message from the database is printed. Inspect worker logs for the full traceback.

### Render output FAILED

```
[FAIL] One or more render outputs entered FAILED status.
```

Check render worker logs:

```bash
docker compose logs worker-render
```

---

## Viewing all service logs

```bash
make logs
```

Which runs:

```bash
docker compose logs -f api dashboard watcher \
  worker-analysis worker-highlight worker-planning worker-render \
  worker-quality worker-metadata postgres redis
```

---

## Placing test videos

Drop video files in the `samples/` directory (git-ignored, except `.gitkeep`):

```bash
cp ~/Downloads/my-test-clip.mp4 samples/
make test-pipeline VIDEO=./samples/my-test-clip.mp4
```

---

## Future: AETHEL Vision Reasoner (not yet implemented)

> **Status**: Planned — not yet implemented.

A future module, the **AETHEL Vision Reasoner**, will be inserted between the Analysis Worker and the Planner Worker. It will use a multimodal vision-language model (**Qwen/Qwen3-VL-8B-Thinking**) to perform deep visual analysis of the video frames, producing a structured artifact `visual_reasoning_events.json` in `storage/workdir/{video_id}/`.

This output will feed additional context into the planning stage, enabling highlight detection that is grounded in visual events (e.g. kill streaks, loot discoveries, near-death moments) rather than transcript alone.

When implemented, the expected video status transitions will include two new states:

```
… → ANALYZED → QUEUED_FOR_VISION → VISION_REASONING → VISION_REASONED → QUEUED_FOR_HIGHLIGHT → …
```

**Nothing in the current codebase or test suite references this module.** This section exists to document the architectural intent.
