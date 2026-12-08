# Numen — High-Speed Agentic Payment Control Plane

> Pre-authorization causal firewall (`CaMeL` + `AttriGuard` + FinePrint + Anti-Structuring + Policy-as-Code), two-phase double-entry hold ledger, multi-rail execution (`CARD_JIT`, `X402_USDC`, `UPI_INTENT`), and 3-way reconciliation compacted into 4 core modules.

## Structure
- `backend/app/core.py` — Cached config, Pydantic v2 schemas, `KeyRegistry` rotation, Ed25519 AP2 chains, signed Passkeys & decision receipts, Luhn/HMAC/x402/UPI instruments & Stripe JIT HMAC.
- `backend/app/ledger.py` — Zero-syscall thread-local SQLite WAL pool, two-phase `card_holds` (`HOLD/CAPTURE/RELEASE/EXPIRE`), partial capture & refunds, 3-way reconciliation, compliance proofs & hash-chained audits.
- `backend/app/firewall.py` — Microsecond-cached quorum (`Budget`, `Anti-Structuring`, `PolicyEngine`, `CaMeL`, `AttriGuard`, `FinePrint`), Gemini Smart Router, ring-buffer telemetry & 240-case suite.
- `backend/app/main.py` — FastAPI REST, scoped agent auth, SSE (`/api/stream`), MCP (`/mcp`), A2A (`/.well-known/agent.json`, `/a2a`) & Stripe JIT (`/api/webhooks/stripe-issuing`).
- `docs/ARCHITECTURE.md` — Full 6-layer control-plane specification.

## Quickstart & Verify
```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest -v tests\test_numen_core.py
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
