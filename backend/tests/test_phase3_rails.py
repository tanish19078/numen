"""Phase 3 tests: Exact Ethereum Keccak-256, EVM EIP-712/EIP-3009 x402 USDC & Stripe Issuing HTTP adapter."""

from __future__ import annotations

import httpx

from app import rails


def test_keccak256_ethereum_vectors():
    assert rails.keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert rails.keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"


def test_x402_eip3009_sign_verify_and_tamper():
    p = rails.sign_x402_eip3009("vc_test1", "runpod.io", 840.0, "2027-01-01T00:00:00+00:00")
    assert p["scheme"] == "x402-eip3009-usdc" and p["chain_id"] == 84532 and p["usdc_amount"] == 10.0 and p["value_micro_usdc"] == 10_000_000
    assert p["payer_address"].startswith("0x") and len(p["payer_address"]) == 42
    assert rails.verify_x402_eip3009(p) is True
    assert rails.verify_x402_eip3009({**p, "value_micro_usdc": 10_000_001}) is False
    assert rails.verify_x402_eip3009({**p, "nonce": "0x" + "00" * 32}) is False


def test_stripe_issuing_live_adapter_create_and_cancel():
    captured: list[tuple[str, str, bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((req.method, str(req.url), req.content))
        if req.url.path.endswith("/issuing/cards"):
            return httpx.Response(200, json={"id": "ic_live_001", "status": "active", "last4": "4242"})
        return httpx.Response(200, json={"id": "ic_live_001", "status": "canceled"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        created = rails.create_stripe_issuing_card("sk_test_123", "ich_001", "vc_abc", 3400.0, http_client=mock_client)
        assert created["id"] == "ic_live_001"
        canceled = rails.cancel_stripe_issuing_card("sk_test_123", "ic_live_001", http_client=mock_client)
        assert canceled["status"] == "canceled"

    assert len(captured) == 2
    assert b"%5Bamount%5D=340000" in captured[0][2] and b"metadata%5Bnumen_card_id%5D=vc_abc" in captured[0][2]
    assert b"status=canceled" in captured[1][2]
