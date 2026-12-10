# AETHEL — event-driven video processing pipeline

AETHEL watches a folder for new recordings and turns each one into short and long edited videos without manual work. It deduplicates the file, transcribes and analyzes it, detects highlights, plans each edit as an Edit Decision List (EDL), renders it with FFmpeg, checks the result, writes the title and description, and uploads it to YouTube as a private video.

> **Personal study project.** I built AETHEL to learn and practice a production-style Python backend: FastAPI, SQLAlchemy with Alembic migrations, Redis queues with RQ, a multi-service Docker Compose setup, OAuth with the YouTube Data API and a React dashboard for observability.
>
> **About this repository:** a curated copy of the source code for portfolio review: the API, the workers, the shared package, the dashboard, specs and the end-to-end test script. Docker, migrations and configuration files stay in the private repository, so this copy is not meant to run as is.

## What it does

1. **Watch:** a watcher service scans the input folder, waits until a file stops growing, hashes it (SHA-256) and skips duplicates by name, path or hash.
2. **Analyze:** `ffprobe` metadata, audio extraction and transcription with timestamped segments (faster-whisper).
3. **Detect highlights:** transcript keywords and frame analysis with OpenCV find the strongest moments.
4. **Plan:** each output (short or long summary) is described as a versioned EDL in JSON before anything is rendered.
5. **Render:** a render worker turns each EDL into an MP4 with FFmpeg and generates a thumbnail.
6. **Quality check:** every output is validated (duration limits per output type, resolution, audio) and gets a JSON quality report.
7. **Metadata:** titles, descriptions and tags are generated for each output.
8. **Upload:** outputs are uploaded to YouTube as private videos through a throttled queue that respects API and channel upload limits.

Every stage writes its artifacts to disk, records them in PostgreSQL and moves the video to the next status, so a failure is visible and isolated to one stage:

```
DISCOVERED → QUEUED → ANALYZED → HIGHLIGHTED → PLANNED → RENDERED → READY_FOR_METADATA → DONE
```

## What I practiced

- **Service decomposition:** an API, a watcher and seven workers (analysis, highlight, planning, render, quality, metadata, YouTube) run as separate containers that talk only through Redis queues and PostgreSQL.
- **Database migrations:** SQLAlchemy models in a shared package and Alembic migrations applied on startup.
- **Idempotent ingestion:** stable-size detection and hash-based deduplication so the same file is never processed twice.
- **External APIs:** OAuth 2.0 with the YouTube Data API, private uploads, thumbnail upload and handling of upload-limit errors with retry intervals.
- **Operations from the UI:** start, pause and rescan the pipeline, see queue sizes, edit settings stored in the database, reset processing state and clean work folders.
- **End-to-end testing:** a scripted integration test uploads a real video and validates every status transition, the EDL schema and the output files ([docs/pipeline-test.md](docs/pipeline-test.md)).
- **Spec-driven development:** features are written as specs before implementation ([specs/](specs/)).

## Architecture

```mermaid
flowchart TD
    IN[input folder] --> WA[watcher]
    WA --> AN[analysis worker]
    AN --> HI[highlight worker]
    HI --> PL[planning worker]
    PL --> RE[render worker]
    RE --> QA[quality worker]
    QA --> MD[metadata worker]
    MD --> YT[YouTube upload worker]
    YT --> Y{{YouTube Data API}}
    DASH[dashboard<br/>React + Vite] --> API[api<br/>FastAPI]
    API --> DB[(PostgreSQL)]
    API --> R[(Redis / RQ)]
```

Each arrow between workers is a job placed on the next Redis queue; every worker records its status and artifacts in PostgreSQL.

## Tech stack

| Area | Tools |
| --- | --- |
| Backend | Python, FastAPI, SQLAlchemy, Alembic, Pydantic |
| Queues | Redis, RQ |
| Media and AI | FFmpeg, ffprobe, faster-whisper, OpenCV |
| Integrations | YouTube Data API (OAuth 2.0) |
| Frontend | React, TypeScript, Vite |
| Ops | Docker Compose |

## API overview

| Area | Endpoints |
| --- | --- |
| Health | `GET /health` |
| Videos | `POST /videos/upload`, `GET /videos`, `GET /videos/{id}` |
| Pipeline | `GET /pipeline/status`, `POST /pipeline/start`, `POST /pipeline/pause`, `POST /pipeline/scan-input` |
| Outputs | `GET /outputs`, `PATCH /outputs/{id}/metadata`, `GET /outputs/{id}/quality-report`, `GET /outputs/{id}/metadata` |
| YouTube | `GET /youtube/status`, `GET /youtube/auth-url`, `POST /youtube/enable-upload`, `POST /youtube/upload-pending`, `GET /youtube/upload-activity` |
| Settings | `GET /settings`, `PUT /settings/{key}`, `POST /settings/seed`, `POST /settings/test-paths` |

## Project structure

```
apps/api            FastAPI service: videos, pipeline control, outputs, YouTube, settings, admin
apps/workers        Watcher and RQ workers: analysis, highlights, planning, rendering,
                    quality, metadata, thumbnails, YouTube upload
apps/dashboard      React + Vite dashboard
packages/shared     Shared Python package: settings, database models, upload scheduler
specs/              Feature specifications
docs/               Pipeline and end-to-end test documentation
scripts/            End-to-end pipeline test
```

## License

All rights reserved. The code is published for portfolio review only; reuse, redistribution or commercial use requires written permission from the author.

## Author

Pedro Obara — full stack developer (Python, Node.js, React).
[LinkedIn](https://www.linkedin.com/in/pedro-henrique-brito-obara-b909a923b) · [GitHub](https://github.com/Brabodopedro)
