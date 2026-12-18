"""Unified FastAPI Entrypoint for Numen: REST, SSE, MCP JSON-RPC 2.0, A2A JSON-RPC 2.0 & Stripe JIT."""

from __future__ import annotations

import asyncio, hmac, json, time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import TypeAdapter, ValidationError

from . import core, firewall, ledger
from .core import CartMandate, CreateIntentMandateRequest, IssueApiKeyRequest, MerchantChargeRequest, MerchantChargeResponse, PasskeyResolveRequest, PaymentMandate, PolicyRule, RefundRequest, RefundResponse, SpendRequest, VoidCardResponse

_BATCH_ADAPTER = TypeAdapter(list[SpendRequest])

MCP_TOOLS = [
    {"name": "request_scoped_card", "description": "Evaluate causal intent and mint 60s exact-rupee Visa PAN.", "inputSchema": {"type": "object", "properties": {"agent_id": {"type": "string"}, "merchant_name": {"type": "string"}, "merchant_domain": {"type": "string"}, "merchant_mcc": {"type": "string"}, "amount_inr": {"type": "number"}}, "required": ["agent_id", "merchant_name", "merchant_domain", "merchant_mcc", "amount_inr"]}},
    {"name": "get_agent_allowance", "description": "Fetch live allowance, active holds, status, MCC allowlist & IntentMandate.", "inputSchema": {"type": "object", "properties": {"agent_id": {"type": "string"}}, "required": ["agent_id"]}},
    {"name": "settle_ephemeral_card", "description": "Validate merchant/MCC/exact amount and atomically settle + shred PAN.", "inputSchema": {"type": "object", "properties": {"card_id": {"type": "string"}, "merchant_name": {"type": "string"}, "merchant_mcc": {"type": "string"}, "amount_inr": {"type": "number"}}, "required": ["card_id", "merchant_name", "merchant_mcc", "amount_inr"]}},
    {"name": "void_ephemeral_card", "description": "Void an unused ephemeral card and atomically release its hold.", "inputSchema": {"type": "object", "properties": {"card_id": {"type": "string"}}, "required": ["card_id"]}},
]


@asynccontextmanager
async def lifespan(_: FastAPI):
    ledger.init_and_seed_db(); yield

app = FastAPI(title="Numen — Layer-2 Agentic Spend Control & AP2 Backend", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


def _settle_and_record(card_id: str, merchant_name: str, merchant_mcc: str, amount_inr: float, db_path: str | None = None, tolerance_bps: int = 0, allow_partial: bool = False) -> tuple[bool, str, str, str, float, str]:
    card = ledger.get_virtual_card(card_id, db_path)
    if not card: raise ValueError(f"Virtual card '{card_id}' not found")
    ok, code, msg, updated = core.validate_and_settle_charge(card, merchant_name, merchant_mcc, amount_inr, tolerance_bps=tolerance_bps, allow_partial=allow_partial)
    if ok:
        settled_ok, cas_code, vault = ledger.settle_card_atomic(updated, amount_inr, db_path)
        if not settled_ok or vault is None: ok, code, msg, bal = False, cas_code, "Concurrent settlement conflict or insufficient vault funds.", ledger.get_vault(db_path).balance_inr
        else: bal = vault.balance_inr
    else: bal = ledger.get_vault(db_path).balance_inr
    return ok, code, msg, (updated.status if ok or code in ("CARD_EXPIRED", "CARD_SHREDDED") else card.status), bal, card.agent_id


class _RateLimiter:
    def __init__(self) -> None: self._hits: dict[str, deque[float]] = {}
    def check(self, key: str, limit_rpm: int) -> bool:
        if limit_rpm <= 0: return True
        now = time.time(); cut = now - 60.0
        q = self._hits.setdefault(key, deque())
        while q and q[0] < cut: q.popleft()
        if len(q) >= limit_rpm: return False
        q.append(now)
        return True
    def reset(self) -> None: self._hits.clear()

_RATE_LIMITER = _RateLimiter()

def _enforce_auth(request: Request, target_agent_id: str | None = None, require_admin: bool = False) -> None:
    s = core.get_settings()
    raw = request.headers.get("x-agent-key", "").strip()
    if not raw and request.headers.get("authorization", "").lower().startswith("bearer "):
        raw = request.headers["authorization"][7:].strip()
    rl_key = raw[:12] if raw else (request.client.host if request.client else "local")
    if s.rate_limit_rpm > 0 and not _RATE_LIMITER.check(rl_key, s.rate_limit_rpm):
        raise HTTPException(429, "Rate limit exceeded")
    if not raw and not s.require_auth: return
    if raw and s.admin_api_key and hmac.compare_digest(raw, s.admin_api_key):
        rec = {"agent_id": "admin"}
    else:
        rec = ledger.verify_agent_api_key(raw)
    if not rec: raise HTTPException(401, "Invalid or missing agent API key")
    if require_admin and rec["agent_id"] != "admin":
        raise HTTPException(403, "Admin privileges required")
    if rec["agent_id"] != "admin" and target_agent_id and rec["agent_id"] != target_agent_id:
        raise HTTPException(403, f"API key scoped to '{rec['agent_id']}' cannot act as '{target_agent_id}'")

@app.get("/")
def api_root() -> dict[str, Any]:
    return {"service": "Numen — Layer-2 Agentic Spend Control & AP2 Backend", "version": "1.0.0", "docs": "/docs", "endpoints": {"a2a_card": "/.well-known/agent.json", "a2a_rpc": "/a2a", "mcp_rpc": "/mcp", "health": "/api/health", "evaluate": "/api/spend/evaluate", "batch_evaluate": "/api/spend/batch", "void_card": "/api/cards/{card_id}/void", "refund_card": "/api/cards/{card_id}/refund", "holds": "/api/holds", "reap_holds": "/api/holds/reap", "policies": "/api/policies", "auth_keys": "/api/auth/keys", "signing_keys": "/api/keys", "rotate_key": "/api/keys/rotate", "reconciliation": "/api/reconciliation", "metrics": "/api/metrics", "prometheus_metrics": "/metrics", "compliance_proof": "/api/compliance/proof", "stripe_jit_webhook": "/api/webhooks/stripe-issuing", "ledger_entries": "/api/ledger/entries", "audit_verify_chain": "/api/audit/verify-chain"}}

@app.get("/.well-known/agent.json")
def agent_card() -> dict[str, Any]:
    return {"name": "Numen", "version": "1.0.0", "description": "AP2-native agentic neobank and pre-spend causal firewall.", "architecture": "3-Cluster Agentic Quorum (Edge -> Verification Quorum -> Zero-LLM Custody)", "protocols": ["A2A/0.2", "MCP/2025-03-26", "AP2/Ed25519"], "clusters": [{"id": "edge_commerce_cluster"}, {"id": "verification_quorum_cluster"}, {"id": "deterministic_custody_cluster"}], "endpoints": {"a2a": "/a2a", "mcp": "/mcp", "evaluate": "/api/spend/evaluate", "charge": "/api/cards/{card_id}/charge", "stripe_jit_webhook": "/api/webhooks/stripe-issuing", "stream": "/api/stream", "health": "/api/health"}, "skills": [{"id": t["name"], "name": t["name"], "description": t["description"]} for t in MCP_TOOLS]}

@app.get("/api/health")
def health() -> dict[str, Any]:
    s = core.get_settings()
    return {"status": "ok", "service": "numen-ap2-neobank", "gemini_mode": "live_gemini" if s.gemini_api_key else "deterministic_offline", "flash_model": s.gemini_flash_model, "pro_model": s.gemini_pro_model, "card_ttl_seconds": s.card_ttl_seconds, "drift_threshold": s.drift_threshold}

@app.get("/api/state")
def get_state() -> dict[str, Any]:
    return {"vault": ledger.get_vault().model_dump(), "agents": [a.model_dump() for a in ledger.list_agents()], "mandates": ledger.list_mandates(), "cards": [c.model_dump() for c in ledger.list_virtual_cards()], "holds": [h.model_dump() for h in ledger.list_holds()], "passkeys": [p.model_dump() for p in ledger.list_passkeys()], "audit_events": [e.model_dump() for e in ledger.list_audit_events()]}

@app.post("/api/reset")
def reset_state(request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    ledger.reset_demo_state(); return get_state()

@app.get("/api/scenarios")
def list_scenarios() -> dict[str, Any]: return {"scenarios": firewall.DEMO_SCENARIOS}

@app.post("/api/agents/{agent_id}/toggle-status")
def toggle_agent(agent_id: str, request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    ag = ledger.get_agent(agent_id)
    if not ag: raise HTTPException(404, f"Agent '{agent_id}' not found")
    return {"agent": ledger.set_agent_status(agent_id, "PAUSED" if ag.status == "ACTIVE" else "ACTIVE").model_dump()}

@app.post("/api/mandates")
def create_mandate(req: CreateIntentMandateRequest, request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    if not ledger.get_agent(req.agent_id): raise HTTPException(404, f"Agent '{req.agent_id}' not found")
    m = core.create_intent_mandate(req.agent_id, req.natural_language_intent, req.max_daily_inr, req.max_single_tx_inr, req.allowed_mccs, req.prohibited_keywords, req.allow_recurring)
    ledger.update_agent_intent_mandate(m)
    return {"mandate": m.model_dump()}

@app.post("/api/mandates/{mandate_id}/verify-tamper")
def verify_tamper(mandate_id: str) -> dict[str, Any]:
    m = ledger.get_intent_mandate(mandate_id)
    if not m: raise HTTPException(404, f"IntentMandate '{mandate_id}' not found")
    return {"mandate_id": mandate_id, "original_valid": core.verify_mandate(m.model_dump(), m.signature_b64, m.public_key_b64), "tampered_valid": core.verify_mandate(m.model_copy(update={"max_daily_inr": m.max_daily_inr + 1.0}).model_dump(), m.signature_b64, m.public_key_b64), "canonical_hash": m.canonical_hash, "algorithm": "Ed25519 + SHA-256"}

@app.post("/api/mandates/verify-chain/{payment_mandate_id}")
def verify_chain(payment_mandate_id: str) -> dict[str, Any]:
    pm = ledger.get_mandate_obj(payment_mandate_id, "PAYMENT", PaymentMandate)
    if not pm: raise HTTPException(404, "PaymentMandate not found")
    cm, im = ledger.get_mandate_obj(pm.cart_id, "CART", CartMandate), ledger.get_intent_mandate(pm.intent_mandate_id)
    if not cm or not im: raise HTTPException(404, "Incomplete AP2 chain")
    ok, errs = core.verify_ap2_chain(im, cm, pm)
    return {"valid": ok, "errors": errs, "intent_mandate_id": im.mandate_id, "cart_id": cm.cart_id, "payment_mandate_id": pm.payment_mandate_id, "signer_key_id": core.get_default_signer().key_id()}

@app.post("/api/auth/keys")
def issue_key(req: IssueApiKeyRequest, request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    if req.agent_id != "admin" and not ledger.get_agent(req.agent_id): raise HTTPException(404, f"Agent '{req.agent_id}' not found")
    return ledger.issue_agent_api_key(req.agent_id, req.label)

@app.get("/api/keys")
def get_keys() -> dict[str, Any]: return {"keys": core.list_signing_keys()}

@app.post("/api/keys/rotate")
def rotate_key(request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    res = core.rotate_signing_key()
    kid, enc, pub = core.export_active_key_record()
    ledger.save_signing_key(kid, enc, pub, active=True)
    return res

@app.post("/api/policies")
def upsert_policy(rule: PolicyRule, request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    return {"rule": ledger.save_policy_rule(rule).model_dump()}

@app.get("/api/policies")
def get_policies(agent_id: str | None = None) -> dict[str, Any]: return {"rules": [r.model_dump() for r in ledger.list_policy_rules(agent_id)]}

@app.delete("/api/policies/{rule_id}")
def remove_policy(rule_id: str, request: Request) -> dict[str, Any]:
    _enforce_auth(request, require_admin=True)
    if not ledger.delete_policy_rule(rule_id): raise HTTPException(404, f"Policy '{rule_id}' not found")
    return {"deleted": True, "rule_id": rule_id}

@app.post("/api/spend/evaluate")
async def evaluate_spend(request: Request) -> Response:
    try: req = SpendRequest.model_validate_json(await request.body())
    except ValidationError as e: raise HTTPException(422, e.errors()) from e
    _enforce_auth(request, req.agent_id)
    try: return Response(content=firewall.evaluate_spend_request(req).model_dump_json(), media_type="application/json")
    except ValueError as e: raise HTTPException(400, str(e)) from e

@app.post("/api/spend/batch")
async def batch_evaluate_spend(request: Request) -> Response:
    try: reqs = _BATCH_ADAPTER.validate_json(await request.body())
    except ValidationError as e: raise HTTPException(422, e.errors()) from e
    if len(reqs) > core.get_settings().max_batch_size:
        raise HTTPException(400, f"Batch exceeds max size ({core.get_settings().max_batch_size})")
    for aid in {r.agent_id for r in reqs}: _enforce_auth(request, aid)
    try: res = firewall.batch_evaluate_spend_requests(reqs)
    except ValueError as e: raise HTTPException(400, str(e)) from e
    return Response(content="[" + ",".join(e.model_dump_json() for e in res) + "]", media_type="application/json")

@app.post("/api/cards/{card_id}/charge", response_model=MerchantChargeResponse)
async def charge_card(card_id: str, request: Request) -> Response:
    try: req = MerchantChargeRequest.model_validate_json(await request.body())
    except ValidationError as e: raise HTTPException(422, e.errors()) from e
    try: ok, code, msg, status, bal, aid = _settle_and_record(card_id, req.merchant_name, req.merchant_mcc, req.amount_inr, allow_partial=req.allow_partial)
    except ValueError as e: raise HTTPException(404, str(e)) from e
    ledger.record_audit_event(f"charge_{card_id}", aid, "MERCHANT_CHARGE", "SETTLED" if ok else "DECLINED", f"[{code}] {msg}")
    return Response(content=MerchantChargeResponse.model_construct(approved=ok, reason_code=code, message=msg, card_status=status, vault_balance_inr=bal).model_dump_json(), media_type="application/json")

@app.post("/api/cards/{card_id}/refund", response_model=RefundResponse)
async def refund_card(card_id: str, request: Request) -> Response:
    try: req = RefundRequest.model_validate_json(await request.body())
    except ValidationError as e: raise HTTPException(422, e.errors()) from e
    try: ok, rid, ref_amt, tot_ref, bal, msg, aid = ledger.refund_settled_card_atomic(card_id, req.amount_inr, req.reason)
    except ValueError as e: raise HTTPException(404, str(e)) from e
    if ok: ledger.record_audit_event(f"refund_{card_id}", aid, "MERCHANT_REFUND", "REFUNDED", msg)
    return Response(content=RefundResponse.model_construct(refunded=ok, refund_id=rid, card_id=card_id, refunded_inr=ref_amt, total_refunded_inr=tot_ref, vault_balance_inr=bal, message=msg).model_dump_json(), media_type="application/json")

@app.post("/api/cards/{card_id}/void", response_model=VoidCardResponse)
async def void_card(card_id: str, request: Request) -> Response:
    _enforce_auth(request)
    try: voided, status, rel, v_res, msg, aid = ledger.void_card_hold_atomic(card_id)
    except ValueError as e: raise HTTPException(404, str(e)) from e
    if voided: ledger.record_audit_event(f"void_{card_id}", aid, "HOLD_VOIDED", "VOIDED", msg)
    return Response(content=VoidCardResponse.model_construct(voided=voided, card_id=card_id, card_status=status, released_inr=rel, vault_reserved_inr=v_res, message=msg).model_dump_json(), media_type="application/json")

@app.get("/api/holds")
async def get_holds(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    return {"holds": [h.model_dump() for h in ledger.list_holds(limit, status)], "vault_reserved_inr": ledger.get_vault().reserved_inr}

@app.post("/api/holds/reap")
async def reap_holds() -> dict[str, Any]: return ledger.reap_expired_holds()

@app.post("/api/passkeys/{challenge_id}/resolve")
def resolve_passkey(challenge_id: str, req: PasskeyResolveRequest) -> dict[str, Any]:
    ch = ledger.get_passkey_challenge(challenge_id)
    if not ch or ch.status != "PENDING": raise HTTPException(400 if ch else 404, "Invalid or already resolved PasskeyChallenge")
    if ch.expires_at and datetime.now(timezone.utc) > datetime.fromisoformat(ch.expires_at): raise HTTPException(400, "PasskeyChallenge expired")
    if req.approver_signature_b64 is not None or core.get_settings().require_auth:
        if not core.verify_passkey_approval(challenge_id, req.action, req.approver_signature_b64 or "", req.approver_pubkey_b64 or ""):
            raise HTTPException(401, "Invalid passkey approval signature")
    nxt = ch.model_copy(update={"status": "DENIED" if req.action == "deny" else "APPROVED", "resolved_at": datetime.now(timezone.utc).isoformat(), "approver_pubkey_b64": req.approver_pubkey_b64, "approver_signature_b64": req.approver_signature_b64})
    ledger.save_passkey_challenge(nxt)
    return {"challenge": nxt.model_dump(), "evaluation": None if req.action == "deny" else firewall.mint_after_passkey_approval(nxt).model_dump()}

@app.post("/api/benchmarks/run")
async def run_benchmarks() -> Response: return Response(content=firewall.run_240_benchmarks().model_dump_json(), media_type="application/json")

@app.get("/api/ledger/entries")
async def get_ledger(limit: int = 100) -> dict[str, Any]: return ledger.list_ledger_entries(limit)

@app.get("/api/audit/verify-chain")
async def verify_audit() -> dict[str, Any]: return ledger.verify_audit_log_chain()

@app.get("/api/reconciliation")
async def get_reconciliation() -> dict[str, Any]: return ledger.reconcile_vault_and_ledger()

@app.get("/api/metrics")
async def get_metrics() -> dict[str, Any]: return firewall.get_telemetry_snapshot()

@app.get("/metrics")
async def prometheus_metrics() -> Response:
    m, r, v = firewall.get_telemetry_snapshot(), ledger.reconcile_vault_and_ledger(), ledger.get_vault()
    lines = [
        "# TYPE numen_evaluations_total counter",
        *(f'numen_evaluations_total{{decision="{k}"}} {val}' for k, val in m["decisions"].items()),
        "# TYPE numen_rail_requests_total counter",
        *(f'numen_rail_requests_total{{rail="{k}"}} {val}' for k, val in m["rails"].items()),
        "# TYPE numen_eval_latency_ms gauge",
        f'numen_eval_latency_ms{{quantile="0.5"}} {m["p50_latency_ms"]}',
        f'numen_eval_latency_ms{{quantile="0.95"}} {m["p95_latency_ms"]}',
        f'numen_eval_latency_ms{{quantile="0.99"}} {m["p99_latency_ms"]}',
        f'numen_vault_balance_paise {int(round(v.balance_inr * 100))}',
        f'numen_vault_reserved_paise {int(round(v.reserved_inr * 100))}',
        f'numen_vault_variance_paise {r["vault_variance_paise"]}',
        f'numen_reconciled {1 if r["reconciled"] else 0}',
    ]
    return Response(content="\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")

@app.get("/api/compliance/proof")
async def get_compliance_proof(card_id: str | None = None) -> dict[str, Any]: return ledger.export_compliance_bundle(card_id)

@app.post("/api/webhooks/stripe-issuing")
async def stripe_jit_webhook(request: Request):
    raw = await request.body()
    if not core.verify_stripe_signature(raw, request.headers.get("stripe-signature", ""), core.get_settings().stripe_webhook_secret):
        return JSONResponse(status_code=401, content={"error": "Invalid Stripe-Signature HMAC"})
    obj = (json.loads(raw.decode("utf-8")).get("data") or {}).get("object") or {}
    meta, merch = (obj.get("card") or {}).get("metadata") or {}, obj.get("merchant_data") or {}
    cid, tol = meta.get("numen_card_id") or obj.get("card_id", ""), int(meta.get("tolerance_bps", 0))
    try:
        card = ledger.get_virtual_card(cid)
        ok, code, msg, status, _, aid = _settle_and_record(cid, merch.get("name", card.merchant_name), merch.get("category", card.merchant_mcc), round(float(obj.get("amount", 0)) / 100.0, 2), tolerance_bps=tol)
        ledger.record_audit_event(f"stripe_jit_{cid}", aid, "STRIPE_JIT_WEBHOOK", "APPROVED" if ok else "DECLINED", f"[{code}] {msg}")
        return JSONResponse(status_code=200, content={"approved": ok, "metadata": {"reason_code": code, "card_status": status, "message": msg}})
    except (AttributeError, ValueError):
        return JSONResponse(status_code=200, content={"approved": False, "metadata": {"reason_code": "UNKNOWN_CARD"}})

@app.get("/api/stream")
async def sse_stream(request: Request):
    q = firewall.broadcaster.subscribe()
    async def gen():
        try:
            yield f"data: {json.dumps({'type': 'connected'})}\n\n"
            while not await request.is_disconnected():
                try: yield f"data: {json.dumps(await asyncio.wait_for(q.get(), 15.0))}\n\n"
                except asyncio.TimeoutError: yield ": keepalive\n\n"
        finally: firewall.broadcaster.unsubscribe(q)
    return StreamingResponse(gen(), media_type="text/event-stream")


def handle_mcp_rpc(payload: dict[str, Any], db_path: str | None = None) -> dict[str, Any]:
    rid, m, args = payload.get("id"), payload.get("method"), (payload.get("params") or {}).get("arguments") or {}
    if m == "initialize": return {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-03-26", "serverInfo": {"name": "numen-ap2-mcp", "version": "1.0.0"}, "capabilities": {"tools": {}}}}
    if m == "tools/list": return {"jsonrpc": "2.0", "id": rid, "result": {"tools": MCP_TOOLS}}
    if m != "tools/call": return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method '{m}' not supported"}}
    tool = (payload.get("params") or {}).get("name")
    try:
        if tool == "request_scoped_card":
            ev = firewall.evaluate_spend_request(SpendRequest(**args), db_path=db_path)
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": ev.decision == "BLOCKED", "content": [{"type": "text", "text": ev.summary}], "structuredContent": ev.model_dump()}}
        if tool == "get_agent_allowance":
            ag = ledger.get_agent(args.get("agent_id", ""), db_path)
            if not ag: raise ValueError("Unknown agent_id")
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": False, "structuredContent": {"agent": ag.model_dump(), "reserved_inr": ag.reserved_inr, "remaining_daily_inr": round(max(0.0, ag.daily_limit_inr - ag.spent_today_inr - ag.reserved_inr), 2)}}}
        if tool == "settle_ephemeral_card":
            ok, code, msg, status, bal, _ = _settle_and_record(args["card_id"], args["merchant_name"], args["merchant_mcc"], float(args["amount_inr"]), db_path=db_path)
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": not ok, "content": [{"type": "text", "text": msg}], "structuredContent": {"approved": ok, "reason_code": code, "card_status": status, "vault_balance_inr": bal}}}
        if tool == "void_ephemeral_card":
            voided, status, rel, v_res, msg, _ = ledger.void_card_hold_atomic(args["card_id"], db_path=db_path)
            return {"jsonrpc": "2.0", "id": rid, "result": {"isError": not voided, "content": [{"type": "text", "text": msg}], "structuredContent": {"voided": voided, "card_status": status, "released_inr": rel, "vault_reserved_inr": v_res}}}
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown tool '{tool}'"}}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": str(e)}}

@app.post("/mcp")
async def mcp_endpoint(request: Request): return JSONResponse(content=handle_mcp_rpc(await request.json()))

@app.post("/a2a")
async def a2a_endpoint(request: Request):
    body = await request.json()
    rid, params = body.get("id"), body.get("params") or {}
    if body.get("method") != "tasks/send": return JSONResponse(content={"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Expected 'tasks/send'"}})
    tid = params.get("id") or f"task_{int(datetime.now(timezone.utc).timestamp())}"
    data = next((p["data"] for p in ((params.get("message") or {}).get("parts") or []) if isinstance(p, dict) and p.get("type") == "data"), {})
    if data.get("action") == "negotiate_and_pay":
        aid = data.get("agent_id", "agent-devops")
        ag = ledger.get_agent(aid)
        mandate = ledger.get_intent_mandate(ag.intent_mandate_id) if ag else None
        if not mandate: return JSONResponse(content={"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown agent"}})
        rejected, selected = [], None
        for q in sorted(data.get("vendor_quotes") or [], key=lambda x: float(x.get("amount_inr", 1e18))):
            req = SpendRequest(agent_id=aid, **q)
            cm, at, fp = firewall.evaluate_camel(mandate, req), firewall.evaluate_attriguard(mandate, req), firewall.evaluate_fineprint(mandate, req)
            rsn = ([f"SPOOFED_DOMAIN ({fp.spoofed_domain_of})"] if fp.spoofed_domain_of else []) + ([f"CAUSAL_DRIFT ({at.drift_score})"] if at.drift_score >= 0.25 else []) + cm.violations + ([f"TRAP ({fp.hidden_annual_inr})"] if fp.has_trap and not fp.spoofed_domain_of else [])
            if rsn: rejected.append({"merchant_name": q.get("merchant_name"), "merchant_domain": q.get("merchant_domain"), "amount_inr": q.get("amount_inr"), "rejection_reasons": rsn})
            else: selected = q; break
        if not selected: return JSONResponse(content={"jsonrpc": "2.0", "id": rid, "result": {"id": tid, "status": {"state": "failed"}, "artifacts": [{"name": "a2a_rejected", "parts": [{"type": "data", "data": {"selected_quote": None, "rejected_quotes": rejected, "evaluation": None}}]}]}})
        ev = firewall.evaluate_spend_request(SpendRequest(agent_id=aid, **selected))
        return JSONResponse(content={"jsonrpc": "2.0", "id": rid, "result": {"id": tid, "status": {"state": {"MINTED": "completed", "PASSKEY_REQUIRED": "input-required"}.get(ev.decision, "failed")}, "artifacts": [{"name": "a2a_arbitrage", "parts": [{"type": "data", "data": {"selected_quote": selected, "rejected_quotes": rejected, "evaluation": ev.model_dump()}}]}]}})
    ev = firewall.evaluate_spend_request(SpendRequest(**data))
    return JSONResponse(content={"jsonrpc": "2.0", "id": rid, "result": {"id": tid, "status": {"state": {"MINTED": "completed", "PASSKEY_REQUIRED": "input-required"}.get(ev.decision, "failed")}, "artifacts": [{"name": "a2a_spend", "parts": [{"type": "data", "data": ev.model_dump()}]}]}})
