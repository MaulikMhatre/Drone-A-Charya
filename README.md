# Drone-A-Charya

**AI-assisted cadastral mapping, multi-source geospatial reconciliation, human-in-the-loop WebGIS verification, and versioned PMTiles publishing platform for India.**

![Next.js 14](https://img.shields.io/badge/Next.js-14.2-0f172a?logo=next.js)
![FastAPI](https://img.shields.io/badge/FastAPI-Python%203.11+-0f6b63?logo=fastapi)
![PostGIS 3.4.3](https://img.shields.io/badge/PostgreSQL%2016-PostGIS%203.4.3-336791?logo=postgresql)
![MapLibre GL](https://img.shields.io/badge/MapLibre%20GL-4.7-396cb2)
![ONNX Runtime](https://img.shields.io/badge/ONNX%20Runtime-CPU%20FP32-005ced?logo=onnx)
![PMTiles v3](https://img.shields.io/badge/PMTiles-v3-2dd4bf)

> **Legal & Data-Authority Notice**  
> Machine-generated geometries, topology QA findings, reconciliation metrics, and published PMTiles candidate layers are **review aids**, not legal land ownership records, official survey numbers, ULPIN assignments, or legally surveyed boundaries. A spatial discrepancy does not establish encroachment or a legal boundary violation; authoritative survey records remain the legal reference and all findings require review by authorized personnel.

---

## Table of Contents

1. [Platform Capabilities](#platform-capabilities)
2. [System Architecture](#system-architecture)
   - [Service & Data-Flow Topology](#service--data-flow-topology)
   - [End-to-End Land Investigation Workflow](#end-to-end-land-investigation-workflow)
   - [Authentication, RBAC & Tile Proxy Flow](#authentication-rbac--tile-proxy-flow)
   - [Core Domain Entity-Relationship Diagram](#core-domain-entity-relationship-diagram)
3. [Application Modules & Routes](#application-modules--routes)
4. [Repository Structure](#repository-structure)
5. [Core Subsystems](#core-subsystems)
6. [Database Schema & Migrations](#database-schema--migrations)
7. [API Reference](#api-reference)
8. [Docker Services & Ports](#docker-services--ports)
9. [Environment Configuration](#environment-configuration)
10. [Local Development Setup](#local-development-setup)
11. [Security, Privacy & RBAC](#security-privacy--rbac)
12. [Testing & Verification](#testing--verification)
13. [Operational Notes & Known Limitations](#operational-notes--known-limitations)
14. [Data Attribution & Documentation](#data-attribution--documentation)

---

## Platform Capabilities

| Area | Capabilities |
| --- | --- |
| **Raster Ingestion & COG** | Multipart presigned S3/MinIO GeoTIFF uploads, checksum & size verification, idempotent completion, abort/cleanup, safe enqueue recovery, GDAL Cloud-Optimized GeoTIFF conversion, strict RGB+DSM CRS/resolution/alignment pairing gate. |
| **AI Feature Extraction** | Pure ONNX Runtime CPU inference (`4 × 512 × 512` RGB+DSM input), direct `/vsis3/` COG reads, raised-cosine tile stitching, checkpointed `processing_runs` provenance, non-destructive atomic DB swap preserving human-verified features. |
| **Topology Quality Assurance** | Metric PostGIS rule engine (`v2.0`) checking invalid geometries, duplicates, parcel overlaps, slivers, and small fragments; deterministic road-only seam merging; fingerprint deduplication; full preservation of manual and reviewed flags. |
| **Reference Data Registry** | Bounded-memory, idempotent ingestion of external cadastral/building/road/water datasets with separate evidence dimensions (authority, positional accuracy, freshness, geometry quality, coverage, lineage) and tile-edge clipping heuristics. |
| **Multi-Source Reconciliation** | PostGIS spatial linkage (`ST_Intersects`) between imagery parts and overlapping reference datasets, geometric similarity metrics, split/merge/duplicate/missing detection, explainable evidence breakdown, and auditable human review queues. |
| **GIS Editing Studio** | Glass Cartographic Intelligence dual-theme workspace with synchronized side-by-side (`Split`) and single-canvas (`Full`) MapLibre views, RGB/DSM switching, live PostGIS vector tiles, Terra Draw MultiPolygon editing, undo/redo, feature search, optimistic locking (`409`), and append-only audit history. |
| **India Administrative Explorer** | Hierarchical drill-down (`India → State → District → Tehsil → Village`) backed by indexed registries and PMTiles layers, debounced village search, proximity checks, and live publication status badges. |
| **Versioned PMTiles & Reports** | Advisory-locked immutable snapshots, PII-free `ST_AsMVT` → PMTiles v3 packaging, magic-header/SHA-256 verification, atomic activation, rollback/retry, and downloadable PDF, CSV, and GeoJSON investigation reports. |
| **Enterprise Auth & Multi-Tenancy** | Server-managed `HttpOnly` cookie sessions (PostgreSQL SHA-256 tokens) + HS256 JWT compatibility, CSRF protection, Redis rate limiting, lockout policy, org switching, role-based access control, security audit events, and optional SMTP/OIDC hooks. |

---

## System Architecture

### Service & Data-Flow Topology

```mermaid
flowchart TB
    subgraph Client["Browser Client (Next.js 14 / React 18 / TypeScript)"]
        Nav["Global Glass Nav & Command Palette"]
        Studio["GIS Studio (MapLibre GL + Terra Draw)"]
        Explore["Explore & Reconciliation Views"]
        Nav --> Studio
        Nav --> Explore
    end

    subgraph Backend["FastAPI Backend (Port 8000)"]
        API["REST API (/api/v1/*)"]
        Auth["Auth, CSRF, Rate Limit & Org RBAC"]
        Proxy["Authenticated Tile Proxy (/api/v1/tiles)"]
        Reports["Report Generator (PDF / CSV / GeoJSON)"]
        API --> Auth
        API --> Proxy
        API --> Reports
    end

    subgraph Data["Persistence, Cache & Object Storage"]
        PG[("PostgreSQL 16 + PostGIS 3.4.3\n(Host 5433 -> 5432)")]
        Redis[("Redis 7\nBroker DB 0 / Results DB 1 / PubSub")]
        MinIO[("MinIO S3 Storage\nPorts 9000 / 9001")]
        RawBkt["drone-raw (private)"]
        CogBkt["drone-cog (download)"]
        PubBkt["drone-published (download)"]
        MinIO --- RawBkt
        MinIO --- CogBkt
        MinIO --- PubBkt
    end

    subgraph Workers["Celery Workers"]
        CPU["worker (queue: cpu_geo)\nCOG / Topology QA / Import / Recon / PMTiles"]
        ML["ml-worker (queue: ml_onnx)\nONNX Runtime CPU (FP32 default)"]
    end

    subgraph Tiles["Internal Tile & Raster Servers"]
        TiTiler["TiTiler 0.18.5 (Port 8080)\nCOG Raster Tiles & Band Stats"]
        Martin["Martin v0.15.0 (Port 3001 -> 3000)\nmartin.yaml (SQL MVT Functions Only)"]
    end

    Client -->|"Presigned multipart PUT"| RawBkt
    Client -->|"REST + SSE + Cookies/CSRF"| API
    Studio -->|"COG/DSM & MVT requests"| Proxy
    Explore -->|"HTTP Range 206 (PMTiles v3)"| PubBkt

    Proxy -->|"Authenticated range requests"| TiTiler
    Proxy -->|"Authenticated MVT requests"| Martin

    API -->|"SQLAlchemy / psycopg"| PG
    API -->|"Task dispatch / SSE / Rate limits"| Redis
    API -->|"Presign / head / abort"| MinIO
    Reports -->|"Spatial & audit queries"| PG

    Redis -->|"cpu_geo queue"| CPU
    Redis -->|"ml_onnx queue"| ML
    CPU -->|"Read raw / write COG & PMTiles"| MinIO
    CPU -->|"PostGIS QA, links, snapshots"| PG
    CPU -->|"Progress events"| Redis
    ML -->|"COG reads via /vsis3/"| CogBkt
    ML -->|"Atomic feature swap & run log"| PG
    ML -->|"Tile progress events"| Redis

    TiTiler -->|"S3 range reads"| CogBkt
    Martin -->|"PII-free ST_AsMVT functions"| PG
```

### End-to-End Land Investigation Workflow

```mermaid
flowchart LR
    U["1. Upload GeoTIFF\n(Multipart -> drone-raw)"] --> C["2. Validate & Convert\nVerified COG (drone-cog)"]
    C --> G{"Aligned DSM\npaired?"}
    G -->|"No (missing)"| W["Await DSM Pairing\n(No zero-fill injection)"]
    G -->|"Yes (RGB+DSM)"| AI["3. ONNX Inference\n(512x512, cosine stitch)"]
    AI --> QA["4. PostGIS Topology QA\n(Metric rules v2.0)"]
    QA --> REC["5. Reconciliation\n(Overlap ref sources &\nevidence scoring)"]
    REC --> ST["6. GIS Studio & Review\n(Edit, Undo/Redo, 409 lock,\naudit trail, decisions)"]
    ST --> PUB["7. Publish PMTiles v3\n(Snapshot -> validate ->\nMinIO -> atomic swap)"]
    PUB --> EXP["8. Explore & Export\n(India map + PDF/CSV/GeoJSON)"]
```

### Authentication, RBAC & Tile Proxy Flow

```mermaid
sequenceDiagram
    actor User
    participant UI as Next.js Frontend
    participant API as FastAPI Backend
    participant DB as PostgreSQL
    participant Tile as TiTiler / Martin

    User->>UI: Sign in (email + password)
    UI->>API: POST /api/v1/auth/login
    API->>DB: Verify Argon2/bcrypt hash, lockout & org membership
    API->>DB: Store SHA-256 session token hash
    API-->>UI: Set HttpOnly dac_session + dac_csrf cookies

    User->>UI: Open GIS Studio / Edit polygon
    UI->>API: GET /api/v1/tiles/mvt/{layer}/{z}/{x}/{y}?part_id=...
    API->>API: Validate session cookie & org/part scope
    API->>Tile: Forward internal request
    Tile-->>API: Decompressed MVT / COG bytes
    API-->>UI: Stream tile response

    UI->>API: PATCH /api/v1/features/{id} (expected_version + X-CSRF-Token)
    API->>API: Verify CSRF, role (gis_analyst/pm/admin) & scope
    API->>DB: Lock row FOR UPDATE, validate ST_IsValid, append audit log
    DB-->>API: Updated feature (v+1) or conflict (409)
    API-->>UI: 200 OK or 409 Conflict
```

### Core Domain Entity-Relationship Diagram

```mermaid
erDiagram
    ORGANIZATIONS ||--o{ ORG_MEMBERSHIPS : contains
    USERS ||--o{ ORG_MEMBERSHIPS : holds
    USERS ||--o{ USER_SESSIONS : owns
    USERS ||--o{ SECURITY_AUDIT_EVENTS : triggers

    IMAGERY_ASSETS ||--o{ PROCESSING_JOBS : schedules
    IMAGERY_ASSETS ||--o{ PROCESSING_RUNS : records
    IMAGERY_ASSETS ||--o| IMAGERY_ASSETS : pairs_dsm

    PROCESSING_RUNS ||--o{ CADASTRAL_FEATURES : generates
    CADASTRAL_FEATURES ||--o{ TOPOLOGY_FLAGS : flagged_by
    QA_EXECUTION_RUNS ||--o{ TOPOLOGY_FLAGS : emits
    CADASTRAL_FEATURES ||--o{ PARCEL_AUDIT_LOGS : audited_in

    REFERENCE_SOURCES ||--o{ REFERENCE_IMPORT_RUNS : imports
    REFERENCE_SOURCES ||--o{ REFERENCE_FEATURES : stores
    IMAGERY_ASSETS ||--o{ PART_REFERENCE_LINKS : overlaps

    RECONCILIATION_RUNS ||--o{ RECONCILIATION_RESULTS : produces
    RECONCILIATION_RESULTS ||--o{ RECONCILIATION_REVIEW_LOGS : reviewed_by

    PUBLICATION_VERSIONS ||--o{ PUBLICATION_SNAPSHOT_FEATURES : freezes
```

---

## Application Modules & Routes

The frontend uses Next.js 14 App Router with a unified **Glass Cartographic Intelligence** design system (`Inter` + `JetBrains Mono`, frosted dual-mode **Light** & **Dark** themes, responsive global navbar with workspace switcher, `⌘K` Command Palette, and mobile drawer).

| Route | Module | Purpose |
| --- | --- | --- |
| `/` | **Dashboard & Ingestion** | Operational KPIs, multipart GeoTIFF upload, RGB+DSM pairing, processing job table, search/filter, and live SSE progress. |
| `/studio` | **Studio Launcher** | Project selector and `?feature=<uuid>` deep-link resolver routing directly to the owning job canvas. |
| `/studio/[jobId]` | **GIS Studio** | Synchronized `Split` / `Full` MapLibre workspace with floating `Layers` rail & `Inspector` panel, RGB/DSM switch, live MVT vs PMTiles toggle, **Find feature** search, Terra Draw MultiPolygon editing, undo/redo, QA re-run, conflict reload (`409`), audit history, and PDF/CSV/GeoJSON exports. |
| `/explore` | **India Explorer** | State → District → Tehsil → Village cascade, debounced search, proximity checks, PMTiles vector layers, and live publication badges. |
| `/reconciliation` | **Reconciliation Desk** | Part-aware (`?part_id=`) spatial overlap context, run trigger, discrepancy queue, side-by-side map comparison, 10-dimension evidence view, and auditable review decisions. |
| `/publications` | **Publications** | Immutable PMTiles version history, archive checksums, rollback/retry actions, and investigation report exports. |
| `/references` | **Reference Registry** | Source authority, accuracy, temporal freshness, coverage, and upstream lineage registry for imported reference datasets. |
| `/admin` | **Admin Console** | Organization management, member role assignments, user activation/deactivation, session revocation, and security audit event log. |
| `/settings` | **Account & Security** | Profile management, password rotation, active device sessions (`?tab=sessions`), and personal security events. |
| `/login`, `/register`, `/forgot-password`, `/reset-password`, `/verify-email`, `/unauthorized` | **Authentication Flow** | Full account lifecycle, password recovery, email verification, and access-denied screens. |

---

## Repository Structure

```text
drone-a-charya/
├── .env.example                                   # Backend & infrastructure env template
├── .gitignore                                     # Build, cache, secret, raster & weight ignores
├── docker-compose.yml                             # Full local infrastructure & worker stack
├── martin.yaml                                    # Martin config (SQL MVT functions only; blocks raw tables)
├── README.md                                      # Project documentation
│
├── models/                                        # Local ONNX model weights (git-ignored)
│   ├── alphacadastral_fp32.onnx                   # Default CPU model (SHA-256 pinned in compose)
│   └── alphacadastral_fp16.onnx                   # Unusable on current ORT CPU runtime (see Known Limitations)
│
├── backend/
│   ├── alembic.ini                                # Alembic configuration
│   ├── Dockerfile.worker                          # Shared Python 3.11 + GDAL worker image
│   ├── MIGRATIONS.md                              # Database migration & rollback notes
│   ├── pytest.ini                                 # Pytest configuration
│   ├── requirements.txt                           # Pinned Python dependencies
│   ├── scripts/
│   │   └── bootstrap_admin.py                     # CLI helper to seed initial admin user & org
│   ├── sql/                                       # Fresh Docker PostGIS initialization scripts
│   │   ├── init.sql                               # imagery_assets, processing_jobs
│   │   ├── 02_cadastral.sql                       # cadastral_features + initial MVT function
│   │   └── 03_topology_and_audit.sql              # topology_flags, parcel_audit_logs + MVT function
│   ├── alembic/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/                              # 12 additive revisions (0001 -> 0012)
│   ├── app/
│   │   ├── main.py                                # FastAPI app factory, CORS, /health, /ready
│   │   ├── api/v1/
│   │   │   ├── router.py                          # Aggregates all 11 v1 endpoint routers
│   │   │   └── endpoints/
│   │   │       ├── admin.py                       # Org, membership, user & security-event admin API
│   │   │       ├── auth.py                        # Cookie session, CSRF, register/reset/sessions API
│   │   │       ├── explore.py                     # India admin hierarchy & PMTiles discovery API
│   │   │       ├── features.py                    # CRUD, search, context, QA trigger, audit API
│   │   │       ├── jobs.py                        # Job listing, detail & Redis SSE stream API
│   │   │       ├── publications.py                # Public & privileged PMTiles publication API
│   │   │       ├── reconciliation.py              # Overlap context, runs, results & review API
│   │   │       ├── references.py                  # Reference source registry & import API
│   │   │       ├── reports.py                     # Part-level PDF / CSV / GeoJSON export API
│   │   │       ├── tiles.py                       # Authenticated TiTiler COG & Martin MVT proxy
│   │   │       └── uploads.py                     # Multipart upload, DSM pairing & AI trigger API
│   │   ├── core/                                  # config, exceptions, logging, rate_limit, security
│   │   ├── db/                                    # SQLAlchemy base & session management
│   │   ├── models/                                # auth, cadastral_feature, imagery_asset, processing_job, reconciliation, reference_data
│   │   ├── schemas/                               # Pydantic request/response contracts
│   │   ├── services/                              # storage, upload, raster, auth, email, oidc, mvt_decoder, pmtiles, publication, reference, reconciliation (+metrics/evidence), report
│   │   └── workers/
│   │       ├── celery_app.py                      # Queues (cpu_geo, ml_onnx) & routing
│   │       ├── ml/                                # model_loader, inference_utils, evaluation
│   │       └── tasks/                             # cog, ai_inference, topology, reference_import, reconciliation, publication
│   └── tests/                                     # 16 pytest modules covering DB, ML, QA, GIS, security & exports
│
├── frontend/
│   ├── .env.local.example                         # Frontend public env template
│   ├── next.config.mjs                            # Next.js configuration
│   ├── package.json                               # Dependencies & npm scripts
│   ├── tsconfig.json                              # Strict TypeScript config
│   ├── vitest.config.ts                           # Unit test config
│   ├── public/                                    # Static brand/preview assets
│   └── src/
│       ├── app/                                   # App Router pages, layout, globals.css, error/loading boundaries
│       ├── components/                            # PortalNav, CommandPalette, ThemeToggle, AuthGuard, AuthProvider, AuthShell, Icons, Can, MapErrorBoundary, shared ui
│       ├── features/
│       │   ├── explore/                           # IndiaExploreMap, exploreApi
│       │   ├── map/                               # useJobProgress (SSE), featureApi, publicationApi
│       │   ├── reconciliation/                    # ReconciliationStudio, MapView, EvidencePanel, API
│       │   ├── references/                        # referenceApi
│       │   ├── reports/                           # reportUrls + tests
│       │   ├── studio/                            # SplitStudioCanvas, StatusBar, useUndoRedo, geometryUtils, API, types
│       │   └── upload/                            # GeoTiffUploader, useMultipartUpload, uploadApi
│       ├── lib/                                   # apiClient, authApi, errorMapper, queryClient/Keys, format, basemaps, mapConfig, pmtilesProtocol, symbology, tileAuth, permissions, safeRedirect
│       ├── providers/                             # QueryProvider, ThemeProvider
│       └── types/                                 # Shared GeoJSON & domain TypeScript interfaces
│
├── data/                                          # Local reference PMTiles, GeoJSONs, hierarchy JSONs (large/external ignored)
├── ground_truth/                                  # Reference evaluation vector files
├── reports/data_audit/                            # Dataset inventory, quality & coverage matrices
├── docs/                                          # Detailed end-to-end & QA verification reports
└── test-results/                                  # Organized backend, frontend, security & E2E verification artifacts
```

---

## Core Subsystems

### 1. Raster Ingestion & Cloud-Optimized GeoTIFF Processing
- **Modules:** `uploads.py`, `upload_service.py`, `raster_service.py`, `storage_service.py`, `cog_task.py`
- Presigned S3/MinIO multipart upload lifecycle (5 MiB min part size, 16 MiB default, 10 GiB max) with idempotent completion, abort/cleanup, checksum verification, and broker-failure recovery (`/jobs/{job_id}/retry-enqueue`).
- Validates TIFF structure, CRS, bounds, pixel dimensions (`MAX_RASTER_DIMENSION`), GSD, band count, and nodata; generates and verifies GDAL COGs with internal tiling and overviews.
- **Strict DSM gate:** RGB-only orthomosaics ingest cleanly with `dsm_status="missing"` and **never** silently inject zero-filled DSM bands. Four-channel inference stays blocked until a CRS- and alignment-verified DSM is paired via `POST /api/v1/uploads/pair-dsm`.

### 2. Windowed ONNX Inference
- **Modules:** `model_loader.py`, `inference_utils.py`, `evaluation.py`, `ai_inference_task.py`
- Runs pure **ONNX Runtime** (no PyTorch dependency) against input `(N, 4, 512, 512)` `float32`, emitting `parcel_logits`, `bldg_logits`, `edge_logits`, `road_logits`, `landuse_logits`, and `tangent`.
- Streams COGs directly from MinIO via `/vsis3/` (`AWSSession`), tiles at `512 × 512` with `384 px` stride and raised-cosine probability blending, enforces memory cap (`AI_MAX_STITCH_PIXELS`), logs run provenance & checkpoints in `processing_runs`, and performs an atomic swap that preserves human-verified (`MAP_2_GT`) features.
- Default CPU model `alphacadastral_fp32.onnx` is pinned via `ONNX_EXPECTED_SHA256` in `docker-compose.yml`.

### 3. PostGIS Topology Quality Assurance
- **Modules:** `topology_task.py` (`rules_version="v2.0"`)
- Executes metric spatial checks for `INVALID_GEOMETRY`, `DUPLICATE_GEOM`, parcel overlaps, `SMALL_FRAGMENT`, and `SLIVER` candidates (`PARCEL`/`BUILDING` `< 50 m²`).
- Allows valid real-world relationships (buildings inside parcels, roads crossing parcels, adjacent parcels sharing boundaries via `ST_Touches`).
- Deterministic seam merging applies only to compatible `ROAD` geometries, preserving survivor UUIDs.
- Deduplicates machine flags via `flag_fingerprint` and preserves `MANUAL`, reviewed, and resolved flags; logs every run in `qa_execution_runs`.

### 4. Reference Data Registry & Multi-Source Reconciliation
- **Modules:** `references.py`, `reference_service.py`, `reference_import_task.py`, `reconciliation.py`, `reconciliation_service.py`, `reconciliation_metrics.py`, `reconciliation_evidence.py`, `reconciliation_task.py`
- Bounded-memory, idempotent ingestion of external cadastral, building, road, and water sources (with property depth/size limits and `possible_tile_clipping` heuristic flags).
- Keeps **authority, positional accuracy, temporal freshness, geometry quality, coverage, and upstream lineage** as separate evidence dimensions rather than collapsing them into an opaque score.
- Links imagery parts to overlapping reference datasets using PostGIS `ST_Intersects` (`part_reference_links`), explicitly excluding non-overlapping datasets.
- Produces explainable comparison metrics (IoU, Dice, centroid shift, splits/merges/duplicates/missing candidates) and supports auditable human review queues (`reconciliation_review_logs`) with reviewer identity attribution.

### 5. WebGIS Editing Studio
- **Modules:** `features.py`, `tiles.py`, `SplitStudioCanvas.tsx`, `StatusBar.tsx`, `useUndoRedo.ts`, `geometryUtils.ts`
- Framed dual-pane **Split** / **Full** MapLibre layout with unobstructed rounded glass map panes, synchronized camera pan/zoom, matching subtle OSM underlay beneath the orthomosaic on both panes, and floating `Layers` and `Inspector` rails.
- Supports RGB vs. live TiTiler DSM surface visualization (with live band statistics), layer visibility toggles, metadata feature search, `?feature=<uuid>` deep-linking, Terra Draw MultiPolygon editing (preserving all secondary components/rings), undo/redo, live topology re-validation, optimistic concurrency (`FOR UPDATE` + HTTP `409`), and append-only audit logs.

### 6. Versioned PMTiles Publication & Investigation Reports
- **Modules:** `publications.py`, `publication_service.py`, `pmtiles_service.py`, `publication_task.py`, `reports.py`, `report_service.py`
- Acquires a per-part transactional advisory lock (`pg_advisory_xact_lock`), validates eligible non-PII features, freezes them into `publication_snapshot_features` with a deterministic SHA-256 hash, builds **PMTiles v3** archives via PostGIS `ST_AsMVT` + `pmtiles==3.8.2`, validates header/bounds/checksum, uploads to immutable keys (`published/{part_id}/v{version}/{publication_id}.pmtiles`), and atomically swaps the active pointer.
- Failure paths clean up unactivated artifacts while leaving the prior published version live; supports one-click **rollback** and **retry**.
- Zero-dependency pure-Python exporter generates downloadable **PDF 1.4**, **CSV**, and full-part **GeoJSON** investigation reports.

---

## Database Schema & Migrations

Docker init scripts under `backend/sql/` initialize fresh PostGIS containers. All subsequent schema changes are tracked non-destructively with **Alembic** (current head: **`20261230_0012`**):

| Revision | Summary |
| --- | --- |
| `20261221_0001` | Idempotent baseline matching core SQL schema (refuses destructive auto-downgrade) |
| `20261221_0002` | Ingestion hardening columns, FKs, constraints, and indexes on `imagery_assets` & `processing_jobs` |
| `20261221_0003` | `processing_runs` provenance table & `cadastral_features.processing_run_id` FK |
| `20261221_0004` | `qa_execution_runs`, extended `topology_flags` review state & partial unique fingerprint index |
| `20261221_0005` | Feature `version`, append-only `parcel_audit_logs` trigger & non-CASCADE FK, PII-free MVT functions |
| `20261221_0006` | `publication_versions` (single-current partial unique index) & `publication_snapshot_features` |
| `20261223_0007` | `reference_sources`, `reference_import_runs`, and `reference_features` registry |
| `20261223_0008` | `reconciliation_runs` and `reconciliation_results` tables |
| `20261223_0009` | `reconciliation_review_logs` & human-review audit extensions |
| `20261223_0010` | Cadastral feature lifecycle & metadata extensions |
| `20261223_0011` | `organizations`, `users`, `org_memberships`, `user_sessions`, `security_audit_events` & multi-tenancy |
| `20261230_0012` | `part_reference_links` persistent spatial mapping between imagery parts & reference AOIs |

```powershell
# Always back up PostgreSQL (pg_dump) before migrating production data
cd backend
.\venv\Scripts\python.exe -m alembic current
.\venv\Scripts\python.exe -m alembic upgrade head
```

---

## API Reference

All routes below are prefixed with `/api/v1` except `/health` and `/ready`.

| Group | Prefix | Key Endpoints |
| --- | --- | --- |
| **Health** | `/` | `GET /health`, `GET /ready` |
| **Auth** | `/api/v1/auth` | `GET /providers`, `POST /register`, `POST /login`, `POST /logout`, `GET / PATCH /me`, `POST /switch-organization`, `POST /verify-email`, `POST /resend-verification`, `POST /forgot-password`, `POST /reset-password`, `POST /change-password`, `GET /sessions`, `DELETE /sessions/{session_id}`, `GET /security-events` |
| **Admin** | `/api/v1/admin` | `GET / POST /organizations`, `GET /users`, `POST /organizations/{org_id}/members`, `PATCH /organizations/{org_id}/members/{target_user_id}/role`, `PATCH /users/{target_user_id}/status`, `POST /users/{target_user_id}/revoke-sessions`, `GET /security-events` |
| **Uploads** | `/api/v1/uploads` | `POST /init`, `POST /sign-parts`, `POST /complete`, `POST /abort`, `POST /jobs/{job_id}/retry-enqueue`, `POST /pair-dsm`, `POST /jobs/{job_id}/run-ai` |
| **Jobs** | `/api/v1/jobs` | `GET /`, `GET /{job_id}`, `GET /{job_id}/stream` (Redis SSE) |
| **Features** | `/api/v1/features` | `POST /`, `POST /parts/{part_id}/validate-topology`, `GET /search`, `GET /{feature_id}/context`, `GET / PATCH / DELETE /{feature_id}` |
| **Publications** | `/api/v1/publications` | `GET /public/{part_id}`, `GET /public/{part_id}/versions`, `POST / GET /{part_id}`, `POST /{part_id}/rollback`, `POST /jobs/{publication_id}/retry` |
| **References** | `/api/v1/references` | `POST / GET /sources`, `GET /sources/{source_id}`, `POST /sources/{source_id}/import`, `GET /imports/{run_id}`, `GET /features`, `GET /lineage-summary` |
| **Reconciliation** | `/api/v1/reconciliation` | `GET /parts/{part_id}/context`, `POST / GET /runs`, `GET /runs/{run_id}`, `POST /runs/{run_id}/retry`, `GET /runs/{run_id}/results`, `GET /runs/{run_id}/summary`, `GET /results/{result_id}`, `GET /results/{result_id}/lineage`, `GET /results/{result_id}/map-comparison`, `POST /results/{result_id}/review`, `GET /results/{result_id}/review-history`, `GET /review/summary`, `GET /review/queue` |
| **Reports** | `/api/v1/reports` | `GET /parts/{part_id}/pdf`, `GET /parts/{part_id}/csv`, `GET /parts/{part_id}/geojson` |
| **Explore** | `/api/v1/explore` | `GET /pmtiles`, `GET /pmtiles/{archive_key}`, `GET /admin/states`, `GET /admin/districts`, `GET /admin/subdistricts`, `GET /admin/villages`, `GET /published-parts` |
| **Tiles Proxy** | `/api/v1/tiles` | `GET /cog/{asset_id}/{z}/{x}/{y}`, `GET /cog/{asset_id}/statistics`, `GET /mvt/{layer}/{z}/{x}/{y}` |

---

## Docker Services & Ports

Defined in [docker-compose.yml](docker-compose.yml):

| Service | Container | Image / Build | Host Port | Purpose |
| --- | --- | --- | --- | --- |
| `postgres` | `drone-acharya-postgres` | `postgis/postgis:16-3.4` | `5433` → `5432` | PostGIS `3.4.3`, healthchecked, volume `postgres_data` |
| `redis` | `drone-acharya-redis` | `redis:7-alpine` | `6379` → `6379` | Celery broker (DB `0`), results (DB `1`), SSE & rate limits |
| `minio` | `drone-acharya-minio` | `pgsty/minio:latest` | `9000` / `9001` | S3 API & console, volume `minio_data` |
| `minio-init` | `drone-acharya-minio-init` | `pgsty/mc:latest` | — | Creates `drone-raw`, `drone-cog` (`download`), `drone-published` (`download`) |
| `titiler` | `drone-acharya-titiler` | `ghcr.io/developmentseed/titiler:0.18.5` | `8080` → `8000` | Dynamic COG raster tile & statistics server |
| `martin` | `drone-acharya-martin` | `ghcr.io/maplibre/martin:v0.15.0` | `3001` → `3000` | Pinned for PostGIS `3.4.3`; mounts [martin.yaml](martin.yaml) (SQL MVT functions only) |
| `worker` | `drone-acharya-worker` | `backend/Dockerfile.worker` | — | Celery `cpu_geo` queue (`--concurrency=1`) |
| `ml-worker` | `drone-acharya-ml-worker` | `backend/Dockerfile.worker` | — | Celery `ml_onnx` queue (`-P solo --concurrency=1`, `./models` mounted `:ro`) |

> **Why Martin is pinned to `v0.15.0`:** Martin 2.x requires PostGIS `3.5.0+` and crash-loops against `postgis/postgis:16-3.4`. `v0.15.0` supports PostGIS `3.4.3` natively and mounts [martin.yaml](martin.yaml) with `auto_publish.tables: false` so raw database tables (and PII columns) are never exposed as vector tiles.

---

## Environment Configuration

Copy [.env.example](.env.example) → `.env` and [frontend/.env.local.example](frontend/.env.local.example) → `frontend/.env.local`. Never commit populated secret files.

### Backend Key Variables (from `backend/app/core/config.py`)

| Group | Variables | Notes |
| --- | --- | --- |
| **App & CORS** | `APP_ENV`, `API_V1_PREFIX`, `LOG_LEVEL`, `CORS_ORIGINS`, `PUBLIC_APP_URL` | Defaults to `http://localhost:3000` |
| **Auth & Cookies** | `AUTH_SECRET_KEY`, `SESSION_COOKIE_NAME`, `CSRF_COOKIE_NAME`, `SESSION_TTL_SECONDS`, `SESSION_REMEMBER_TTL_SECONDS`, `SESSION_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`, `AUTH_MAX_FAILED_LOGINS`, `AUTH_LOCKOUT_SECONDS`, `AUTH_ALLOW_SELF_REGISTRATION`, `AUTH_REQUIRE_EMAIL_VERIFICATION_FOR_LOGIN` | Set a strong `AUTH_SECRET_KEY` (32+ random bytes); access frontend and backend on matching host (`localhost`) for cookies |
| **Rate Limit & Mail** | `RATE_LIMIT_ENABLED`, `RATE_LIMIT_LOGIN_PER_MINUTE`, `RATE_LIMIT_REGISTER_PER_MINUTE`, `RATE_LIMIT_RESET_PER_MINUTE`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, `DEV_EXPOSE_ACTION_TOKENS` | Redis-backed limits with local fallback; keep `DEV_EXPOSE_ACTION_TOKENS=false` outside local dev |
| **OIDC / SSO** | `OIDC_ENABLED`, `OIDC_PROVIDER_NAME`, `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_REDIRECT_URI` | Optional SSO hook (disabled until configured) |
| **Database & Queue** | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT`, `DATABASE_URL`, `REDIS_URL`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | Host port `5433` avoids conflict with local Postgres on `5432` |
| **Storage & Tiles** | `S3_ENDPOINT_URL`, `S3_PUBLIC_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, `S3_BUCKET_RAW`, `S3_BUCKET_COG`, `S3_BUCKET_PUBLISHED`, `TITILER_PUBLIC_URL`, `TITILER_INTERNAL_URL`, `MARTIN_PUBLIC_URL`, `MARTIN_INTERNAL_URL` | Internal URLs power the authenticated `/api/v1/tiles` proxy |
| **ML & Processing** | `ONNX_MODEL_PATH`, `ONNX_MODEL_FALLBACK_PATH`, `ONNX_EXPECTED_SHA256`, `AI_TILE_SIZE`, `AI_TILE_STRIDE`, `AI_MAX_STITCH_PIXELS`, `AI_RGB_NORMALIZATION`, `AI_DSM_NORMALIZATION`, `AI_MAX_TILE_RETRIES`, `MAX_DSM_RESOLUTION_RATIO`, `MAX_RASTER_DIMENSION`, `WORKER_TMP_DIR` | Optional `AI_MIN_{PARCEL,BUILDING,ROAD}_AREA_SQM` overrides |
| **Reference & Recon** | `REFERENCE_DATA_DIR`, `REFERENCE_MAX_GEOJSON_BYTES`, `REFERENCE_MAX_FEATURES_PER_RUN`, `REFERENCE_MAX_TILES_PER_RUN`, `REFERENCE_TILE_CLIP_TOLERANCE`, `RECONCILE_ALGORITHM_VERSION`, `RECONCILE_MAX_PAIRS_PER_CATEGORY` | Bounded-memory safety limits |
| **PMTiles** | `PMTILES_MIN_ZOOM`, `PMTILES_MAX_ZOOM`, `PMTILES_MAX_TILES` | Default zooms `12`–`20`, cap `5000` tiles |

### Frontend (`frontend/.env.local`)

```env
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1
NEXT_PUBLIC_TITILER_URL=http://localhost:8080
NEXT_PUBLIC_MARTIN_URL=http://localhost:3001
```

---

## Local Development Setup

### Prerequisites
- Docker Desktop
- Python `3.11+`
- Node.js `18+` / `20+` & npm
- Optional ONNX model weights placed in `models/alphacadastral_fp32.onnx`

### 1. Configure & Start Infrastructure

```powershell
Copy-Item .env.example .env
Copy-Item frontend\.env.local.example frontend\.env.local
# Edit .env to set AUTH_SECRET_KEY and credentials

docker compose up -d postgres redis minio minio-init titiler martin worker ml-worker
docker compose ps
```

### 2. Migrate Database & Bootstrap Admin User

```powershell
cd backend
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m alembic upgrade head
.\venv\Scripts\python.exe scripts\bootstrap_admin.py
```

### 3. Run FastAPI Backend

```powershell
cd backend
.\venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Health checks: `http://localhost:8000/health` and `http://localhost:8000/ready`.

### 4. Run Next.js Frontend

```powershell
cd frontend
npm install
npm run dev
```

Open **`http://localhost:3000`** *(use `localhost`, not `127.0.0.1`, to stay same-site with `http://localhost:8000` cookies).*  
*(If PowerShell execution policy blocks `npm.ps1` / `npx.ps1`, wrap commands with `cmd /c "..."`.)*

---

## Security, Privacy & RBAC

- **Sessions & CSRF:** Server-managed `HttpOnly` cookie sessions stored in PostgreSQL as SHA-256 token hashes (`dac_session`) paired with CSRF validation (`dac_csrf` / `X-CSRF-Token`), Redis rate limiting, and failed-login lockout. HS256 Bearer JWT remains supported for API automation.
- **Role-Based Access Control (4 Roles + Org Isolation):**

| Role | Scope & Permissions |
| --- | --- |
| `viewer` | Read-only access to workspace features, publications, references, and reconciliation views. |
| `gis_analyst` | `viewer` + create/edit/delete features and draft geometries inside assigned organizations/parts. |
| `project_manager` | `gis_analyst` + upload imagery, trigger processing/reconciliation, record final review decisions, and publish/rollback PMTiles. |
| `admin` | Full access including organization management, member roles, user lifecycle, session revocation, and security audit logs. |

- **PII & Tile Hygiene:** Martin (`auto_publish.tables: false`), `mvt_cadastral_features`, PMTiles snapshots, and public publication endpoints strictly exclude `owner_name`, `survey_no`, `ulpin`, `review_note`, `reviewed_by`, and editor identifiers.
- **Immutable Audit Trail:** `parcel_audit_logs` is protected by PostgreSQL trigger `trg_parcel_audit_logs_append_only` (`BEFORE UPDATE OR DELETE`) and survives feature deletion.
- **Proxy Decompression Safety:** `/api/v1/tiles/mvt/{layer}/{z}/{x}/{y}` strips upstream `Content-Encoding` headers after `httpx` decompression to prevent browser decoding failures.

---

## Testing & Verification

### Backend

```powershell
cd backend
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\python.exe -m compileall app tests
```

### Frontend

```powershell
cd frontend
cmd /c "npx tsc --noEmit && npm run lint && npm run test && npm run build"
```

### Tile Server Checks

```powershell
curl.exe http://localhost:3001/health
curl.exe http://localhost:3001/catalog
# Must return 404 (raw tables blocked by martin.yaml):
curl.exe -s -o NUL -w "%{http_code}\n" http://localhost:3001/cadastral_features/0/0/0
```

### Latest Verified Results

| Suite | Result |
| --- | --- |
| **Backend (`pytest`)** | `92 / 92 passed` |
| **RBAC Access Matrix (Live API)** | `65 / 65` cells verified (`viewer`, `gis_analyst`, `project_manager`, `admin`, unauthenticated) |
| **Frontend TypeScript (`tsc --noEmit`)** | `0` errors |
| **Frontend Lint (`next lint`)** | `0` warnings / `0` errors |
| **Frontend Unit Tests (`vitest`)** | `8 / 8` files, `21 / 21` tests passed |
| **Production Build (`next build`)** | `17 / 17` routes compiled cleanly |
| **Live Chrome Studio & Responsive Audit** | `0` console errors, `0` page errors, `0` failed HTTP responses, `0` horizontal overflow across `1920×1080`, `1440×900` (Light/Dark, Full, collapsed Layers), `1366×768`, and `390×844` |

---

## Operational Notes & Known Limitations

- **ONNX FP16 vs. FP32:** `alphacadastral_fp16.onnx` fails on CPU `onnxruntime` due to a `Cast_2 float16/float` type mismatch; `alphacadastral_fp32.onnx` is pinned as the default CPU model. Training-time RGB/DSM normalization constants are not embedded in ONNX metadata and remain unverified baseline settings until model retraining/calibration is completed.
- **Reconciliation Road Matching:** Reference-to-reference and polygon-to-polygon matching are supported; AI road polygon-to-centreline matching is not yet implemented.
- **Pilot Cadastral Coverage Gap:** Included `MPBhulekh_MP_Plot_Cadastrals.pmtiles` sample polygons lie ~`7.9 km` east of the pilot Huzur UAV orthophoto and are correctly excluded from spatial overlap runs.
- **PMTiles Scale Cap:** In-process `ST_AsMVT` + `pmtiles==3.8.2` defaults to a `5,000`-tile cap suited for village-part archives; district/state-scale generation should use `tippecanoe` or partitioned jobs.
- **Production Hardening Reminders:** Run Celery workers as a non-root UID, configure SMTP + `AUTH_REQUIRE_EMAIL_VERIFICATION_FOR_LOGIN=true`, rotate default MinIO/Postgres credentials, terminate TLS behind a reverse proxy, restrict DB and `drone-raw` access to private networks, and schedule automated `pg_dump` + object-storage backups.
- **Upstream Martin Warnings:** Startup warnings about unindexed geometry columns on `parcel_audit_logs` / `tiger.*` are benign because `auto_publish.tables: false` blocks serving raw tables.

---

## Data Attribution & Documentation

- **UAVPal Sample Subset:** Subject to the **CC-BY-NC-SA-4.0** license (non-commercial, attribution, share-alike). Keep original downloaded files and hashes isolated from production uploads.
- **Basemaps:** Street basemap overlays use OpenStreetMap tiles (`© OpenStreetMap contributors`).
- **Additional Repository Reports:** See [`docs/`](docs/), [`reports/data_audit/`](reports/data_audit/), [`backend/MIGRATIONS.md`](backend/MIGRATIONS.md), and [`test-results/`](test-results/) for detailed audit notes, migration guides, and verification logs.
