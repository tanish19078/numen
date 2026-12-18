"""Numen Python SDK: NumenClient, @guard_spend decorator, offline receipt verification & OpenAI/Anthropic tool export."""

from __future__ import annotations

import functools, inspect
from typing import Any, Callable

import httpx

from . import core


class NumenClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8000", api_key: str | None = None, timeout: float = 10.0, client: httpx.Client | None = None) -> None:
        self._owns_client = client is None
        headers = {"X-Agent-Key": api_key} if api_key else {}
        self._client = client or httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)
        self._api_key = api_key

    def _headers(self) -> dict[str, str]:
        return {"X-Agent-Key": self._api_key} if self._api_key else {}

    def close(self) -> None:
        if self._owns_client: self._client.close()

    def __enter__(self) -> NumenClient: return self
    def __exit__(self, *_: Any) -> None: self.close()

    def request_card(
        self, agent_id: str, merchant_name: str, merchant_domain: str, merchant_mcc: str, amount_inr: float,
        rail: str = "CARD_JIT", cart_items: list[str] | None = None, agent_reasoning: str = "",
        untrusted_dom_html: str = "", checkout_terms_text: str = "", idempotency_key: str | None = None,
        auto_idempotency: bool = False, verify_receipt: bool = True,
    ) -> dict[str, Any]:
        key = idempotency_key or (core.fast_id("idem") if auto_idempotency else None)
        payload = {
            "agent_id": agent_id, "merchant_name": merchant_name, "merchant_domain": merchant_domain,
            "merchant_mcc": merchant_mcc, "amount_inr": float(amount_inr), "rail": rail,
            "cart_items": cart_items or [], "agent_reasoning": agent_reasoning,
            "untrusted_dom_html": untrusted_dom_html, "checkout_terms_text": checkout_terms_text,
            "idempotency_key": key,
        }
        r = self._client.post("/api/spend/evaluate", json=payload, headers=self._headers())
        r.raise_for_status()
        data = r.json()
        if verify_receipt and not core.verify_decision_receipt(
            data["trace_id"], agent_id, data["decision"], merchant_domain, float(amount_inr),
            data.get("receipt_signature_b64") or "", data.get("receipt_pubkey_b64") or "",
        ):
            raise ValueError("Invalid Numen decision receipt signature")
        return data

    def batch_request_cards(self, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        r = self._client.post("/api/spend/batch", json=requests, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def charge_card(self, card_id: str, merchant_name: str, merchant_mcc: str, amount_inr: float, allow_partial: bool = False) -> dict[str, Any]:
        r = self._client.post(f"/api/cards/{card_id}/charge", json={"merchant_name": merchant_name, "merchant_mcc": merchant_mcc, "amount_inr": float(amount_inr), "allow_partial": allow_partial}, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def void_card(self, card_id: str) -> dict[str, Any]:
        r = self._client.post(f"/api/cards/{card_id}/void", headers=self._headers())
        r.raise_for_status()
        return r.json()

    def refund_card(self, card_id: str, amount_inr: float, reason: str = "merchant_refund") -> dict[str, Any]:
        r = self._client.post(f"/api/cards/{card_id}/refund", json={"amount_inr": float(amount_inr), "reason": reason}, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def reconcile(self) -> dict[str, Any]:
        r = self._client.get("/api/reconciliation", headers=self._headers())
        r.raise_for_status()
        return r.json()

    def metrics(self) -> dict[str, Any]:
        r = self._client.get("/api/metrics", headers=self._headers())
        r.raise_for_status()
        return r.json()

    def compliance_proof(self, card_id: str | None = None) -> dict[str, Any]:
        params = {"card_id": card_id} if card_id else {}
        r = self._client.get("/api/compliance/proof", params=params, headers=self._headers())
        r.raise_for_status()
        return r.json()


def guard_spend(
    client: NumenClient, agent_id: str, merchant_name: str, merchant_domain: str, merchant_mcc: str,
    amount_inr: float | Callable[..., float], rail: str = "CARD_JIT",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator enforcing Numen pre-authorization before executing any paid agent tool."""
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        accepts_eval = "numen_eval" in inspect.signature(fn).parameters
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            amt = float(amount_inr(*args, **kwargs)) if callable(amount_inr) else float(amount_inr)
            ev = client.request_card(agent_id, merchant_name, merchant_domain, merchant_mcc, amt, rail=rail)
            if ev["decision"] != "MINTED":
                raise PermissionError(f"Numen {ev['decision']}: {ev['summary']}")
            if accepts_eval: kwargs["numen_eval"] = ev
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def export_openai_tools() -> list[dict[str, Any]]:
    """Export Numen MCP tools as OpenAI/Anthropic function-calling tool definitions."""
    from .main import MCP_TOOLS
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}} for t in MCP_TOOLS]
