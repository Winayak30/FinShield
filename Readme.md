# FinShield 🛡️
### Pre-Payment Safety Layer & Privacy-First Financial Security Gateway

FinShield is a financial security gateway designed to detect and prevent **Authorised Push Payment (APP) fraud**, **"digital arrests"**, and **remote-access scams** *before* a payment clears. It combines a deterministic, sub-300ms fast-path rules engine, behavioral baselines, device telemetry analysis, an asynchronous multi-agent AI tribunal over read-only FastMCP tools, and a cryptographically bound Trusted Nominee approval workflow.

---

## 🏗️ 3-Subproject Architecture

FinShield sits between a host payment application and the banking/UPI switch with a dual-path architecture:

1. **Fast Path (`finshield-backend/`):** Deterministic Python/FastAPI gateway with PostgreSQL 16 + Redis 7, idempotency enforcement, `<300ms` fail-open SLA, medical MCC tiered grace fallback, PASETO/HMAC single-use nominee tokens, and read-only FastMCP tools.
2. **Tribunal Path (`finshield-agent/`):** Asynchronous multi-agent investigation (`SocialEngineeringAnalyst`, `DeviceCompromiseAnalyst`, `ReviewerAgent`, `ExplainerAgent`) with PII masking, prompt-injection guards, bounded retries, and OpenTelemetry tracing.
3. **Interactive UI Suite (`Finshield_frontend/`):** React + Vite + TypeScript console covering the Host Payment App & SDK Simulator, Analyst Holds Console, Nominee Mobile Portal, SDK Dev Hub, and Observability Dashboard.

```text
Payment App / SDK
        |
        v  POST /v1/payments/evaluate
FastAPI Gateway (finshield-backend)
        |
        v
Deterministic Risk Engine (<300ms Fail-Open SLA)
        |
        +----> ALLOW / STEP_UP / BLOCK
        |
        +----> HOLD (PENDING) ---> PostgreSQL + Outbox + Redis/ARQ Queue
                                            |
                                            v
                                  AI Tribunal (finshield-agent)
                                  [Social + Device] -> Reviewer -> Explainer
                                            |
                                            v
                                  AWAITING_NOMINEE (Single-Use Token + OTP)
                                            |
                                            v
                                  Audited Resolution (APPROVED / REJECTED / EXPIRED)
```

---

## Core Principles

1. **Deterministic money:** The rules engine decides payment verdicts; LLMs only investigate and explain.
2. **Strict `<300ms` fail-open & medical grace:** Infrastructure stalls trigger a `<300ms` fail-open audit trail; high-risk medical MCCs (`8062`, `5912`) route through tiered grace `HOLD` + nominee verification instead of silent hard blocks.
3. **Agent boundaries:** Agents can only *raise* risk (`final_risk >= fast_path_risk`); they never release, freeze, or block funds directly.
4. **Zero raw LLM PII:** PII is masked and untrusted memos are delimiter-isolated before LLM context; data access goes only through read-only FastMCP tools with server-bound identity.
5. **Single-use cryptographic release:** Atomic state machine transitions, Redis single-use nonce replay protection, OTP validation, and idempotency keys (`idempotency_key` + `input_hash`).
6. **Replayable decisions:** `policy_version` and `input_hash` are returned on every evaluation.

---

## 📁 Repository Layout

```text
FinShield/
├── Readme.md
├── .gitignore
├── finshield-backend/       # FastAPI gateway, deterministic engine, Postgres/Redis state, security & FastMCP tools
│   ├── src/
│   │   ├── main.py          # FastAPI entrypoint (src.main:app)
│   │   ├── schemas.py       # Public API contract (Pydantic v2)
│   │   ├── core/            # Config, PII-masking logging, structured AppError
│   │   ├── engine/          # Deterministic fast-path rules, medical MCC grace, <300ms fail-open
│   │   ├── state/           # SQLAlchemy 2.0 models, Alembic, hold state machine, idempotency, ARQ
│   │   ├── security/        # Signed single-use tokens, Redis nonce replay protection, OTP
│   │   └── mcp_server/      # Read-only FastMCP tools + audit logging
│   ├── benchmarks/          # Async load & latency SLA benchmarks
│   ├── docs/                # Exported OpenAPI 3.0 specification
│   └── tests/               # Contract, security replay, engine/fallback, and fail-open tests
├── finshield-agent/         # Asynchronous multi-agent tribunal + local test server + unit/graph tests
└── Finshield_frontend/      # React 18 + Vite + Tailwind + TypeScript interactive UI suite
```

---

## 🚀 Quick Start

### 1. Backend (`finshield-backend`)

Prerequisites: Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker (for PostgreSQL 16 & Redis 7).

```bash
cd finshield-backend
cp .env.example .env
docker compose up -d
uv sync
uv run uvicorn src.main:app --reload
```

Open <http://localhost:8000/docs> for Swagger UI.

Run tests and lint:

```bash
uv run pytest
uv run ruff check
```

### 2. Agent Tribunal (`finshield-agent`)

```bash
cd finshield-agent
uv sync
uv run pytest
uv run uvicorn src.server:app --host 127.0.0.1 --port 8001
```

### 3. Frontend (`Finshield_frontend`)

```bash
cd Finshield_frontend
npm --prefix frontend install
npm run dev
```

---

## ⚙️ Technology Stack

| Component | Technologies |
| --- | --- |
| Language | Python 3.12+, TypeScript |
| Backend API | FastAPI, Pydantic v2 |
| Database | PostgreSQL 16, SQLAlchemy 2.0 (async), Alembic |
| Caching & Queues | Redis 7, ARQ |
| Security | PASETO / HMAC-SHA256 signed single-use tokens, Redis nonce replay cache, PII log filter |
| AI Orchestration | LangGraph / asyncio Tribunal, Google Gemini (`google-genai`) |
| Agent Data Access | FastMCP (read-only tools with server-bound identity) |
| Frontend | React 18, Vite, Tailwind CSS |
| Testing & Telemetry | pytest, pytest-asyncio, httpx benchmarks, OpenTelemetry |
| Deployment | Docker Compose |

---

## 📌 API Contract Highlights

- Money is represented as an integer in paise (`amount_paise > 0`).
- `verdict` is one of `ALLOW`, `STEP_UP`, `HOLD`, `BLOCK`.
- `input_hash` is a SHA-256 hex digest over canonical decision inputs (`idempotency_key` excluded).
- VPAs match `handle@psp`; `simulated_otp` is 6 ASCII digits.
