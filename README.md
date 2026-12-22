# DRONE-A-CHARYA

AI-assisted cadastral mapping, spatial quality assurance, human-in-the-loop WebGIS verification, and versioned PMTiles publishing platform for India.

> **Important Legal & Data-Authority Disclaimer**  
> Machine-generated geometries, topology QA flags, and published PMTiles candidate layers are **machine-assisted review outputs**. They do **not** constitute legal land ownership records, official survey numbers, ULPIN assignments, or legally surveyed boundaries. Official survey records provide the reference for cadastral reconciliation, and all discrepancies require review by authorized personnel.

---

## Table of Contents

1. [Project Status & Phase Roadmap](#project-status--phase-roadmap)
2. [System Architecture](#system-architecture)
3. [Repository Folder Structure](#repository-folder-structure)
4. [Pipeline Stages](#pipeline-stages)
   - [Stage 1 — Raster Ingestion & COG Conversion](#stage-1--raster-ingestion--cog-conversion)
   - [Stage 2 — Four-Channel ONNX Inference](#stage-2--four-channel-onnx-inference)
   - [Stage 2.5 — PostGIS Topology QA Engine](#stage-25--postgis-topology-qa-engine)
   - [Stage 3 — WebGIS Editing Studio](#stage-3--webgis-editing-studio)
   - [Stage 4 (Phase F) — Versioned PMTiles Publication](#stage-4-phase-f--versioned-pmtiles-publication)
5. [Database Schema & Alembic Migrations](#database-schema--alembic-migrations)
6. [API Reference](#api-reference)
7. [Docker Services & Ports](#docker-services--ports)
8. [Environment Variables](#environment-variables)
9. [Local Development Setup](#local-development-setup)
10. [Security, Privacy & RBAC](#security-privacy--rbac)
11. [Testing & Verification](#testing--verification)
12. [Known Limitations & Production Readiness Checklist](#known-limitations--production-readiness-checklist)
13. [Planned Next Phases](#planned-next-phases)

---

## Project Status & Phase Roadmap

| Phase | Scope | Status | Verification Summary |
| --- | --- | --- | --- |
| **Phase A** | Complete codebase audit | Completed | Full architecture, DB, worker, API, ML, and UI audit completed |
| **Phase B** | Stage 1 — Raster ingestion hardening & Alembic baseline | Completed & live-verified | Live Docker/PostGIS/Redis/MinIO multipart upload, idempotency, abort, retry-enqueue, RGB-only DSM gate, RGB+DSM pairing, Alembic `0001→0002` round-trip |
| **Phase C** | Stage 2 — ONNX inference hardening | Completed & live-verified | `processing_runs` checkpoints, raised-cosine stitching, `/vsis3/` `AWSSession`, FP16→FP32 fallback, live CPU ONNX inference in `ml-worker` |
| **Phase D** | Stage 2.5 — PostGIS topology QA hardening | Completed & live-verified | Rule engine `v2.0`, deterministic `ROAD`-only seam merge, human-review/resolved flag preservation, 10 synthetic PostGIS scenarios & 3× idempotency |
| **Phase E** | Stage 3 — WebGIS editing studio hardening | Completed & live-verified | HS256 JWT + part-scoped RBAC, optimistic locking (`409`), MultiPolygon Terra Draw editing, append-only audit trigger, PII-free MVT functions |
| **Phase F** | Versioned PMTiles publication system | Completed & live-verified | Real API → Redis → Celery (`cpu_geo`) → PostGIS `ST_AsMVT` → `pmtiles==3.8.2` → MinIO (`drone-published`) → HTTP Range `206`, failure recovery, rollback |
| **Ops Fix** | Martin container PostGIS 3.4.3 compatibility & PII lockdown | Completed & live-verified | Pinned `ghcr.io/maplibre/martin:v0.15.0`, added [`martin.yaml`](martin.yaml) disabling raw table auto-publish, fixed IPv4 healthcheck |
| **Phase G** | India-wide administrative map (India → State → District → City/Town → Village → Village Part) | **Not started** | Planned next phase using LGD codes |
| **Future** | Physical-feature extraction, official record reconciliation, suspected encroachment intelligence | **Out of scope (not started)** | Deferred until core platform & Phase G are complete |

> **Honest verification note:** Interactive browser end-to-end click-through (MapLibre Live mode layers, hover tooltips, selection, Terra Draw editing, and Live ↔ PMTiles toggle) has **not** been automated in a headless browser yet. Backend, PostGIS, Celery, MinIO, TiTiler, Martin MVT, TypeScript, and Next.js build checks have been verified.

---

## System Architecture

### Service & Data-Flow Architecture

```mermaid
flowchart TB
    subgraph Client["Browser Client (Next.js 14 / React 18 / TypeScript)"]
        UI["GeoTiffUploader & CogMapViewer"]
        Map["MapLibre GL JS + Terra Draw + pmtiles protocol"]
        UI --> Map
    end

    subgraph API["FastAPI Backend (Port 8000)"]
        FastAPI["/api/v1/{uploads,jobs,features,publications}"]
        Auth["HS256 JWT + Part-Scoped RBAC (security.py)"]
        FastAPI --> Auth
    end

    subgraph Data["Persistence & Messaging"]
        PG[("PostgreSQL 16.4 + PostGIS 3.4.3\n(Port 5433 -> 5432)")]
        Redis[("Redis 7\nBroker DB 0 / Results DB 1 / PubSub")]
        MinIO[("MinIO S3-Compatible Storage\nPorts 9000 / 9001")]
        RawBkt["drone-raw (private)"]
        CogBkt["drone-cog (download)"]
        PubBkt["drone-published (download)"]
        MinIO --- RawBkt
        MinIO --- CogBkt
        MinIO --- PubBkt
    end

    subgraph Workers["Celery Workers"]
        CPU["worker (queue: cpu_geo)\nGDAL COG / Topology QA / PMTiles"]
        ML["ml-worker (queue: ml_onnx)\nONNX Runtime (CPU, FP32 default)"]
    end

    subgraph TileServers["Tile & Raster Serving"]
        TiTiler["TiTiler 0.18.5 (Port 8080)\nCOG Raster Tiles"]
        Martin["Martin v0.15.0 (Port 3001 -> 3000)\nConfig: martin.yaml (functions only)"]
    end

    %% Client interactions
    UI -->|"Presigned multipart PUT"| RawBkt
    UI -->|"REST + SSE /api/v1/jobs/{id}/stream"| FastAPI
    Map -->|"Raster tiles (COG)"| TiTiler
    Map -->|"Live MVT (mvt_cadastral_features,\nmvt_topology_flags)"| Martin
    Map -->|"HTTP Range 206 (PMTiles v3)"| PubBkt

    %% API interactions
    FastAPI -->|"SQLAlchemy / psycopg"| PG
    FastAPI -->|"Task dispatch & SSE subscribe"| Redis
    FastAPI -->|"Presign / head / abort"| MinIO

    %% Worker interactions
    Redis -->|"cpu_geo tasks"| CPU
    Redis -->|"ml_onnx tasks"| ML
    CPU -->|"Read raw / write COG & PMTiles"| MinIO
    CPU -->|"PostGIS QA, snapshots, job status"| PG
    CPU -->|"Progress events"| Redis
    ML -->|"Read COG via /vsis3/ AWSSession"| CogBkt
    ML -->|"Bulk atomic swap + processing_runs"| PG
    ML -->|"Tile progress events"| Redis

    %% Tile servers
    TiTiler -->|"S3 range reads"| CogBkt
    Martin -->|"PII-free SQL MVT functions"| PG
```

### Asynchronous Processing Pipeline

```mermaid
flowchart LR
    U["1. Multipart Upload\n(.tif/.tiff -> drone-raw)"] --> V["2. Stage 1 Worker\nValidate raster & convert\nto verified COG (drone-cog)"]
    V --> G{"DSM paired &\naligned?"}
    G -->|"No (dsm_status=missing)"| B["Blocked from AI\n(awaits /uploads/pair-dsm)"]
    G -->|"Yes (4-channel RGB+DSM)"| AI["3. Stage 2 ML Worker\n512x512 ONNX inference\n384px stride + cosine stitch"]
    AI --> QA["4. Stage 2.5 Worker\nPostGIS Topology QA v2.0\n& routing tiers"]
    QA --> R["READY_FOR_REVIEW\n(Martin MVT live tiles)"]
    R --> E["5. Stage 3 Editing Studio\nAuth + version 409 + Terra Draw\n+ append-only audit log"]
    E --> P["6. Phase F Publish\nImmutable snapshot -> ST_AsMVT\n-> PMTiles v3 -> validate\n-> MinIO -> atomic activate"]
```

---

## Repository Folder Structure

```text
drone-a-charya/
├── .env.example                                   # Root backend & Docker env template
├── .gitignore                                     # Python, Next.js, ONNX, TIFF, env ignores
├── docker-compose.yml                             # Postgres/PostGIS, Redis, MinIO, TiTiler, Martin, workers
├── martin.yaml                                    # Locks Martin to public MVT functions (blocks raw tables)
├── README.md                                      # This documentation
│
├── models/                                        # Local ONNX weights (git-ignored)
│   ├── alphacadastral_fp32.onnx                   # Default working CPU model (~762 MB)
│   └── alphacadastral_fp16.onnx                   # Fallback candidate (~384 MB; see Known Limitations)
│
├── backend/
│   ├── alembic.ini                                # Alembic configuration
│   ├── Dockerfile.worker                          # Shared Python 3.11 + GDAL worker image
│   ├── MIGRATIONS.md                              # Migration & rollback quick guide
│   ├── pytest.ini                                 # Sets pythonpath=. and testpaths=tests
│   ├── requirements.txt                           # Pinned Python dependencies
│   │
│   ├── alembic/
│   │   ├── env.py                                 # Online/offline migration runner
│   │   ├── script.py.mako                         # Revision template
│   │   └── versions/
│   │       ├── 20261221_0001_baseline_existing_schema.py
│   │       ├── 20261221_0002_stage1_ingestion_hardening.py
│   │       ├── 20261221_0003_stage2_inference_hardening.py
│   │       ├── 20261221_0004_stage2_5_topology_qa_hardening.py
│   │       ├── 20261221_0005_stage3_editing_and_audit_hardening.py
│   │       └── 20261221_0006_phase_f_publication_versions.py
│   │
│   ├── sql/                                       # Preserved fresh-DB Docker init scripts
│   │   ├── init.sql                               # Core schema (imagery_assets, processing_jobs)
│   │   ├── 02_cadastral.sql                       # cadastral_features + initial MVT function
│   │   └── 03_topology_and_audit.sql              # topology_flags, parcel_audit_logs + MVT function
│   │
│   ├── app/
│   │   ├── main.py                                # FastAPI app factory, CORS, /health, /ready
│   │   ├── api/v1/
│   │   │   ├── router.py                          # Aggregates v1 routers
│   │   │   └── endpoints/
│   │   │       ├── uploads.py                     # Multipart init/sign/complete/abort/retry/pair-dsm
│   │   │       ├── jobs.py                        # Job status & Redis SSE progress stream
│   │   │       ├── features.py                    # Auth/RBAC GET/PATCH/DELETE + audit & flag sync
│   │   │       └── publications.py                # Public & privileged PMTiles publication API
│   │   ├── core/
│   │   │   ├── config.py                          # Pydantic Settings from env vars
│   │   │   ├── exceptions.py                      # Structured domain exceptions (400/404/409/etc.)
│   │   │   ├── logging.py                         # JSON structured logging setup
│   │   │   └── security.py                        # Stdlib HS256 JWT + role/part-scope RBAC
│   │   ├── db/
│   │   │   ├── base.py                            # SQLAlchemy declarative base
│   │   │   └── session.py                         # Engine, SessionLocal, get_db dependency
│   │   ├── models/
│   │   │   ├── imagery_asset.py                   # imagery_assets ORM model
│   │   │   ├── processing_job.py                  # processing_jobs ORM model
│   │   │   └── cadastral_feature.py               # cadastral_features, topology_flags, audit ORM
│   │   ├── schemas/
│   │   │   ├── upload.py                          # Upload & DSM pairing request/response schemas
│   │   │   ├── job.py                             # Job status & Martin URL schemas
│   │   │   ├── feature.py                         # Feature detail/patch/delete/audit schemas
│   │   │   └── publication.py                     # Public & privileged publication schemas
│   │   ├── services/
│   │   │   ├── storage_service.py                 # Boto3 MinIO/S3 wrapper (presign, head, put, delete)
│   │   │   ├── upload_service.py                  # Idempotent multipart upload lifecycle & DSM pairing
│   │   │   ├── raster_service.py                  # TIFF validation, COG verification, alignment checks
│   │   │   ├── pmtiles_service.py                 # PostGIS ST_AsMVT -> PMTiles v3 build & validation
│   │   │   └── publication_service.py             # Advisory-locked snapshot, publish, rollback, retry
│   │   └── workers/
│   │       ├── celery_app.py                      # Celery queues (cpu_geo, ml_onnx) & task routes
│   │       ├── ml/
│   │       │   ├── model_loader.py                # ONNX Runtime loader, fallback, SHA-256, health check
│   │       │   ├── inference_utils.py             # Tiling, normalization, raised-cosine stitching
│   │       │   └── evaluation.py                  # IoU, Dice, Precision, Recall, Boundary F1 metrics
│   │       └── tasks/
│   │           ├── cog_task.py                    # Stage 1 validation, COG conversion, DSM gate
│   │           ├── ai_inference_task.py           # Stage 2 windowed ONNX inference & atomic DB write
│   │           ├── topology_task.py               # Stage 2.5 PostGIS topology QA engine v2.0
│   │           └── publication_task.py            # Phase F async PMTiles packaging & activation
│   │
│   └── tests/
│       ├── test_alembic_migrations.py             # Migration chain & revision safety tests
│       ├── test_uploads.py                        # Upload validation & API unit tests
│       ├── test_stage1_uploads_and_cog.py         # Idempotency, abort, retry-enqueue, DSM gate tests
│       ├── test_raster_service.py                 # TIFF/COG compliance & alignment tests
│       ├── test_model_loader.py                   # ONNX fallback, checksum, contract tests
│       ├── test_inference_utils.py                # Stitching, normalization, metrics tests
│       ├── test_ai_inference_task.py              # Checkpoints, retries, atomic swap tests
│       ├── test_topology_task.py                  # Topology QA v2.0 & preservation tests
│       ├── test_security_and_features.py          # JWT, RBAC, 409 conflict, MultiPolygon, audit tests
│       └── test_pmtiles_and_publications.py       # PMTiles archive, validation, PII exclusion tests
│
└── frontend/
    ├── .env.local.example                         # Frontend public URL template
    ├── package.json                               # Next.js 14, MapLibre GL 4.7, Terra Draw, pmtiles
    ├── package-lock.json                          # Locked npm dependencies
    ├── tsconfig.json                              # Strict TypeScript configuration
    └── src/
        ├── app/
        │   ├── globals.css                        # Application styling
        │   ├── layout.tsx                         # Root layout
        │   └── page.tsx                           # Main workflow shell (Upload -> Map/Edit)
        ├── lib/
        │   └── apiClient.ts                       # Typed fetch wrapper with Bearer token support
        ├── types/
        │   └── geo.ts                             # Shared GeoJSON, asset, job, feature, publication types
        └── features/
            ├── upload/
            │   ├── components/GeoTiffUploader.tsx # Multipart GeoTIFF upload UI
            │   ├── hooks/useMultipartUpload.ts    # Chunked upload orchestration, retry & abort
            │   └── services/uploadApi.ts          # Upload API client calls
            └── map/
                ├── components/CogMapViewer.tsx    # MapLibre + TiTiler + Martin MVT + PMTiles + Terra Draw
                ├── components/FeatureEditDrawer.tsx # Versioned inspector, 409 conflict UI, audit history
                ├── hooks/useJobPolling.ts         # Polling fallback for job status
                ├── hooks/useJobProgress.ts        # SSE consumer for live progress updates
                ├── services/featureApi.ts         # Feature GET/PATCH/DELETE API client
                └── services/publicationApi.ts     # Public & privileged publication API client
```

---

## Pipeline Stages

### Stage 1 — Raster Ingestion & COG Conversion

- **Files:** `uploads.py`, `upload_service.py`, `raster_service.py`, `storage_service.py`, `cog_task.py`
- **Capabilities:**
  - Multipart presigned S3/MinIO uploads (5 MiB minimum part size, 16 MiB default, 10 GiB max).
  - Idempotent upload completion, incomplete multipart abort & cleanup, object size & checksum verification.
  - Safe Celery enqueue recovery via `POST /api/v1/uploads/jobs/{job_id}/retry-enqueue`.
  - Raster validation: TIFF integrity, CRS, bounds, dimensions (`max_raster_dimension`), GSD/resolution, band count/order, nodata detection, RGB validation.
  - Genuine COG conversion (GDAL, `PREDICTOR=2/3`, internal tiling when larger than block size, overviews) and post-conversion compliance verification (`verify_cog_compliance`).
  - **Explicit DSM gate:** RGB-only orthomosaics succeed into Stage 1 with `dsm_status="missing"` and **do not** trigger 4-channel AI inference or silently inject zero-valued DSM bands. Valid, CRS- and alignment-checked DSMs are paired via `POST /api/v1/uploads/pair-dsm`.

### Stage 2 — Four-Channel ONNX Inference

- **Files:** `model_loader.py`, `inference_utils.py`, `evaluation.py`, `ai_inference_task.py`
- **Model contract:** Pure **ONNX Runtime** (no PyTorch, `timm`, or `transformers` imports in production code).
  - Input tensor: `input` with shape `(N, 4, 512, 512)` `float32` (RGB + DSM).
  - Output heads: `parcel_logits`, `bldg_logits`, `edge_logits`, `road_logits`, `landuse_logits (1, 5, 512, 512)`, `tangent (1, 2, 512, 512)`.
  - Default model: `alphacadastral_fp32.onnx` (CPU-verified, SHA-256 verification supported via `ONNX_EXPECTED_SHA256`, fallback path supported).
- **Capabilities:**
  - Direct COG reading via `rasterio.session.AWSSession` (`/vsis3/`).
  - Windowed `512 × 512` inference with `384 px` stride, raised-cosine `ProbabilityStitcher`, and stitch pixel safety cap (`ai_max_stitch_pixels=36_000_000`).
  - `processing_runs` provenance table with checkpoint persistence and per-tile retry (`ai_max_tile_retries=2`).
  - Non-destructive atomic swap preserving human-edited (`MAP_2_GT`) and audited features.
  - Standalone evaluation utilities in `evaluation.py` (IoU, Dice, Precision, Recall, Boundary F1).

### Stage 2.5 — PostGIS Topology QA Engine

- **File:** `topology_task.py` (`rules_version='v2.0'`)
- **Capabilities:**
  - Uses metric calculations via appropriate spatial operations (not planar degrees).
  - Deterministic seam merging restricted to compatible `ROAD` segments, preserving survivor UUIDs so repeated QA runs stay stable.
  - Does **not** treat normal spatial relationships as errors (buildings inside parcels, roads crossing parcels, and adjacent parcels sharing boundaries via `ST_Touches` are allowed).
  - Detects `INVALID_GEOMETRY`, `DUPLICATE_GEOM`, parcel overlaps, `SMALL_FRAGMENT`, and `SLIVER` candidates (restricted to `PARCEL`/`BUILDING` `< 50 m²`). Gap detection is intentionally disabled where continuous coverage cannot be asserted.
  - Idempotent upsert keyed by `flag_fingerprint` (`uq_topology_flags_machine_fingerprint`); preserves `MANUAL`, human-reviewed, and resolved flags. Stale reviewed flags are deactivated (`is_active=FALSE`) rather than deleted.
  - Records execution provenance in `qa_execution_runs` and computes routing tiers (`HIGH` at confidence `>= 0.85`).

### Stage 3 — WebGIS Editing Studio

- **Backend files:** `features.py`, `security.py`, `schemas/feature.py`, `models/cadastral_feature.py`
- **Frontend files:** `CogMapViewer.tsx`, `FeatureEditDrawer.tsx`, `featureApi.ts`, `apiClient.ts`, `geo.ts`
- **Capabilities:**
  - Server-verified HS256 JWT authentication and village-part-scoped RBAC (`viewer`, `editor`, `verifier`, `admin`). Client-supplied editor IDs are ignored.
  - Optimistic concurrency control via `cadastral_features.version` and `expected_version` (`FOR UPDATE` row lock, HTTP `409 Conflict` on stale edits).
  - Strict Polygon / MultiPolygon structure, finite WGS84 bounds, and PostGIS `ST_IsValid` validation before write.
  - Full **MultiPolygon** round-trip editing in Terra Draw (no silent loss of secondary components/rings).
  - Dirty-state tracking, unsaved-change confirmation guards, `409` reload panel, and audit history viewer.
  - Append-only `parcel_audit_logs` protected by database trigger `trg_parcel_audit_logs_append_only` (`BEFORE UPDATE OR DELETE`); foreign key `ON DELETE CASCADE` removed so audit history survives feature deletion.
  - Local flag reconciliation consistent with Phase D rules.

### Stage 4 (Phase F) — Versioned PMTiles Publication

- **Files:** `publications.py`, `publication_service.py`, `pmtiles_service.py`, `publication_task.py`, `publicationApi.ts`, `CogMapViewer.tsx`
- **Capabilities:**
  - Per-part transactional advisory lock (`pg_advisory_xact_lock`) preventing concurrent publication races.
  - Pre-publish validation: non-empty eligible dataset (`MAP_2_GT` by default; optional `allow_ai_draft`), valid EPSG:4326 geometries, zero unresolved blocking `ERROR` topology flags.
  - Freezes eligible features into immutable `publication_snapshot_features` (strictly non-PII) with deterministic SHA-256 `source_snapshot_hash`.
  - Generates **PMTiles v3** archives using PostGIS `ST_AsMVT` + Protomaps `pmtiles==3.8.2` (`pmtiles_max_tiles=5000` safety cap).
  - Verifies archive magic header (`PMTiles\x03`), tile metadata, bounds, and SHA-256 using bounded file reads.
  - Uploads to immutable versioned MinIO keys (`published/{part_id}/v{version}/{publication_id}.pmtiles`), verifies `head_object` size, and **atomically activates** (`is_current=TRUE`, superseding prior active version) only after all checks pass.
  - Failure recovery deletes unactivated uploaded objects, marks the failed record `status='failed'`, and keeps the previous published version active.
  - Supports **rollback** to previously published versions and **retry** of failed publications.
  - Strictly excludes restricted fields (`owner_name`, `survey_no`, `ulpin`, `review_note`, `reviewed_by`, `editor_id`) from snapshots, tiles, and public endpoints.
  - MapLibre registers the `pmtiles` protocol and supports switching between **Live (Martin MVT)** and **PMTiles (Published)** views with version selection.

---

## Database Schema & Alembic Migrations

Original Docker init scripts under `backend/sql/` are preserved untouched for fresh PostgreSQL/PostGIS deployments. All schema evolution is managed non-destructively via Alembic (current head: **`20261221_0006`**):

| Revision | Description |
| --- | --- |
| `20261221_0001` | Idempotent baseline matching `init.sql`, `02_cadastral.sql`, and `03_topology_and_audit.sql` (refuses automatic `downgrade()` to protect existing data) |
| `20261221_0002` | Stage 1 additive columns, FKs, check constraints, and indexes on `imagery_assets` and `processing_jobs` |
| `20261221_0003` | Stage 2 `processing_runs` provenance table and `cadastral_features.processing_run_id` FK (`ON DELETE SET NULL`) |
| `20261221_0004` | Stage 2.5 `qa_execution_runs`, extended `topology_flags` (`source`, `review_status`, `rule_code`, `flag_fingerprint`, `qa_run_id`, `is_active`, reviewer metadata, `details_json`, `updated_at`), and `uq_topology_flags_machine_fingerprint` partial unique index |
| `20261221_0005` | Stage 3 `cadastral_features.version`, dropped `ON DELETE CASCADE` on `parcel_audit_logs`, attribute snapshot columns, append-only trigger `trg_parcel_audit_logs_append_only`, PII-stripped `mvt_cadastral_features`, and `is_active = TRUE` filtering in `mvt_topology_flags` |
| `20261221_0006` | Phase F `publication_versions` (partial unique index `uq_publication_versions_one_current` where `is_current = TRUE`) and `publication_snapshot_features` (immutable non-PII snapshot with GIST index) |

### Key Tables

- `imagery_assets` — Source raster & paired DSM asset records, CRS/bounds/GSD metadata, validation & `dsm_status`, COG keys & checksums.
- `processing_jobs` — Durable job lifecycle (`status`, `progress_percent`, `stage`, `attempt_count`, `enqueue_status`, `celery_task_id`, `result_json`).
- `processing_runs` — Stage 2 ML inference run provenance, model path/checksum, tile checkpoints.
- `cadastral_features` — Candidate/approved geometries (`MULTIPOLYGON`, SRID `4326`), `stage` (`MAP_1_AI` / `MAP_2_GT`), `version`, confidence, routing tier, restricted land-record attributes (excluded from public tiles).
- `qa_execution_runs` — Stage 2.5 topology QA execution provenance and rule version.
- `topology_flags` — Machine-generated and manual QA findings with fingerprint deduplication and preserved human-review state.
- `parcel_audit_logs` — Append-only geometry & attribute change history surviving feature deletion.
- `publication_versions` — Versioned PMTiles lifecycle (`processing`, `publishing`, `published`, `failed`, `superseded`), checksums, active pointer.
- `publication_snapshot_features` — Frozen, non-PII geometries used to build each immutable PMTiles archive.

### Migration Commands

Always back up PostgreSQL (`pg_dump`) before running migrations in production. Run from `backend/`:

```powershell
# Inspect current revision
alembic current

# Upgrade fresh or existing DB to head (non-destructive)
alembic upgrade head

# Preview SQL without executing
alembic upgrade head --sql

# Roll back one step (example)
alembic downgrade 20261221_0005
```

---

## API Reference

All routes below are prefixed with `/api/v1` (except `/health` and `/ready`).

### Health

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Liveness probe |
| `GET` | `/ready` | Public | Readiness probe (verifies PostgreSQL connectivity; returns `503` if degraded) |

### Uploads (`/api/v1/uploads`)

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/v1/uploads/init` | Public* | Initialize multipart upload & DB records |
| `POST` | `/api/v1/uploads/sign-parts` | Public* | Generate presigned S3/MinIO URLs for multipart chunks |
| `POST` | `/api/v1/uploads/complete` | Public* | Complete upload (idempotent), verify size/checksum, enqueue COG task |
| `POST` | `/api/v1/uploads/abort` | Public* | Abort incomplete multipart upload & clean up |
| `POST` | `/api/v1/uploads/jobs/{job_id}/retry-enqueue` | Public* | Recover/re-enqueue a COG job after broker failure |
| `POST` | `/api/v1/uploads/pair-dsm` | Public* | Validate & pair a compatible DSM asset to an orthomosaic |

### Jobs (`/api/v1/jobs`)

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/v1/jobs/{job_id}` | Public* | Fetch job status, counts, and scoped Martin tile URLs |
| `GET` | `/api/v1/jobs/{job_id}/stream` | Public* | Server-Sent Events (SSE) progress stream backed by Redis Pub/Sub |

> *\*Production note:* Upload and job endpoints currently lack interactive auth middleware in this development phase; place them behind authenticated API gateway/RBAC policies before public deployment.

### Features (`/api/v1/features`)

| Method | Path | Auth & Scope | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/v1/features/{feature_id}` | `get_current_user` + part scope | Fetch full feature geometry, active flags, and audit history |
| `PATCH` | `/api/v1/features/{feature_id}` | `require_editor` (`editor`/`verifier`/`admin`) + part scope | Update geometry/attributes with `expected_version` (`409` on conflict), strict validation, audit insert, and flag sync |
| `DELETE` | `/api/v1/features/{feature_id}` | `require_editor` + part scope | Delete feature while preserving append-only audit history |

### Publications (`/api/v1/publications`)

| Method | Path | Auth & Scope | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/v1/publications/public/{part_id}` | Public (non-PII) | Return active published PMTiles metadata & URL |
| `GET` | `/api/v1/publications/public/{part_id}/versions` | Public (non-PII) | List published non-PII archive versions |
| `POST` | `/api/v1/publications/{part_id}` | `require_publisher` (`verifier`/`admin`) + part scope | Snapshot, validate, and enqueue async PMTiles publication |
| `GET` | `/api/v1/publications/{part_id}` | `get_current_user` + part scope | List full lifecycle publication records (including failed/processing) |
| `POST` | `/api/v1/publications/{part_id}/rollback` | `require_publisher` + part scope | Atomically roll back active pointer to an earlier valid version |
| `POST` | `/api/v1/publications/jobs/{publication_id}/retry` | `require_publisher` + part scope | Retry a failed publication job |

---

## Docker Services & Ports

Defined in [`docker-compose.yml`](docker-compose.yml):

| Service | Container | Image / Build | Host Port | Queue / Notes |
| --- | --- | --- | --- | --- |
| `postgres` | `drone-acharya-postgres` | `postgis/postgis:16-3.4` | `5433` → `5432` | PostGIS `3.4.3`, healthchecked, volume `postgres_data` |
| `redis` | `drone-acharya-redis` | `redis:7-alpine` | `6379` → `6379` | Celery broker (DB `0`), results (DB `1`), SSE Pub/Sub |
| `minio` | `drone-acharya-minio` | `pgsty/minio:latest` | `9000` (API), `9001` (Console) | S3-compatible object storage, volume `minio_data` |
| `minio-init` | `drone-acharya-minio-init` | `pgsty/mc:latest` | — | Creates `drone-raw`, `drone-cog` (`download`), `drone-published` (`download`) |
| `titiler` | `drone-acharya-titiler` | `ghcr.io/developmentseed/titiler:0.18.5` | `8080` → `8000` | Dynamic COG raster tile server |
| `martin` | `drone-acharya-martin` | `ghcr.io/maplibre/martin:v0.15.0` | `3001` → `3000` | **Pinned for PostGIS 3.4.3 compatibility**; mounts [`martin.yaml`](martin.yaml) (SQL MVT functions only, raw tables blocked); IPv4 healthcheck |
| `worker` | `drone-acharya-worker` | `backend/Dockerfile.worker` | — | Celery `cpu_geo` (`--concurrency=1`): COG, Topology QA, PMTiles (`pmtiles==3.8.2`) |
| `ml-worker` | `drone-acharya-ml-worker` | `backend/Dockerfile.worker` | — | Celery `ml_onnx` (`-P solo --concurrency=1`): ONNX Runtime CPU inference (`./models` mounted `:ro`) |

> **Why Martin is pinned to `v0.15.0`:** Martin 2.x requires PostGIS `3.5.0+` and crash-loops against `postgis/postgis:16-3.4`. Martin `v0.15.0` supports PostGIS `3.4.3` natively and preserves the `/{function}/{z}/{x}/{y}?part_id=...` URL contract. Mounting [`martin.yaml`](martin.yaml) prevents auto-publishing raw tables (such as `cadastral_features` and `parcel_audit_logs`), closing a potential PII leak.

---

## Environment Variables

Copy [`.env.example`](.env.example) → `.env` and [`frontend/.env.local.example`](frontend/.env.local.example) → `frontend/.env.local`. Never commit populated env files or secrets.

### Backend & Infrastructure (`.env`)

| Variable | Default / Example | Description |
| --- | --- | --- |
| `APP_ENV` / `LOG_LEVEL` | `development` / `INFO` | Runtime environment & log level |
| `API_V1_PREFIX` | `/api/v1` | FastAPI router prefix |
| `CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | Allowed CORS origins (comma-separated) |
| `AUTH_SECRET_KEY` | *(required, unset by default)* | Secret key for HS256 JWT verification; privileged endpoints return `503` if unset |
| `AUTH_TOKEN_TTL_SECONDS` | `3600` | Token TTL helper default |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` / `POSTGRES_PORT` | `postgres` / *(set strong secret)* / `drone_acharya` / `5433` | PostgreSQL container & port mapping (avoids native Windows Postgres on `5432`) |
| `DATABASE_URL` | `postgresql+psycopg://...@localhost:5433/drone_acharya` | SQLAlchemy / Alembic DSN |
| `REDIS_URL` / `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | `redis://localhost:6379/0` / `/0` / `/1` | Redis & Celery URLs |
| `S3_ENDPOINT_URL` / `S3_PUBLIC_ENDPOINT_URL` | `http://localhost:9000` | Internal vs browser-accessible S3/MinIO endpoints |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_REGION` | *(set strong creds)* / `us-east-1` | MinIO / S3 credentials & region |
| `S3_BUCKET_RAW` / `S3_BUCKET_COG` / `S3_BUCKET_PUBLISHED` | `drone-raw` / `drone-cog` / `drone-published` | Storage buckets |
| `S3_PRESIGN_EXPIRY_SECONDS` | `3600` | Presigned URL expiry |
| `MULTIPART_PART_SIZE_BYTES` / `MAX_UPLOAD_SIZE_BYTES` | `16777216` / `10737418240` | 16 MiB part size, 10 GiB max upload |
| `TITILER_PUBLIC_URL` / `MARTIN_PUBLIC_URL` | `http://localhost:8080` / `http://localhost:3001` | Public tile URLs emitted by API |
| `PMTILES_MIN_ZOOM` / `PMTILES_MAX_ZOOM` / `PMTILES_MAX_TILES` | `12` / `20` / `5000` | PMTiles packaging bounds & tile safety cap |
| `ONNX_MODEL_PATH` / `ONNX_MODEL_FALLBACK_PATH` | `/app/models/alphacadastral_fp32.onnx` / `..._fp16.onnx` | Primary & fallback ONNX models |
| `ONNX_EXPECTED_SHA256` | *(optional)* | Optional SHA-256 verification of loaded ONNX model |
| `AI_TILE_SIZE` / `AI_TILE_STRIDE` / `AI_MAX_STITCH_PIXELS` | `512` / `384` / `36000000` | Windowed inference geometry & memory guard |
| `AI_RGB_NORMALIZATION` / `AI_DSM_NORMALIZATION` / `AI_MAX_TILE_RETRIES` | `unit_scale` / `global_minmax` / `2` | Normalization mode & tile retry cap |
| `WORKER_TMP_DIR` / `MAX_DSM_RESOLUTION_RATIO` / `MAX_RASTER_DIMENSION` | `/tmp/drone_work` / `2.0` / `200000` | Worker scratch & Stage 1 limits |

### Frontend (`frontend/.env.local`)

| Variable | Example |
| --- | --- |
| `NEXT_PUBLIC_API_BASE_URL` | `http://localhost:8000/api/v1` |
| `NEXT_PUBLIC_TITILER_URL` | `http://localhost:8080` |
| `NEXT_PUBLIC_MARTIN_URL` | `http://localhost:3001` |

---

## Local Development Setup

Designed to run comfortably on a **Windows 11 laptop with 16 GB RAM and no dedicated GPU**.

### 1. Prerequisites

- Docker Desktop
- Python 3.11+ (tested with Python 3.13 locally, 3.11 in worker containers)
- Node.js 18+/20+ & npm
- Local ONNX weights placed in `models/` (`alphacadastral_fp32.onnx`)

### 2. Configure Environment

```powershell
Copy-Item .env.example .env
Copy-Item frontend\.env.local.example frontend\.env.local
# Edit .env and set a strong AUTH_SECRET_KEY (and production credentials if deploying)
```

### 3. Start Infrastructure & Workers

```powershell
docker compose up -d postgres redis minio minio-init titiler martin worker ml-worker
docker compose ps
```

### 4. Run Database Migrations

```powershell
cd backend
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m alembic upgrade head
.\venv\Scripts\python.exe -m alembic current
```

Expected revision: `20261221_0006 (head)`.

### 5. Run the FastAPI Backend

```powershell
cd backend
.\venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

Verify health: `http://localhost:8000/health` and `http://localhost:8000/ready`.

### 6. Run the Next.js Frontend

```powershell
cd frontend
npm install
npm run dev
```

*(On Windows PowerShell where `npm.ps1` execution policy blocks scripts, use `cmd /c "npm run dev"`, `cmd /c "npm run typecheck"`, `cmd /c "npm run build"`.)*

### 7. Generate a Local Dev JWT (for privileged Feature/Publication APIs)

```powershell
cd backend
.\venv\Scripts\python.exe -c "from app.core.security import create_access_token; print(create_access_token(user_id='dev_verifier', role='verifier', allowed_part_ids=['<part_id>'], secret_key='<YOUR_AUTH_SECRET_KEY>'))"
```

---

## Security, Privacy & RBAC

- **Authentication:** Standard-library HMAC-SHA256 JWT (`app/core/security.py`). Fails closed (`503`) if `AUTH_SECRET_KEY` is unset. Never accepts client-supplied editor or creator identities.
- **Role-Based Access Control:**
  - `viewer` — Read scoped features & publication records.
  - `editor` — `viewer` + edit/delete features within `allowed_part_ids`.
  - `verifier` — `editor` + publish, rollback, and retry PMTiles publications within `allowed_part_ids`.
  - `admin` — Unrestricted wildcard part scope (`allowed_part_ids=None`).
- **PII Protection:**
  - Public Martin endpoints expose **only** `mvt_cadastral_features` and `mvt_topology_flags` via [`martin.yaml`](martin.yaml) (`auto_publish.tables: false`). Raw table endpoints (e.g., `/cadastral_features/{z}/{x}/{y}`) return `404`.
  - `mvt_cadastral_features` and PMTiles snapshots strip `owner_name`, `survey_no`, `ulpin`, `review_note`, `reviewed_by`, and `editor_id`.
  - Public publication metadata endpoints return zero creator/owner fields.
- **Audit Integrity:** `parcel_audit_logs` is enforced append-only by PostgreSQL trigger `trg_parcel_audit_logs_append_only` (`BEFORE UPDATE OR DELETE`) and survives ordinary feature deletion.
- **Unresolved deployment dependency:** Interactive login / SSO identity provider UI is not yet built; tokens must currently be issued by an external auth service or CLI helper.

---

## Testing & Verification

### Backend Automated Tests

Run from `backend/` (uses `pytest.ini` with `pythonpath = .`):

```powershell
# Full backend unit & regression suite
.\venv\Scripts\python.exe -m pytest -q

# Focused PMTiles & publication tests
.\venv\Scripts\python.exe -m pytest tests\test_pmtiles_and_publications.py -q

# Python syntax compilation check
.\venv\Scripts\python.exe -m compileall app tests
```

Last recorded full backend run (prior to Martin ops fix): **`57 passed, 0 failed`**.  
Last recorded `test_pmtiles_and_publications.py` regression run: **`3 passed, 0 failed`**.

### Frontend Checks

```powershell
cd frontend
cmd /c "npm run typecheck"
cmd /c "npm run build"
```

Last recorded frontend checks: `tsc --noEmit` exit `0`, `next build` exit `0`.

### Tile Server Verification

```powershell
# Martin health & restricted catalog (must list ONLY mvt_cadastral_features and mvt_topology_flags)
curl.exe http://localhost:3001/health
curl.exe http://localhost:3001/catalog

# Verify raw table endpoint is blocked (must return 404)
curl.exe -s -o NUL -w "%{http_code}\n" http://localhost:3001/cadastral_features/0/0/0
```

---

## Known Limitations & Production Readiness Checklist

1. **No interactive login / SSO UI:** HS256 JWT enforcement is live on editing and publication APIs, but an identity provider / login flow must be integrated before production rollout.
2. **Upload & job endpoints lack auth middleware:** `/api/v1/uploads/*` and `/api/v1/jobs/*` should be gated behind RBAC / gateway auth in production.
3. **ONNX FP16 model broken on `onnxruntime 1.32.0`:** `alphacadastral_fp16.onnx` fails with a `Cast_2 float16/float` type mismatch; `alphacadastral_fp32.onnx` is configured as the default CPU model. Training-time normalization constants are not embedded in the repo or ONNX metadata.
4. **Martin `v0.15.0` pinned for PostGIS `3.4.3`:** Upgrading to Martin 2.x requires upgrading PostgreSQL/PostGIS to `3.5+` and validating route compatibility. Startup warnings about unindexed geometry columns on `parcel_audit_logs` and `tiger.*` are harmless because `auto_publish.tables: false` blocks serving them.
5. **PMTiles tile safety cap (`5000` tiles):** PostGIS `ST_AsMVT` + Python `pmtiles==3.8.2` handles village-part archives cleanly. District/state-scale archives should adopt `tippecanoe` or partitioned generation.
6. **Celery worker user:** Worker containers currently run as `root` (standard Celery `SecurityWarning`). Switch to a non-root UID before production deployment.
7. **Automated browser E2E pending:** End-to-end Playwright/browser verification of the Next.js UI (Live MVT layers, Terra Draw MultiPolygon editing, conflict recovery, Live ↔ PMTiles switching) has not yet been automated.
8. **Backups, secrets & TLS:** Replace default MinIO/Postgres credentials, terminate TLS via reverse proxy, restrict `drone-raw` and DB ports to private networks, and schedule automated `pg_dump` + object-storage backups before production go-live.
9. **Martin & TiTiler public exposure:** For production, front public tile endpoints with CDN caching, rate limiting, and proper `S3_PUBLIC_ENDPOINT_URL` / reverse-proxy headers.

---

## Planned Next Phases

- **Phase G — India-Wide Administrative Map:** Authoritative LGD-coded hierarchy (`India → State → District → City/Town → Village → Village Part`), indexed administrative queries, zoom-dependent layers, PMTiles discovery, publication status indicators, and clear missing-data states (never implying unpublished villages have verified cadastral data).
- **Future Intelligence Modules (not started):**
  1. AI physical-feature extraction expansion.
  2. Official survey & land-record reconciliation.
  3. Suspected encroachment intelligence (human-reviewed review findings only).
