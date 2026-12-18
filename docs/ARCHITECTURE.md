# Numen Architecture

> **6-Layer Agentic Payment Control Plane & Pre-Authorization Spend Firewall**

## 1. Request Pipeline
```mermaid
flowchart TD
    A["Edge Agent (REST / MCP / A2A / SDK)"] --> B["L1: Scoped Auth, Admin RBAC & Rate Limit"]
    B --> C["L1: Cached Ed25519 IntentMandate + Expiry"]
    C --> D["L2: Reservation Budget, 60s Loop & 5m Anti-Structuring"]
    D --> E["L3: Policy-as-Code (ENFORCE/SHADOW) + CaMeL + AttriGuard + FinePrint"]
    E -->|Trap / Step-Up| P["PASSKEY_REQUIRED + HMAC Webhook"]
    E -->|Clean| M["L4: Single-TX Mint (CARD_JIT / X402_USDC EIP-3009 / UPI_INTENT) + HOLD + Audit"]
    M --> L["L5: CAPTURE / PARTIAL / VOID / EXPIRE / REFUND -> 3-Way Reconciliation + Proof"]
```

## 2. Layers & Modules
- **L0 Ingress (`main.py`, `client.py`):** Async Rust-JSON REST, SSE `/api/stream`, MCP (`/mcp` + stdio `numen-mcp`), A2A (`/.well-known/agent.json`, `/a2a` arbitrage), Stripe JIT webhook, Prometheus `/metrics`, Python SDK (`NumenClient`, `@guard_spend`) & CLI (`numen`).
- **L1 Trust (`core.py`, `ledger.py`, `main.py`):** Per-agent SHA-256 API keys + `NUMEN_ADMIN_KEY` RBAC, AES-256-GCM persistent Ed25519 `KeyRegistry` rotation (`signing_keys`), 3-link AP2 chains (`Intent → Cart → Payment`), signed Passkeys (300s TTL) & signed decision receipts.
- **L2 Velocity & Holds (`ledger.py`, `firewall.py`):** Reservation-aware daily limits (`limit - spent - reserved`), 60s exact retry-loop breaker, 5-minute split-payment anti-structuring detector, atomic `HOLD → CAPTURE / RELEASE / EXPIRE` accounting.
- **L3 Policy & Causal Firewall (`firewall.py`, `_numen_native.c`):** `ENFORCE`/`SHADOW` policies, CaMeL + `CAP_DOM_ATTESTATION` HMAC, AttriGuard (NFKC + HTML entities + zero-width + hidden CSS), FinePrint (C11 `detect_spoof_c` punycode `xn--`, homoglyph Levenshtein, hyphenated brand spoofs, annual & monthly×12 traps), C11 `run_bench240_c` (`6.71M checks/s`), Gemini Flash/Pro router & HMAC approval webhooks.
- **L4 Multi-Rail Execution (`core.py`):** `CARD_JIT` (Luhn PAN + HMAC lock + Stripe Issuing HTTP adapter + permanent `SHREDDED`), `X402_USDC` (exact Ethereum Keccak-256 + SECP256K1 EIP-712/EIP-3009 Base Sepolia USDC), `UPI_INTENT` (`upi://pay` HMAC lock), chunked multi-core GIL-free `batch_sign_ed25519`, partial capture & atomic refunds.
- **L5 Ledger & Reconciliation (`ledger.py`, `firewall.py`):** Exclusive SQLite WAL pool (`_DBSlot`), authoritative RAM mirror (`_MemState`, invalidated via `conn.total_changes`) with zero-parse `(obj, raw_json)` idempotency cache (`2.85M req/s`), 15 tables, 5-statement bulk `executemany` group-commit `bulk_mint_holds_atomic` (`8,022 req/s`), hash-chained `audit_events`, ring-buffer p50/p95/p99 telemetry & offline-verifiable compliance proofs.

## 3. Double-Entry & 3-Way Reconciliation Invariants
| Event | DEBIT | CREDIT | Amount (paise) |
|---|---|---|---|
| **HOLD** | `vault_acme_01` | `hold:{card_id}` | `P` |
| **CAPTURE** (`S==P` / `S<P` / `S>P`) | `hold:{card_id}` (+ delta) | `merchant:{name}` (+ `vault` if `S<P`) | `S` (+ `|P-S|`) |
| **RELEASE / EXPIRE** | `hold:{card_id}` | `vault_acme_01` | `P` |
| **REFUND** (`R<=settled`) | `merchant:{name}` | `vault_acme_01` | `R` |

`reconcile_vault_and_ledger()` asserts `SUM(DEBIT)==SUM(CREDIT)`, `initial_vault + vault_net_flow == balance - active_holds`, and `escrow_net == active_holds` (**0-paise variance**).
