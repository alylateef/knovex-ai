# Knovex AI — Multi-Tenant RAG Document Q&A Platform

> Production-oriented multi-tenant RAG application built with **FastAPI**, **LangGraph**, **Qdrant Hybrid Search (Dense + BM25)**, **Groq (`openai/gpt-oss-120b`)**, **PostgreSQL**, **Redis**, and **React + TypeScript**.

---

## System Architecture

```mermaid
flowchart TB
    subgraph Client["Client & Edge"]
        UI["React + TypeScript SPA (Vite + Zustand)"]
        NGX["Nginx Reverse Proxy (TLS 1.3, HTTP/2, Unbuffered SSE)"]
    end

    subgraph Backend["FastAPI Application Server (Uvicorn)"]
        API["REST & SSE API (/api/v1)"]
        AUTH["JWT Auth & Tenant RBAC"]
        ING["Background Ingestion (FastAPI BackgroundTasks)"]
        RAG["RAG Pipeline (LangGraph + Streaming)"]
    end

    subgraph Data["Data & Vector Storage"]
        PG[("PostgreSQL 16 (Users, Tenants, Docs, Chats)")]
        RD[("Redis 7 (Rate Limiter & Token Revocation)")]
        QD[("Qdrant (Shared Collection + tenant_id Index)")]
        FS["Local Volume (./data/uploads)"]
    end

    subgraph AI["Models & Observability"]
        EMB["Local CPU Models (all-MiniLM-L6-v2 + BM25 + CrossEncoder)"]
        LLM["Groq Primary (gpt-oss-120b) + 429 Fallback (gpt-oss-20b)"]
        LS["LangSmith Tracing (Per-Tenant Context)"]
    end

    UI --> NGX --> API
    API --> AUTH
    AUTH --> PG
    AUTH --> RD
    API --> ING
    API --> RAG
    ING --> FS
    ING --> EMB
    ING --> QD
    ING --> PG
    RAG --> EMB
    RAG --> QD
    RAG --> LLM
    RAG --> LS
    RAG --> PG
```

---

## RAG Query Pipeline

```mermaid
flowchart LR
    Q["User Query + History"] --> NORM["Query Normalization (Short Follow-ups <= 8 Words)"]
    NORM --> COMP{"Complex / Multi-Part?"}
    COMP -->|"Yes"| DEC["Lookup Sub-Query Decomposition"]
    COMP -->|"No"| RET["Qdrant Hybrid Search (Dense + BM25 + RRF)"]
    DEC --> RET
    RET -->|"Strict tenant_id Filter"| COV["Round-Robin Interleave & Coverage"]
    COV --> RER{"Rerank Opt-In?"}
    RER -->|"Default: Hybrid Only"| GATE["Evidence & Summary Gate"]
    RER -->|"Hybrid + Rerank"| CE["CrossEncoder (ms-marco-MiniLM-L-6-v2)"] --> GATE
    GATE -->|"Insufficient"| DECLINE["Grounded Decline"]
    GATE -->|"Sufficient"| GEN["Groq gpt-oss-120b (Stream SSE)"]
    GEN -->|"429 Rate Limit"| FB["Instant Fallback: gpt-oss-20b"]
    GEN --> CIT["Normalized Citations [1], [2] + DB Save"]
    FB --> CIT
```

---

## Document Ingestion Pipeline

```mermaid
flowchart LR
    UP["File Upload (.pdf, .docx, .csv, .txt, .md)"] --> VAL["MIME + Extension + 15MB + SHA-256 Dedup"]
    VAL --> SAVE["Save to Tenant Upload Dir & Create DB Job"]
    SAVE --> BG["Async BackgroundTask (asyncio.to_thread)"]
    BG --> PARSE["Format-Aware Parser (Table Markdown & CSV Headers)"]
    PARSE --> CHUNK["Recursive Chunking (800 chars / 200 overlap)"]
    CHUNK --> VEC["Dense (all-MiniLM-L6-v2) + Sparse (Qdrant/bm25)"]
    VEC --> UPS["Qdrant Upsert (UUID5 + tenant_id) & PG Status READY"]
```

---

## Key Features & Engineering Decisions

- **Strict Multi-Tenant Isolation:**
  - Every Qdrant search uses a mandatory `KEYWORD`-indexed `metadata.tenant_id` payload filter with a fail-loud guard if `tenant_id` is empty.
  - All conversation and document endpoints enforce server-side `tenant_id` and `user_id` ownership (`_get_owned_conversation`), preventing cross-tenant and intra-tenant IDOR.
- **Format-Aware Document Parsing (`knovex/document_loader.py`):**
  - **PDF:** PyMuPDF table detection converts tables into Markdown with bounding-box deduplication so tabular rows are not duplicated as plain text.
  - **DOCX:** Preserves headings and surrounding paragraph context alongside Markdown-formatted tables.
  - **CSV:** Repeats column headers (`| col1 | col2 |`) on every chunk (`is_table=True`) so rows retain column meaning during retrieval.
- **Hybrid Retrieval + Opt-In Reranking (`knovex/rag.py`):**
  - Combines 384-dim dense embeddings (`sentence-transformers/all-MiniLM-L6-v2`) with sparse `Qdrant/bm25` via Qdrant native RRF.
  - CrossEncoder reranking (`cross-encoder/ms-marco-MiniLM-L-6-v2`) is preloaded at startup and **opt-in per query** (`Hybrid` default for low latency, `Hybrid + Rerank` when precision boost is needed).
  - Multi-part queries use heuristic-gated decomposition with 2-pass round-robin selection so secondary sub-topics are not starved.
- **LLM Resilience & Grounding:**
  - Uses Groq `openai/gpt-oss-120b` (`reasoning_effort="medium"`, `2048` max tokens) with instant fallback to `openai/gpt-oss-20b` on `429` rate limits, plus optional `XAI_API_KEY` (`grok-2-latest`) support.
  - Normalizes citation markers (`[1]`, `[2]`) and declines gracefully when retrieved evidence is insufficient.
- **Security & Observability:**
  - `bcrypt` password hashing, `HS256` JWTs with Redis token revocation, Redis sliding-window rate limiting (`60 req/min`), and per-tenant LangSmith tracing (`knovex/observability.py`).

---

## Engineering Trade-offs & Scaling Path

- **Shared Qdrant Collection vs. Per-Tenant Index:** Uses a single `knovex_documents` collection with a `KEYWORD`-indexed `metadata.tenant_id` filter instead of per-tenant Qdrant collections, avoiding per-tenant HNSW memory overhead on self-hosted Qdrant while keeping query isolation strict server-side.
- **Current Scale Profile:** Designed cleanly for single-node Docker Compose deployment (tens of concurrent users / hundreds of workspaces).
- **Scaling to 1k–10k+ Users:**
  1. Move `./data/uploads` to **S3 / R2** with presigned upload URLs to make backend containers stateless.
  2. Offload `BackgroundTasks` ingestion to a dedicated **ARQ / Celery** worker pool backed by Redis/SQS.
  3. Extract CPU embedding/reranking into a dedicated inference service (e.g., HuggingFace TEI) and scale stateless FastAPI workers behind the load balancer.
  4. Serve `frontend/dist` directly from Nginx/CDN instead of proxying static assets through FastAPI.

---

## Project Structure

```text
knovex-ai/
├── knovex/
│   ├── api.py              # FastAPI endpoints (auth, documents, streaming chat, health)
│   ├── config.py           # Pydantic Settings v2 configuration & production guards
│   ├── database.py         # SQLAlchemy 2 async (asyncpg) + sync (psycopg) engines
│   ├── document_loader.py  # Table-aware PDF, DOCX, CSV, TXT, MD parsing & chunking
│   ├── main.py             # FastAPI app entry point, lifespan model preload & SPA serving
│   ├── models.py           # ORM models (Tenant, User, Document, DocumentChunk, Conversation, Message)
│   ├── observability.py    # LangSmith per-tenant tracing context
│   ├── rag.py              # Qdrant hybrid search, query routing, LangGraph & SSE streaming
│   ├── schemas.py          # Pydantic v2 request/response schemas
│   ├── security.py         # JWT auth, bcrypt hashing, Redis revocation & rate limiting
│   ├── storage.py          # Sanitized tenant-scoped file storage & SHA-256 deduplication
│   └── tasks.py            # Async background document ingestion pipeline
├── frontend/               # React + TypeScript + Vite + Tailwind + Zustand UI
├── nginx/                  # Production Nginx reverse proxy config (TLS, gzip, SSE)
├── alembic/                # PostgreSQL schema migrations
├── evaluation/             # Retrieval & RAGAS evaluation scripts and datasets
├── tests/                  # Pytest unit & integration tests
├── Dockerfile              # Multi-stage build (Node 20 frontend -> Python 3.12 CPU backend)
├── docker-compose.yml      # Full 5-service stack (postgres, redis, qdrant, backend, nginx)
├── .env.example            # Environment variable template
└── requirements.txt        # Python dependencies
```

---

## Quick Start (Local Development — Windows PowerShell)

### Prerequisites
- Python 3.11+
- Node.js 20+ (for building/running the React frontend)
- Docker Desktop (for PostgreSQL, Redis, and Qdrant)

### 1. Environment Setup

```powershell
cd D:\knovex-ai
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and set your keys (`GROQ_API_KEY`, `SECRET_KEY`, database URLs):

```powershell
Copy-Item .env.example .env
```

### 2. Start Infrastructure (PostgreSQL, Redis, Qdrant)

```powershell
docker-compose up postgres redis qdrant -d
```

> Note: `docker-compose.yml` maps PostgreSQL on host port `5433` (`5433:5432`), Redis on `6379`, and Qdrant on `6333`/`6334`. Match `DATABASE_URL` / `DATABASE_SYNC_URL` in `.env` accordingly when running the backend on the host.

### 3. Run Migrations & Build Frontend

```powershell
.\.venv\Scripts\alembic.exe upgrade head

cd frontend
npm install
npm run build
cd ..
```

### 4. Start the Backend Server

```powershell
.\.venv\Scripts\python.exe -m uvicorn knovex.main:app --host 127.0.0.1 --port 8000
# App & Frontend: http://127.0.0.1:8000
# Swagger API Docs: http://127.0.0.1:8000/docs
```

---

## Full Docker Deployment

```powershell
docker-compose up --build -d
```

This builds the frontend and backend in a single multi-stage image (`Dockerfile`), runs `alembic upgrade head`, and starts `postgres`, `redis`, `qdrant`, `backend`, and `nginx`.

---

## API Reference (`/api/v1`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/api/v1/auth/register` | No | Register organization (tenant) + admin user |
| `POST` | `/api/v1/auth/join` | No | Join an existing tenant workspace |
| `POST` | `/api/v1/auth/login` | No | Authenticate and receive JWT token |
| `POST` | `/api/v1/auth/logout` | Yes | Revoke JWT token in Redis |
| `GET` | `/api/v1/auth/me` | Yes | Get current authenticated user info |
| `POST` | `/api/v1/documents/upload` | Yes | Upload `.pdf`, `.docx`, `.csv`, `.txt`, or `.md` (max 15 MB) |
| `GET` | `/api/v1/documents` | Yes | List documents for current tenant |
| `GET` | `/api/v1/documents/{document_id}/status` | Yes | Check background ingestion job status |
| `DELETE` | `/api/v1/documents/{document_id}` | Yes | Delete document from PostgreSQL, Qdrant, and disk |
| `POST` | `/api/v1/chat/query` | Yes | Synchronous RAG query with citations |
| `POST` | `/api/v1/chat/stream` | Yes | Streaming SSE RAG query with citations |
| `GET` | `/api/v1/chat/conversations` | Yes | List user conversations in current tenant |
| `GET` | `/api/v1/chat/conversations/{conversation_id}` | Yes | Get conversation messages and citations |
| `PATCH` | `/api/v1/chat/conversations/{conversation_id}` | Yes | Rename conversation |
| `DELETE` | `/api/v1/chat/conversations/{conversation_id}` | Yes | Delete conversation |
| `GET` | `/api/v1/health` | No | Service health check |

---

## Running Tests & Evaluation

```powershell
# Run pytest suite
.\.venv\Scripts\python.exe -m pytest tests -v

# Run retrieval benchmark (requires Qdrant running)
.\.venv\Scripts\python.exe -m evaluation.run_evaluation
```
