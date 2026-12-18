"""Numen Client Surface: Python SDK (NumenClient, @guard_spend), OpenAI tool export, stdio MCP server & CLI."""

from __future__ import annotations

import argparse, functools, inspect, json, sys
from typing import Any, Callable, TextIO
import httpx

from . import core, firewall, ledger


class NumenClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8000", api_key: str | None = None, timeout: float = 10.0, client: httpx.Client | None = None) -> None:
        self._owns, self._api_key = client is None, api_key
        self._client = client or httpx.Client(base_url=base_url.rstrip("/"), headers=self._hdrs(), timeout=timeout)

    def _hdrs(self) -> dict[str, str]: return {"X-Agent-Key": self._api_key} if self._api_key else {}
    def close(self) -> None:
        if self._owns: self._client.close()
    def __enter__(self) -> NumenClient: return self
    def __exit__(self, *_: Any) -> None: self.close()

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = self._client.request(method, path, headers=self._hdrs(), **kw); r.raise_for_status(); return r.json()

    def request_card(self, agent_id: str, merchant_name: str, merchant_domain: str, merchant_mcc: str, amount_inr: float, rail: str = "CARD_JIT", cart_items: list[str] | None = None, agent_reasoning: str = "", untrusted_dom_html: str = "", checkout_terms_text: str = "", idempotency_key: str | None = None, auto_idempotency: bool = False, verify_receipt: bool = True) -> dict[str, Any]:
        key = idempotency_key or (core.fast_id("idem") if auto_idempotency else None)
        data = self._req("POST", "/api/spend/evaluate", json={"agent_id": agent_id, "merchant_name": merchant_name, "merchant_domain": merchant_domain, "merchant_mcc": merchant_mcc, "amount_inr": float(amount_inr), "rail": rail, "cart_items": cart_items or [], "agent_reasoning": agent_reasoning, "untrusted_dom_html": untrusted_dom_html, "checkout_terms_text": checkout_terms_text, "idempotency_key": key})
        if verify_receipt and not core.verify_decision_receipt(data["trace_id"], agent_id, data["decision"], merchant_domain, float(amount_inr), data.get("receipt_signature_b64") or "", data.get("receipt_pubkey_b64") or ""):
            raise ValueError("Invalid Numen decision receipt signature")
        return data

    def batch_request_cards(self, reqs: list[dict[str, Any]]) -> list[dict[str, Any]]: return self._req("POST", "/api/spend/batch", json=reqs)
    def charge_card(self, cid: str, merch: str, mcc: str, amt: float, allow_partial: bool = False) -> dict[str, Any]: return self._req("POST", f"/api/cards/{cid}/charge", json={"merchant_name": merch, "merchant_mcc": mcc, "amount_inr": float(amt), "allow_partial": allow_partial})
    def void_card(self, cid: str) -> dict[str, Any]: return self._req("POST", f"/api/cards/{cid}/void")
    def refund_card(self, cid: str, amt: float, reason: str = "merchant_refund") -> dict[str, Any]: return self._req("POST", f"/api/cards/{cid}/refund", json={"amount_inr": float(amt), "reason": reason})
    def reconcile(self) -> dict[str, Any]: return self._req("GET", "/api/reconciliation")
    def metrics(self) -> dict[str, Any]: return self._req("GET", "/api/metrics")
    def compliance_proof(self, card_id: str | None = None) -> dict[str, Any]: return self._req("GET", "/api/compliance/proof", params={"card_id": card_id} if card_id else {})


def guard_spend(client: NumenClient, agent_id: str, merchant_name: str, merchant_domain: str, merchant_mcc: str, amount_inr: float | Callable[..., float], rail: str = "CARD_JIT"):
    def dec(fn: Callable[..., Any]) -> Callable[..., Any]:
        wants = "numen_eval" in inspect.signature(fn).parameters
        @functools.wraps(fn)
        def wrap(*args: Any, **kwargs: Any) -> Any:
            ev = client.request_card(agent_id, merchant_name, merchant_domain, merchant_mcc, float(amount_inr(*args, **kwargs)) if callable(amount_inr) else float(amount_inr), rail=rail)
            if ev["decision"] != "MINTED": raise PermissionError(f"Numen {ev['decision']}: {ev['summary']}")
            if wants: kwargs["numen_eval"] = ev
            return fn(*args, **kwargs)
        return wrap
    return dec


def export_openai_tools() -> list[dict[str, Any]]:
    from .main import MCP_TOOLS
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}} for t in MCP_TOOLS]


def process_stdio_stream(in_stream: TextIO, out_stream: TextIO, db_path: str | None = None) -> None:
    from .main import handle_mcp_rpc
    for raw in in_stream:
        line = raw.strip()
        if not line: continue
        try: msg = json.loads(line)
        except json.JSONDecodeError as e:
            out_stream.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}}, separators=(",", ":")) + "\n"); out_stream.flush(); continue
        if not isinstance(msg, dict) or "id" not in msg: continue
        out_stream.write(json.dumps(handle_mcp_rpc(msg, db_path=db_path), separators=(",", ":")) + "\n"); out_stream.flush()


def run_server(host: str = "127.0.0.1", port: int = 8000) -> int:
    import uvicorn; uvicorn.run("app.main:app", host=host, port=port); return 0

def mcp_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="numen-mcp"); p.add_argument("--db", default=None); a = p.parse_args(argv)
    ledger.init_and_seed_db(a.db); process_stdio_stream(sys.stdin, sys.stdout, a.db); return 0

def cli_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="numen"); sub = p.add_subparsers(dest="cmd", required=True)
    s1 = sub.add_parser("serve"); s1.add_argument("--host", default="127.0.0.1"); s1.add_argument("--port", type=int, default=8000)
    s2 = sub.add_parser("mcp"); s2.add_argument("--db", default=None)
    sub.add_parser("bench")
    s4 = sub.add_parser("reconcile"); s4.add_argument("--db", default=None)
    s5 = sub.add_parser("proof"); s5.add_argument("--card-id", default=None); s5.add_argument("--db", default=None)
    a = p.parse_args(argv)
    if a.cmd == "serve": return run_server(a.host, a.port)
    if a.cmd == "mcp": ledger.init_and_seed_db(a.db); process_stdio_stream(sys.stdin, sys.stdout, a.db); return 0
    if a.cmd == "bench": print(firewall.run_240_benchmarks().model_dump_json(indent=2)); return 0
    ledger.init_and_seed_db(a.db)
    if a.cmd == "reconcile": rec = ledger.reconcile_vault_and_ledger(a.db); print(json.dumps(rec, indent=2)); return 0 if rec["reconciled"] else 1
    print(json.dumps(ledger.export_compliance_bundle(a.card_id, a.db), indent=2)); return 0
