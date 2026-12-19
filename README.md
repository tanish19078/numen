# Numen — High-Speed Agentic Payment Control Plane

> Pre-authorization causal firewall, two-phase double-entry hold ledger, multi-rail scoped execution (`CARD_JIT`, `X402_USDC` EIP-3009, `UPI_INTENT`), and 3-way reconciliation compacted into 5 Python modules + an ISO C11 accelerator.

## Architecture & Footprint
- `backend/app/core.py` — Cached settings & HMAC keys, Pydantic schemas + zero-alloc `_mk` slot constructor, buffered CSPRNG, `KeyRegistry` + AES-256-GCM keystore, chunked multi-core GIL-free `batch_sign_ed25519`, direct canonical/card JSON builders, Ed25519 AP2 chains, decision receipts, Luhn/Stripe Issuing & C11-accelerated Ethereum Keccak-256 EIP-712/EIP-3009 x402 USDC.
- `backend/app/ledger.py` — Exclusive SQLite WAL pool (`_DBSlot`), in-place authoritative RAM mirror (`_MemState`), bounded 4,096-entry LRU idempotency cache, strictly `O(1)` sliding-window velocity engine, pre-compiled policy rules, 15 indexed tables, two-phase `card_holds`, 5-statement bulk `executemany` group-commit batching, single-pass 3-way reconciliation & compliance proofs.
- `backend/app/firewall.py` — Single-pass C11-accelerated quorum (`Budget`, `Anti-Structuring`, `PolicyEngine`, `CaMeL`, `AttriGuard`, `FinePrint`), 3-stage parallel Ed25519 mint & blocked-storm batch engine, Gemini Flash/Pro router, HMAC approval webhooks, telemetry & C11 240-case benchmark.
- `backend/app/main.py` — Async Rust-JSON FastAPI REST (`TypeAdapter.dump_json` + zero-serialize RAM idempotency short-circuit), Admin RBAC, rate limiter, SSE (`/api/stream`), MCP (`/mcp`), A2A (`/a2a`), Prometheus (`/metrics`) & Stripe JIT (`/api/webhooks/stripe-issuing`).
- `backend/app/client.py` — Python SDK (`NumenClient`, `@guard_spend`), OpenAI tool export, stdio MCP server (`numen-mcp`) & CLI (`numen`).
- `backend/app/_numen_native.c` — Optional ISO C11 CPython accelerator (`luhn`, `mint_pan_cvv_c`, `keccak256_c`, bounded Levenshtein, single-pass firewall scanner, `detect_spoof_c`, `run_bench240_c`) with pure-Python fallback.
- `docs/ARCHITECTURE.md` — Full 6-layer specification, accounting invariants & threat model.

## Benchmarks (Observed)
- **C11 240-Case Adversarial Firewall Suite (100x = 24,000 checks):** `0.0275 ms/suite` (`8,717,762 checks/s`, 100% block rate, 0 FP)
- **Zero-Parse Bounded-LRU Idempotent Cache Hits (10,000x):** `0.44 µs/eval` (`2,294,736 req/s`)
- **C11 Ethereum Keccak-256 (10,000x):** `0.37 µs/hash` (`2,679,457 hashes/s`) · **X402_USDC EIP-3009 Sign (50x):** `0.494 ms/sig` (`2,022 sigs/s`, **16.7× faster**)
- **O(1) Sliding-Window Velocity Check (10,000x):** `1.88 µs/call` (`530,895 calls/s`)
- **Atomic Card Settlement (100x on 1k-card DB):** `0.135 ms/settle` (`7,400 settles/s`, **12.0× faster**)
- **Multi-Core Parallel Group-Commit Batch (1,000x, 3,000 Ed25519 sigs + WAL):** `153.5 µs/eval` (`6,516 req/s`, peak RAM `-32%` to `10.8 MB`) · **HTTP `/api/spend/batch` Storm (500x):** `0.346 ms/req` (`2,889 req/s`)
- **Single-Pass 3-Way Reconciliation (1k holds):** `0.53 ms` · **Audit Hash-Chain Verify (1k+ events):** `3.61 ms`
- **Test Suite:** `24/24` tests passing (core 6 layers, SDK/MCP/CLI, RBAC/keystore, Keccak/EIP-3009/Stripe, red-team evasion, 12-thread races & 500-op ledger fuzz).

## Quickstart
```powershell
cd backend
python -m venv .venv; .\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -v tests\
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
Docker: `docker compose up --build` · Native C11 build (Windows): `gcc -O3 -march=native -shared -I"<PY>\Include" backend\app\_numen_native.c -L"<PY>" -lpython312 -o backend\app\_numen_native.pyd`

## Environment Variables
`GEMINI_API_KEY`, `GEMINI_FLASH_MODEL`, `GEMINI_PRO_MODEL`, `NUMEN_DB_PATH`, `NUMEN_CARD_TTL_SECONDS` (`60`), `NUMEN_ATTRIGUARD_DRIFT_THRESHOLD` (`0.25`), `NUMEN_HMAC_SECRET`, `NUMEN_SIGNING_SEED_HEX`, `STRIPE_WEBHOOK_SECRET`, `NUMEN_REQUIRE_DOM_ATTESTATION`, `NUMEN_REQUIRE_AUTH`, `NUMEN_ADMIN_KEY`, `NUMEN_MAX_BATCH_SIZE` (`500`), `NUMEN_RATE_LIMIT_RPM` (`0`), `STRIPE_API_KEY`, `STRIPE_CARDHOLDER_ID`, `NUMEN_EVM_PRIVATE_KEY_HEX`, `NUMEN_APPROVAL_WEBHOOK_URL`.

## Endpoints
- **Spend & Mandates:** `POST /api/spend/evaluate`, `POST /api/spend/batch`, `POST /api/mandates`, `POST /api/mandates/{id}/verify-tamper`, `POST /api/mandates/verify-chain/{pm_id}`, `POST /api/passkeys/{id}/resolve`
- **Cards & Holds:** `POST /api/cards/{id}/charge`, `POST /api/cards/{id}/void`, `POST /api/cards/{id}/refund`, `GET /api/holds`, `POST /api/holds/reap`
- **Auth, Keys & Policies:** `POST /api/auth/keys`, `GET /api/keys`, `POST /api/keys/rotate`, `POST/GET /api/policies`, `DELETE /api/policies/{id}`
- **Ops & Protocols:** `GET /api/reconciliation`, `GET /api/metrics`, `GET /metrics`, `GET /api/compliance/proof`, `GET /api/audit/verify-chain`, `GET /api/stream`, `POST /mcp`, `GET /.well-known/agent.json`, `POST /a2a`, `POST /api/webhooks/stripe-issuing`
