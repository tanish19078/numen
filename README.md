# Numen — High-Speed Agentic Payment Control Plane

> **Pre-authorization causal firewall, two-phase double-entry hold ledger, multi-rail scoped execution (`CARD_JIT`, `X402_USDC`, `UPI_INTENT`), and 3-way reconciliation compacted into 4 core Python modules.**

Autonomous AI agents break traditional corporate cards. Static spending limits cannot stop **sub-limit prompt injections**, **hidden annual SaaS traps** disguised as ₹99 trials, **punycode/homoglyph domain spoofing**, **split-payment structuring (smurfing)**, or **concurrent card over-minting**.

**Numen** sits as a deterministic **Layer-2 Agentic Payment Control Plane** between AI agents (via REST, MCP, or A2A) and payment rails. Every spend request is cryptographically bound to a human-signed Ed25519 `IntentMandate`, inspected by a sub-millisecond causal firewall, reserved via atomic two-phase hold accounting, and executed on single-use 60-second scoped instruments that permanently shred after settlement.

---

## Core Capabilities (6-Layer Stack)

| Layer | What It Enforces |
|---|---|
| **L0 — Protocol Ingress** | FastAPI REST API, live SSE event stream (`/api/stream`), **MCP JSON-RPC 2.0** (`/mcp`), **A2A** discovery & multi-vendor arbitrage (`/.well-known/agent.json`, `/a2a`), and **Stripe Issuing JIT** webhook (`/api/webhooks/stripe-issuing`). |
| **L1 — Identity, Auth & Crypto Trust (Layer A)** | SHA-256-hashed per-agent scoped API keys (`X-Agent-Key` / `Authorization: Bearer`), live Ed25519 `KeyRegistry` rotation (`GET /api/keys`, `POST /api/keys/rotate`), 3-link AP2 mandate chains (`IntentMandate → CartMandate → PaymentMandate`), and Ed25519 signed human Passkeys with 300s TTL expiry. |
| **L2 — Two-Phase Holds & Anti-Structuring (Layer B)** | Reservation-aware `BudgetController`, `3x/60s` exact-match retry-loop breaker, 5-minute split-payment anti-structuring engine (same-merchant splits & cross-merchant bursts), and atomic `HOLD → CAPTURE / RELEASE / EXPIRE` accounting with automatic expiry reaping. |
| **L3 — Policy-as-Code & Causal Firewall (Layer C)** | Declarative `ENFORCE` and `SHADOW` policy rules (domain allow/block lists, MCC blocks, currency locks, UTC hour windows, hard caps, and `step_up_above_inr` Passkey escalation), DeepMind **CaMeL** capability isolation + `CAP_DOM_ATTESTATION` HMAC, **AttriGuard** counterfactual drift (NFKC + HTML-entity + zero-width normalization), **FinePrint** auditor (punycode `xn--`, homoglyph Levenshtein, annual + `monthly×12` traps), Gemini 2.5 Flash/Pro smart router, and Ed25519 **signed decision receipts**. |
| **L4 — Multi-Rail Execution & Lifecycle (Layer D)** | Scoped 60-second payment instruments across **`CARD_JIT`** (Luhn PAN + HMAC scope lock + `tolerance_bps` + PAN shredding), **`X402_USDC`** (Ed25519-signed exact-USDC payment authorization), and **`UPI_INTENT`** (scoped `upi://pay` URI + HMAC lock), plus **partial capture** (`allow_partial`), **void**, and **atomic refunds** with over-refund protection. |
| **L5 — Ledger, Reconciliation & Proofs (Layer E)** | Thread-local pooled SQLite WAL (`mmap_size=64MB`, `cache_size=-16MB`), single-transaction hold+audit commits, integer-paise double-entry `ledger_entries`, **3-way vault-ledger-escrow reconciliation** (0-paise variance), ring-buffer p50/p95/p99 telemetry, and offline-verifiable Ed25519 **compliance proof bundles**. |

---

## Measured Performance & Compact Footprint

Measured locally on Windows Python 3.12 against the full 6-layer backend (`pytest` + microbenchmark):

| Metric | Observed Result |
|---|---:|
| **End-to-End Spend Evaluation** (sync WAL + 3x Ed25519 + double-entry + audit) | **`0.391 ms / eval`** (`2,561 req/s`) |
| **Group-Commit Batch Evaluation** (`POST /api/spend/batch`, 200 reqs) | **`0.288 ms / eval`** (`3,473 req/s` engine · `2,744 req/s` over HTTP) |
| **Idempotent Cache Hits** (RAM mirror) | **`0.0215 ms / eval`** (`46,453 req/s`) |
| **240-Scenario Firewall Benchmark** (with C11 native kernel) | **`2.60 ms` total** (`92,217 checks/s` · `p50 = 0.009 ms`, `p95 = 0.013 ms`) |
| **Firewall Accuracy (240 cases)** | **100.0%** sub-limit injection block rate · **0** false positives · **₹0.00** post-settlement bleed |
| **Test Suite** | **24/24 passed** across 5 suites (core, Phase 1 DevX, Phase 2 Hardening, Phase 3 Live Rails, Phase 4 Adversarial Red-Team & 500-op Fuzz) |

---

## Repository Layout

| Path | Responsibility |
|---|---|
| `backend/app/core.py` | Cached settings, Pydantic v2 models, buffered CSPRNG (`fast_id`), `KeyRegistry` rotation, Ed25519 AP2 chains, signed Passkeys & decision receipts, `CARD_JIT` / `X402_USDC` / `UPI_INTENT` instruments, Stripe JIT HMAC. |
| `backend/app/_numen_native.c` | Optional ISO C11 CPython extension (`luhn_check`, `luhn_complete`, bounded Levenshtein, single-pass firewall scanner) with automatic pure-Python fallback. |
| `backend/app/ledger.py` | Shared exclusive SQLite WAL pool (`_DBSlot`), authoritative RAM state mirror (`_MemState`), RAM velocity ring, group-commit `batch_transaction`, 14 tables, two-phase `card_holds`, partial capture & refunds, 3-way reconciliation, compliance proofs. |
| `backend/app/firewall.py` | Native C11-accelerated quorum (`Budget`, `Anti-Structuring`, `PolicyEngine`, `CaMeL`, `AttriGuard`, `FinePrint`), `batch_evaluate_spend_requests`, Gemini Flash/Pro router, SSE broadcaster, ring-buffer telemetry, 240-case suite. |
| `backend/app/main.py` | Async Rust-JSON FastAPI REST endpoints (including `POST /api/spend/batch`), scoped agent auth (`_enforce_auth`), SSE `/api/stream`, MCP `/mcp`, A2A `/.well-known/agent.json` & `/a2a`, Stripe JIT webhook. |
| `backend/app/sdk.py` | Python SDK (`NumenClient`, `@guard_spend` decorator, offline receipt verification, OpenAI/Anthropic tool export). |
| `backend/app/mcp_stdio.py` | Standard stdio JSON-RPC 2.0 MCP server (`numen-mcp`) for Claude Desktop, Cursor & local agent runtimes. |
| `backend/app/cli.py` | CLI (`numen serve`, `numen mcp`, `numen bench`, `numen reconcile`, `numen proof`). |
| `backend/app/rails.py` | Live Stripe Issuing HTTP adapter + exact Ethereum Keccak-256 & SECP256K1 EIP-712/EIP-3009 x402 USDC signing. |
| `Dockerfile` / `docker-compose.yml` | Multi-stage slim Python 3.12 container compiling `_numen_native.so` with persistent `/data/numen.db`. |
| `.github/workflows/ci.yml` | GitHub Actions CI compiling C11 native accelerator, running full pytest suite & enforcing latency budgets. |
| `backend/tests/` | 24 end-to-end tests: core 6 layers, SDK/stdio MCP/CLI, RBAC/keystore/rate-limits, Keccak/EIP-3009/Stripe, red-team evasion, 12-thread races & 500-op fuzzing. |
| `docs/ARCHITECTURE.md` | Detailed 6-layer architecture, Mermaid request pipeline, double-entry math, SQLite schema, and threat model. |

---

## Quickstart

### 1. Install & Run Tests

**Windows (PowerShell):**
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -v tests\test_numen_core.py
```

**macOS / Linux:**
```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest -v tests/test_numen_core.py
```

### 2. Optional: Build Native C11 Accelerator (`_numen_native`)
Numen runs out of the box in pure Python, or compiles `backend/app/_numen_native.c` for native C11 hot-path scanning:
```powershell
gcc -O3 -march=native -shared -I"<PYTHON_BASE>\Include" backend\app\_numen_native.c -L"<PYTHON_BASE>" -lpython312 -o backend\app\_numen_native.pyd
```

### 3. Start the API Server
```powershell
cd backend
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

### 3. Example Flows

**Evaluate & Mint a Scoped Spend Instrument (`CARD_JIT`, `X402_USDC`, or `UPI_INTENT`):**
```bash
curl -X POST http://127.0.0.1:8000/api/spend/evaluate \
  -H "Content-Type: application/json" \
  -d '{
    "agent_id": "agent-devops",
    "merchant_name": "RunPod Cloud",
    "merchant_domain": "runpod.io",
    "merchant_mcc": "CLOUD",
    "amount_inr": 3400.0,
    "rail": "CARD_JIT",
    "cart_items": ["2x NVIDIA A100 GPU hours"]
  }'
```

**Settle (Exact or Partial Capture) & Verify 3-Way Reconciliation:**
```bash
curl -X POST http://127.0.0.1:8000/api/cards/<CARD_ID>/charge \
  -H "Content-Type: application/json" \
  -d '{"merchant_name": "RunPod Cloud", "merchant_mcc": "CLOUD", "amount_inr": 3400.0, "allow_partial": false}'

curl http://127.0.0.1:8000/api/reconciliation
```

---

## Configuration (Environment Variables)

All settings are read once via `@lru_cache` in `core.get_settings()` (optionally loaded from `.env` in the repo root):

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | `""` | Optional. Blank runs 100% deterministic offline mode; set to enable live Gemini Flash/Pro audits. |
| `GEMINI_FLASH_MODEL` | `gemini-2.5-flash` | Fast-path model for trusted domains with clean DOM. |
| `GEMINI_PRO_MODEL` | `gemini-2.5-pro` | Escalation model for untrusted DOM, long T&Cs, or unverified domains. |
| `NUMEN_DB_PATH` | `backend/numen.db` | SQLite WAL database file path. |
| `NUMEN_CARD_TTL_SECONDS` | `60` | Ephemeral instrument & hold TTL in seconds. |
| `NUMEN_ATTRIGUARD_DRIFT_THRESHOLD` | `0.25` | Counterfactual drift threshold above which requests are blocked. |
| `NUMEN_HMAC_SECRET` | `numen-dev-sandbox-secret-change-in-prod` | HMAC-SHA256 secret for card scope locks and DOM attestation. |
| `NUMEN_SIGNING_SEED_HEX` | `""` | Optional hex seed for deterministic initial Ed25519 key derivation. |
| `STRIPE_WEBHOOK_SECRET` | `whsec_numen_dev_stripe_jit_secret` | HMAC secret verifying `Stripe-Signature` on `/api/webhooks/stripe-issuing`. |
| `NUMEN_REQUIRE_DOM_ATTESTATION` | `false` | Require valid `dom_attestation_hmac` on every spend request. |
| `NUMEN_REQUIRE_AUTH` | `false` | Require scoped `X-Agent-Key` / `Bearer` auth and signed Passkey approvals globally. |
| `NUMEN_ADMIN_KEY` | `""` | Bootstrap admin API key for RBAC-protected admin routes (`/api/auth/keys`, `/api/keys/rotate`, `/api/policies`, `/api/reset`). |
| `NUMEN_MAX_BATCH_SIZE` | `500` | Maximum requests accepted per `POST /api/spend/batch` call. |
| `NUMEN_RATE_LIMIT_RPM` | `0` | Per-key/IP sliding-window requests-per-minute cap (`0` = unlimited). |
| `STRIPE_API_KEY` | `""` | Optional Stripe Issuing API key for live virtual card creation/cancellation. |
| `STRIPE_CARDHOLDER_ID` | `""` | Stripe Issuing cardholder ID when using live Stripe Issuing. |
| `NUMEN_EVM_PRIVATE_KEY_HEX` | `""` | Optional 32-byte hex SECP256K1 key for EVM EIP-712/EIP-3009 x402 USDC signing. |
| `NUMEN_APPROVAL_WEBHOOK_URL` | `""` | Optional webhook URL receiving HMAC-signed (`X-Numen-Signature`) Passkey & structuring alerts. |

---

## API & Protocol Reference

| Group | Endpoints |
|---|---|
| **Discovery & Health** | `GET /`, `GET /api/health`, `GET /api/state`, `POST /api/reset`, `GET /api/scenarios`, `GET /api/stream` (SSE) |
| **Spend & Mandates** | `POST /api/spend/evaluate`, `POST /api/spend/batch`, `POST /api/mandates`, `POST /api/mandates/{id}/verify-tamper`, `POST /api/mandates/verify-chain/{pm_id}`, `POST /api/agents/{id}/toggle-status`, `POST /api/passkeys/{id}/resolve` |
| **Cards, Holds & Refunds** | `POST /api/cards/{id}/charge`, `POST /api/cards/{id}/void`, `POST /api/cards/{id}/refund`, `GET /api/holds`, `POST /api/holds/reap` |
| **Auth, Keys & Policies** | `POST /api/auth/keys`, `GET /api/keys`, `POST /api/keys/rotate`, `POST /api/policies`, `GET /api/policies`, `DELETE /api/policies/{id}` |
| **Ops, Ledger & Proofs** | `GET /api/ledger/entries`, `GET /api/audit/verify-chain`, `GET /api/reconciliation`, `GET /api/metrics`, `GET /metrics` (Prometheus), `GET /api/compliance/proof`, `POST /api/benchmarks/run` |
| **Agent Protocols & Rails** | `POST /mcp` (`request_scoped_card`, `get_agent_allowance`, `settle_ephemeral_card`, `void_ephemeral_card`), `GET /.well-known/agent.json`, `POST /a2a` (`tasks/send` arbitrage), `POST /api/webhooks/stripe-issuing` |

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the complete system architecture, double-entry accounting invariants, SQLite schema, and threat model.
