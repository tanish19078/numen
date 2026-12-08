# Numen Architecture

> **Layer-2 Issuer Control Plane & Pre-Authorization Spend Firewall for AI Agents**

## 1. Compact High-Speed Backend Layout
1. **`backend/app/core.py`** — `@lru_cache` config, Pydantic schemas, `SignerBackend` (`LocalEd25519Signer`), AP2 3-link chain verification + expiry, Luhn PAN minting, HMAC scope locks, `tolerance_bps` JIT checks & Stripe HMAC verification.
2. **`backend/app/ledger.py`** — Thread-local pooled `SQLite WAL` (`synchronous=NORMAL; temp_store=MEMORY`), two-phase hold accounting (`HOLD -> CAPTURE / RELEASE / EXPIRE`) via `card_holds` + auto-reaping, `BEGIN IMMEDIATE` atomic compare-and-swap settlement, balanced integer-paise double-entry `ledger_entries`, 60s/300s sliding-window velocity tracking, `idempotency_keys`, and SHA-256 hash-chained `audit_events`.
3. **`backend/app/firewall.py`** — SSE broadcaster, Gemini Flash/Pro smart router, reservation-aware `BudgetController` (`3x/60s` loop breaker + 5-minute split-payment anti-structuring engine), DeepMind `CaMeL` capability isolation + `CAP_DOM_ATTESTATION`, `AttriGuard` counterfactual firewall (NFKC/HTML-entity/zero-width normalization), `FinePrintAuditor` (punycode `xn--`, homoglyph Levenshtein, annual + monthly traps) & 240-scenario benchmark suite.
4. **`backend/app/main.py`** — FastAPI REST endpoints (including `/api/cards/{id}/void`, `/api/holds`, `/api/holds/reap`), SSE `/api/stream`, `POST /mcp`, `GET /.well-known/agent.json`, `POST /a2a` (`tasks/send` arbitrage) & `POST /api/webhooks/stripe-issuing`.

## 2. Core Data Flow
`Edge Agent (MCP / A2A)` → `Ed25519 + Expiry Check` → `Smart Router (Flash vs Pro)` → `Reservation-Aware Budget/Loop + Anti-Structuring + CaMeL + AttriGuard + FinePrint Quorum` → `Atomic 60s Card Mint + Double-Entry HOLD` → `CAPTURE (CAS Settle + PAN Shred) | RELEASE (Void) | EXPIRE (Auto-Reap)`.
