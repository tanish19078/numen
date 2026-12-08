# Numen Architecture

> **Full-Stack Agentic Payment Control Plane & Pre-Authorization Spend Firewall (4 Core Modules)**

## 1. Layered Control Plane Architecture
| Layer | Capabilities | Primary Module |
|---|---|---|
| **L0 — Protocol Ingress** | REST API, SSE `/api/stream`, MCP JSON-RPC 2.0 (`/mcp`), A2A (`/.well-known/agent.json`, `/a2a` vendor arbitrage), Stripe JIT webhook | `backend/app/main.py` |
| **L1 — Identity, Auth & Crypto Trust (Layer A)** | Scoped per-agent API keys (`X-Agent-Key` / Bearer), Ed25519 `KeyRegistry` live key rotation, AP2 3-link mandate chains (`Intent` → `Cart` → `Payment`), signed human Passkeys + TTL expiry, LRU-cached Ed25519 verification | `backend/app/core.py`, `backend/app/main.py` |
| **L2 — Velocity, Holds & Anti-Structuring (Layer B)** | Reservation-aware `BudgetController`, `3x/60s` exact retry-loop breaker, 5-minute split-payment / smurfing anti-structuring detector, atomic `HOLD → CAPTURE / RELEASE / EXPIRE` accounting | `backend/app/ledger.py`, `backend/app/firewall.py` |
| **L3 — Policy-as-Code & Causal Firewall (Layer C)** | Declarative `ENFORCE` / `SHADOW` policy rules (domain/MCC/currency/hour/cap/step-up), DeepMind `CaMeL` + `CAP_DOM_ATTESTATION`, `AttriGuard` (NFKC/HTML/zero-width), `FinePrint` (punycode/homoglyph/recurring traps), Gemini Flash/Pro router, Ed25519 signed decision receipts | `backend/app/firewall.py`, `backend/app/core.py` |
| **L4 — Multi-Rail Execution & Lifecycle (Layer D)** | Scoped 60s instruments across `CARD_JIT` (Luhn + HMAC + Stripe JIT), `X402_USDC` (signed exact-USDC header), and `UPI_INTENT` (`upi://pay` HMAC lock), plus partial capture (`allow_partial`), void, and atomic refunds | `backend/app/core.py`, `backend/app/ledger.py` |
| **L5 — Ledger, Reconciliation & Proofs (Layer E)** | Thread-local pooled SQLite WAL (`mmap` + `cache_size`), single-tx hold+audit commits, integer-paise double-entry ledger, 3-way vault-ledger-escrow reconciliation, ring-buffer p50/p95/p99 telemetry, and offline-verifiable Ed25519 compliance bundles | `backend/app/ledger.py`, `backend/app/firewall.py` |

## 2. Execution Flow
`Edge Agent (MCP / A2A / REST + Scoped Key)` → `Ed25519 Mandate + Expiry Check` → `Reservation-Aware Budget + Anti-Structuring` → `Policy-as-Code (ENFORCE/SHADOW)` → `CaMeL + AttriGuard + FinePrint Quorum` → `Single-TX Atomic Mint (CARD_JIT / X402_USDC / UPI_INTENT) + Double-Entry HOLD + Audit Hash` → `CAPTURE / PARTIAL CAPTURE / VOID / EXPIRE / REFUND` → `3-Way Reconciliation + Signed Compliance Proof`.
