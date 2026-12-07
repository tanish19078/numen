# Numen — High-Speed Layer-2 Agentic Spend Control Backend

> Pre-authorization causal firewall (`CaMeL` + `AttriGuard` + FinePrint + Punycode) and single-use AP2 virtual card issuer compacted into 4 core modules.

## Structure
- `backend/app/core.py` — Cached config, Pydantic v2 schemas, `Ed25519` AP2 chains, Luhn/HMAC card JIT & Stripe signature verification.
- `backend/app/ledger.py` — Thread-local pooled `SQLite WAL`, atomic CAS settlement, double-entry paise ledger, idempotency & hash-chained audits.
- `backend/app/firewall.py` — Consensus quorum (`Budget`, `CaMeL`, `AttriGuard`, `FinePrint`), Gemini Smart Router, SSE & 240-case suite.
- `backend/app/main.py` — FastAPI REST, MCP (`/mcp`), A2A (`/.well-known/agent.json`, `/a2a`) & Stripe JIT (`/api/webhooks/stripe-issuing`).
- `docs/ARCHITECTURE.md` — System architecture specification.

## Quickstart & Verify
```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest -v tests\test_numen_core.py
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
