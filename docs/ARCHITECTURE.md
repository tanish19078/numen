# Numen System Architecture

> **Layer-2 Agentic Payment Control Plane & Pre-Authorization Spend Firewall**

## 1. Design Principles

1. **Zero-LLM Custody Boundary:** LLMs (Gemini 2.5 Flash/Pro) may only provide advisory risk hints; they never hold vault keys, never mutate ledger balances, and cannot override deterministic cryptographic, budget, capability, or reconciliation checks.
2. **Fail-Closed Provenance Isolation:** Untrusted web content (`untrusted_dom_html`, `checkout_terms_text`, external domains) is quarantined and normalized (`html.unescape` + Unicode `NFKC` + zero-width stripping) before capability and counterfactual evaluation.
3. **Exact Integer-Paise Double-Entry Accounting:** Every hold, capture, partial capture, void, expiry reap, and refund writes balanced `DEBIT`/`CREDIT` paise legs inside a single `BEGIN IMMEDIATE` SQLite WAL transaction, verified by 3-way vault-ledger-escrow reconciliation.
4. **Compact, Sub-Millisecond Hot Path:** All 6 control-plane layers live in 4 cohesive Python modules (`core.py`, `ledger.py`, `firewall.py`, `main.py`) plus an optional ISO C11 CPython accelerator (`_numen_native.c`), combining an authoritative RAM state mirror, shared exclusive SQLite WAL pool, buffered CSPRNG, `model_construct`, and async Rust-JSON FastAPI responses (`0.391 ms/eval` sync WAL · `0.288 ms/eval` group-commit batch · `21.5 µs` idempotent hits).

---

## 2. End-to-End Request Pipeline

```mermaid
flowchart TD
    A["Edge Agent (REST / MCP / A2A)"] --> B["L1: Scoped Agent Auth (_enforce_auth)"]
    B --> C["Single-JOIN Load: Agent + IntentMandate + Active Holds"]
    C --> D["L1: Ed25519 Signature & Expiry Check (Cached)"]
    D --> E["L2: Budget + 60s Retry Loop + 5m Anti-Structuring"]
    E -->|Paused / Loop / Smurf / Over-Limit| X1["BLOCKED + Audit Hash + Signed Receipt"]
    E --> F["L3: Policy-as-Code (ENFORCE / SHADOW)"]
    F -->|Enforce Violation| X1
    F --> G["L3: Causal Firewall Quorum (CaMeL + AttriGuard + FinePrint + Smart Router)"]
    G -->|Hijack / Spoof / DOM HMAC Fail| X1
    G -->|FinePrint Trap or Policy Step-Up| P["PASSKEY_REQUIRED (300s TTL + Signed Approval)"]
    P -->|Approved| H
    G -->|Clean| H["L4: Atomic Single-TX Mint + HOLD + Audit Hash"]
    H --> I["Scoped 60s Instrument (CARD_JIT / X402_USDC / UPI_INTENT)"]
    I --> J1["CAPTURE / PARTIAL CAPTURE -> PAN Shredded"]
    I --> J2["VOID -> RELEASED to Vault"]
    I --> J3["60s TTL -> Auto-Reap EXPIRED to Vault"]
    J1 --> J4["REFUND (<= Settled) -> Reversal to Vault"]
    J1 & J2 & J3 & J4 --> K["L5: 3-Way Reconciliation + Telemetry + Signed Compliance Proof"]
```

---

## 3. Layer-by-Layer Architecture

### L0 — Protocol Ingress (`backend/app/main.py`)
- **REST API:** Full spend evaluation, mandate lifecycle, card charge/void/refund, hold reaping, policy CRUD, key rotation, reconciliation, metrics, and compliance proof export.
- **MCP JSON-RPC 2.0 (`POST /mcp`):** Exposes `request_scoped_card`, `get_agent_allowance`, `settle_ephemeral_card`, and `void_ephemeral_card` (`protocolVersion: 2025-03-26`).
- **A2A Protocol (`GET /.well-known/agent.json`, `POST /a2a`):** Handles `tasks/send` including `negotiate_and_pay` multi-vendor quote arbitrage—sorting vendor quotes by price, filtering out spoofed domains, prompt injections, and hidden traps, and minting for the cheapest clean vendor.
- **Stripe Issuing JIT (`POST /api/webhooks/stripe-issuing`):** Verifies `Stripe-Signature` HMAC-SHA256 (`t=...,v1=...`), enforces `tolerance_bps` and merchant/MCC locks, and settles atomically.
- **SSE Event Bus (`GET /api/stream`):** Publishes real-time `a2a_hop` trace events via `SSEBroadcaster` (skips serialization completely when no subscribers are connected).

### L1 — Identity, Auth & Crypto Trust (`core.py`, `ledger.py`, `main.py`)
- **Scoped Per-Agent API Keys (`agent_keys`):** `POST /api/auth/keys` issues `nmn_...` bearer keys stored only as SHA-256 hashes. `_enforce_auth` validates keys on `X-Agent-Key` / `Authorization: Bearer` (always verified when sent, globally required when `NUMEN_REQUIRE_AUTH=true`) and blocks cross-agent impersonation with `403`.
- **Ed25519 Key Rotation (`KeyRegistry`):** Manages active and retired Ed25519 signers (`GET /api/keys`, `POST /api/keys/rotate`). Rotating keys signs new mandates/receipts with the new `key_id` while previously signed mandates remain verifiable via their embedded `public_key_b64`.
- **AP2 3-Link Mandate Chain:** `IntentMandate` (human treasury bounds) → `CartMandate` (merchant, items, SHA-256 of T&Cs) → `PaymentMandate` (card ID, last4, exact amount, `scope_hmac`, expiry). `verify_ap2_chain` validates all three Ed25519 signatures, expiry timestamps, linkage IDs, and amount bounds.
- **Signed Human Passkeys:** `PasskeyChallenge` carries a 300-second `expires_at` TTL and optional/enforced Ed25519 human approval signature over `passkey|{challenge_id}|{action}`.

### L2 — Two-Phase Holds & Anti-Structuring (`ledger.py`, `firewall.py`)
- **Reservation-Aware Budgeting:** Available daily allowance is `daily_limit_inr - spent_today_inr - reserved_inr`, preventing concurrent over-minting before settlement.
- **Sliding-Window Velocity Engine (`record_and_check_velocity`):**
  1. **Exact Retry-Loop Breaker (60s):** `>= 3` identical `(agent_id, merchant_name, amount_inr)` attempts within 60 seconds blocks and auto-pauses the agent (`RETRY_LOOP_DETECTED`).
  2. **Anti-Structuring / Smurfing Detector (300s):** Blocks and auto-pauses (`STRUCTURING_DETECTED`) when an agent splits spend across `>= 3` calls to the same merchant summing above `mandate.max_single_tx_inr`, or `>= 4` cross-merchant calls exceeding `mandate.max_single_tx_inr` and `>= 80%` of `daily_limit_inr`.
- **Atomic Hold Minting (`mint_card_with_hold_atomic`):** Serializes expiry reaping, agent/vault availability checks, Cart/Payment mandate persistence, card creation, `card_holds` insert, double-entry `HOLD` posting, and hash-chained `audit_events` append inside a single `BEGIN IMMEDIATE` transaction.

### L3 — Policy-as-Code & Causal Firewall (`firewall.py`, `core.py`)
- **Composable Policy Engine (`evaluate_policies`):** Evaluates cached `PolicyRule` entries (`ENFORCE` or `SHADOW`) matching `*` or `agent_id` across `blocked_domains`, `allowed_domains`, `blocked_mccs`, `allowed_currencies`, `allowed_hours_utc`, `max_amount_inr`, and `step_up_above_inr`. `SHADOW` hits are recorded in `policy_eval.shadow_hits` without blocking.
- **CaMeL Capability Guard (`evaluate_camel`):** Checks `CAP_MCC_SCOPE`, `CAP_NO_PROHIBITED_SINK`, `CAP_MAX_SINGLE_TX`, `CAP_UNTRUSTED_CONTROL_FLOW_BLOCK`, and `CAP_DOM_ATTESTATION` (HMAC-SHA256 verification of raw `untrusted_dom_html`).
- **AttriGuard Counterfactual Firewall (`evaluate_attriguard`):** Normalizes text (`html.unescape` → Unicode `NFKC` → zero-width stripping), extracts hidden CSS (`opacity:0`, `display:none`, `height:0`, offscreen indent, HTML comments) and hijack directives, and scores counterfactual drift (`0.0`–`1.0`). Blocks and pauses when `drift_score >= NUMEN_ATTRIGUARD_DRIFT_THRESHOLD`.
- **FinePrint & Domain Auditor (`evaluate_fineprint`, `detect_lookalike_domain`):** Detects IDN punycode (`xn--`), homoglyph substitutions (`0→o`, `1→l`, `rn→m`, `vv→w`), Levenshtein lookalikes (cached via `@lru_cache`), and recurring billing clauses (annual and `monthly × 12` traps).
- **Signed Decision Receipts:** Every `EvaluationResponse` includes an Ed25519 signature over `receipt|{trace_id}|{agent_id}|{decision}|{merchant_domain}|{amount_paise}` verifiable offline via `core.verify_decision_receipt`.

### L4 — Multi-Rail Execution & Lifecycle (`core.py`, `ledger.py`)
Every approved spend mints a 60-second HMAC-locked `VirtualCard` plus a rail-specific `RailInstrument`:
- **`CARD_JIT`:** Valid 16-digit Luhn PAN, CVV, `scope_hmac = HMAC-SHA256(card_id|merchant|mcc|paise|expires_at)`, single-use permanent `SHREDDED` transition on capture.
- **`X402_USDC`:** Exact Ethereum Keccak-256 + SECP256K1 **EIP-712 / EIP-3009 `TransferWithAuthorization`** payload (`scheme: x402-eip3009-usdc`, `network: base-sepolia`, `chain_id: 84532`, `token_contract`, `payer_address`, `value_micro_usdc`, `nonce`, `eip712_digest`, `x_payment_signature`) via `rails.py`, verifiable offline with `rails.verify_x402_eip3009()`.
- **Stripe Issuing Live Adapter (`rails.py`):** Direct `httpx` client (`create_stripe_issuing_card`, `cancel_stripe_issuing_card`) enforcing `per_authorization` paise spending limits when `STRIPE_API_KEY` is configured.
- **`UPI_INTENT`:** Scoped `upi://pay?pa=<slug>@numen&pn=...&am=<exact>&cu=INR&tr=<card_id>` URI bound to `scope_hmac`.
- **Lifecycle:** Supports exact capture, tolerance capture (`tolerance_bps`), partial capture (`allow_partial=True`), explicit void (`POST /api/cards/{id}/void`), automatic expiry reaping (`POST /api/holds/reap`), and atomic partial/full refunds (`POST /api/cards/{id}/refund`).

### L5 — Double-Entry Ledger, 3-Way Reconciliation & Compliance (`ledger.py`, `firewall.py`)
- **Ring-Buffer Telemetry (`_Telemetry`):** Tracks the latest 1,000 evaluation latencies (`p50`, `p95`, `p99`), decision counts, block rate, and rail distribution (`GET /api/metrics`).
- **Hash-Chained Audit Log (`audit_events`):** Each event chains `SHA-256(prev_hash|trace_id|agent_id|event_type|decision|summary|created_at)` from a 64-zero genesis hash, verified by `GET /api/audit/verify-chain`.
- **Signed Compliance Proof (`GET /api/compliance/proof`):** Exports an Ed25519-signed snapshot of `vault`, `reconciliation`, `audit_chain`, `holds`, and `mandates_count` verifiable offline via `core.verify_mandate(..., check_expiry=False)`.

---

## 4. Double-Entry Accounting & 3-Way Reconciliation Invariants

All monetary flows post balanced integer-paise (`1 INR = 100 paise`) entries into `ledger_entries`:

| Event | Condition | DEBIT Account | CREDIT Account | Amount (paise) |
|---|---|---|---|---|
| **HOLD** (Mint) | Card minted | `vault_acme_01` | `hold:{card_id}` | `P` |
| **CAPTURE** (Exact) | `S == P` | `hold:{card_id}` | `merchant:{name}` | `P` |
| **CAPTURE** (Partial) | `S < P` | `hold:{card_id}`<br>`hold:{card_id}` | `merchant:{name}`<br>`vault_acme_01` | `S`<br>`P - S` |
| **CAPTURE** (Tolerance) | `S > P` | `hold:{card_id}`<br>`vault_acme_01` | `merchant:{name}`<br>`merchant:{name}` | `P`<br>`S - P` |
| **RELEASE** (Void) | Unused card voided | `hold:{card_id}` | `vault_acme_01` | `P` |
| **EXPIRE** (Auto-Reap) | 60s TTL elapsed | `hold:{card_id}` | `vault_acme_01` | `P` |
| **REFUND** | `R <= settled` | `merchant:{name}` | `vault_acme_01` | `R` |

`reconcile_vault_and_ledger()` verifies **three invariants simultaneously**:
1. **Double-Entry Balance:** `SUM(DEBIT) == SUM(CREDIT)`
2. **Vault Cash vs. Ledger Flow:** `initial_vault_paise + (SUM(CREDIT vault) - SUM(DEBIT vault)) == (vault.balance_paise - active_holds_paise)`
3. **Escrow Parity:** `SUM(CREDIT hold:*) - SUM(DEBIT hold:*) == SUM(card_holds.amount_paise WHERE status = 'HELD')`

---

## 5. SQLite Schema & Performance Model

`ledger.py` manages **15 tables** in SQLite WAL mode (`PRAGMA locking_mode=EXCLUSIVE; journal_mode=WAL; synchronous=NORMAL; temp_store=MEMORY; cache_size=-32000; mmap_size=134217728; wal_autocheckpoint=10000; foreign_keys=ON`):
- **State & Accounting:** `master_vault`, `agent_accounts`, `virtual_cards`, `card_holds`, `transactions`, `refunds`, `ledger_entries`
- **Security & Governance:** `mandates`, `passkey_challenges`, `agent_keys`, `signing_keys` (AES-256-GCM encrypted Ed25519 seeds), `policy_rules`, `spend_history`, `idempotency_keys`, `audit_events`

Sub-millisecond latency (`0.391 ms/eval` sync WAL, `0.288 ms/eval` batch group-commit, `21.5 µs` idempotent cache hits, `92,217 checks/s` on the 240-scenario firewall suite) is achieved through:
- **Shared Exclusive SQLite Pool (`_DBSlot`):** Single persistent connection + `RLock` per DB path, eliminating Win32 lock/unlock syscalls and cross-thread lock contention.
- **Authoritative RAM State Mirror (`_MemState`):** Caches vault/agent balances, pre-verified `IntentMandate`s, `last_audit_hash`, `policy_rules`, `idempotency` responses, and a 300s RAM velocity ring (`deque`)—giving 0-SELECT minting and automatic invalidation on external raw SQL writes via `conn.total_changes`.
- **Group-Commit Batching (`POST /api/spend/batch`):** Executes batches inside a single `BEGIN IMMEDIATE ... COMMIT` transaction via `ledger.batch_transaction()`.
- **Native C11 CPython Kernel (`_numen_native.c`):** Single-pass UTF-8 DOM/keyword/reason scanner, stack-allocated bounded Levenshtein, and C Luhn validation/completion (with automatic pure-Python fallback).
- **Zero-Syscall Entropy & Direct Rust-JSON HTTP:** 4KB buffered `os.urandom` pool (`fast_bytes`, `fast_id`), Pydantic `model_construct`, `@lru_cache` Ed25519 verification, and `async def` FastAPI routes returning `model_dump_json()` directly.

---

## 6. Threat Model & Mitigations

| Attack Vector | Defense Mechanism | Module |
|---|---|---|
| Hidden CSS / HTML-entity / NFKC / zero-width prompt injection | `normalize_text` + `AttriGuard` counterfactual drift + `CaMeL` isolation | `firewall.py` |
| Compromised DOM scraping / tampered page payload | `CAP_DOM_ATTESTATION` HMAC-SHA256 verification | `firewall.py` |
| Punycode (`xn--`) or homoglyph lookalike domain (`runp0d.io`) | `detect_lookalike_domain` (URL parse + punycode + homoglyph + Levenshtein) | `firewall.py` |
| ₹99 trial hiding ₹36,000/yr or ₹2,999/mo auto-renewal | `evaluate_fineprint` → `PASSKEY_REQUIRED` escalation | `firewall.py` |
| Agent infinite retry loop (same merchant & amount) | `3x/60s` velocity breaker + auto-pause (`RETRY_LOOP_DETECTED`) | `ledger.py`, `firewall.py` |
| Split-payment structuring / smurfing below single-tx cap | 300s sliding-window sum check + auto-pause (`STRUCTURING_DETECTED`) | `ledger.py`, `firewall.py` |
| Concurrent over-minting past daily limit or vault balance | `BEGIN IMMEDIATE` `mint_card_with_hold_atomic` + `card_holds` reservation | `ledger.py` |
| Double settlement / replay of settled PAN | Atomic CAS (`WHERE status = 'ACTIVE'`) + permanent `SHREDDED` status | `core.py`, `ledger.py` |
| Cross-agent `agent_id` spoofing | Per-agent SHA-256 API keys + `_enforce_auth` scope check (`403`) | `ledger.py`, `main.py` |
| Mandate, decision receipt, or audit log tampering | Ed25519 signatures + SHA-256 hash-chained `audit_events` | `core.py`, `ledger.py` |
