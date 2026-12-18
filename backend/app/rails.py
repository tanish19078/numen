"""Live Payment Rail Adapters: Exact EVM Keccak-256 + EIP-712/EIP-3009 x402 USDC & Stripe Issuing HTTP API."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

BASE_SEPOLIA_CHAIN_ID = 84532
BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
_MASK64 = (1 << 64) - 1
_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)
_ROT = (
    (0, 36, 3, 41, 18), (1, 44, 10, 45, 2), (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56), (27, 20, 39, 8, 14),
)


def _rol64(x: int, n: int) -> int:
    return ((x << n) | (x >> (64 - n))) & _MASK64 if n else x


def _keccak_f1600(st: list[int]) -> None:
    for rc in _RC:
        c = [st[x] ^ st[x + 5] ^ st[x + 10] ^ st[x + 15] ^ st[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol64(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5): st[x + 5 * y] ^= d[x]
        b = [0] * 25
        for x in range(5):
            for y in range(5): b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol64(st[x + 5 * y], _ROT[x][y])
        for x in range(5):
            for y in range(5): st[x + 5 * y] = b[x + 5 * y] ^ ((~b[((x + 1) % 5) + 5 * y] & _MASK64) & b[((x + 2) % 5) + 5 * y])
        st[0] ^= rc


def keccak256(data: bytes) -> bytes:
    """Exact Ethereum Keccak-256 (0x01 domain padding, rate=136 bytes)."""
    rate = 136
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != rate - 1: padded.append(0x00)
    padded.append(0x80)
    st = [0] * 25
    for off in range(0, len(padded), rate):
        for i in range(17):
            st[i] ^= int.from_bytes(padded[off + i * 8:off + (i + 1) * 8], "little")
        _keccak_f1600(st)
    return b"".join(st[i].to_bytes(8, "little") for i in range(4))


def _pad32_int(v: int) -> bytes: return int(v).to_bytes(32, "big")
def _pad32_addr(addr: str) -> bytes: return bytes.fromhex(addr.lower().removeprefix("0x").rjust(64, "0"))

_EIP712_DOMAIN_TYPEHASH = keccak256(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
_EIP3009_TYPEHASH = keccak256(b"TransferWithAuthorization(address from,address to,uint256 value,uint256 validAfter,uint256 validBefore,bytes32 nonce)")
_DOMAIN_SEPARATOR = keccak256(
    _EIP712_DOMAIN_TYPEHASH + keccak256(b"USD Coin") + keccak256(b"2")
    + _pad32_int(BASE_SEPOLIA_CHAIN_ID) + _pad32_addr(BASE_SEPOLIA_USDC)
)


@lru_cache(maxsize=8)
def _evm_signer(priv_hex: str = "") -> tuple[ec.EllipticCurvePrivateKey, str, str]:
    seed = bytes.fromhex(priv_hex.removeprefix("0x")) if priv_hex else hashlib.sha256(b"numen-evm-x402-secp256k1-dev-v1").digest()
    priv = ec.derive_private_key(int.from_bytes(seed, "big"), ec.SECP256K1())
    pub_uncomp = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    addr = "0x" + keccak256(pub_uncomp[1:])[-20:].hex()
    return priv, addr, pub_uncomp.hex()


def _eip3009_digest(payer: str, payee_addr: str, value_micro: int, valid_after: int, valid_before: int, nonce_hex: str) -> bytes:
    struct_hash = keccak256(
        _EIP3009_TYPEHASH + _pad32_addr(payer) + _pad32_addr(payee_addr)
        + _pad32_int(value_micro) + _pad32_int(valid_after) + _pad32_int(valid_before)
        + bytes.fromhex(nonce_hex.removeprefix("0x"))
    )
    return keccak256(b"\x19\x01" + _DOMAIN_SEPARATOR + struct_hash)


def sign_x402_eip3009(card_id: str, merchant_domain: str, amount_inr: float, expires_at: str, evm_priv_hex: str = "", fx_inr_per_usdc: float = 84.0) -> dict[str, Any]:
    priv, payer, pub_hex = _evm_signer(evm_priv_hex)
    usdc = round(float(amount_inr) / fx_inr_per_usdc, 6)
    value_micro = int(round(usdc * 1_000_000))
    payee_addr = "0x" + keccak256(merchant_domain.strip().lower().encode("utf-8"))[-20:].hex()
    exp_ts = int(datetime.fromisoformat(expires_at).astimezone(timezone.utc).timestamp())
    nonce_hex = "0x" + keccak256(f"{card_id}|{merchant_domain}|{value_micro}|{exp_ts}".encode("utf-8")).hex()
    digest = _eip3009_digest(payer, payee_addr, value_micro, 0, exp_ts, nonce_hex)
    der_sig = priv.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    return {
        "scheme": "x402-eip3009-usdc", "network": "base-sepolia", "chain_id": BASE_SEPOLIA_CHAIN_ID,
        "token_contract": BASE_SEPOLIA_USDC, "payer_address": payer, "payee": merchant_domain.lower(),
        "payee_address": payee_addr, "usdc_amount": usdc, "value_micro_usdc": value_micro,
        "fx_inr_per_usdc": fx_inr_per_usdc, "valid_after": 0, "valid_before": exp_ts,
        "nonce": nonce_hex, "eip712_digest": "0x" + digest.hex(),
        "x_payment_signature": "0x" + der_sig.hex(), "signer_pubkey_hex": pub_hex,
    }


def verify_x402_eip3009(payload: dict[str, Any]) -> bool:
    try:
        digest = _eip3009_digest(
            payload["payer_address"], payload["payee_address"], int(payload["value_micro_usdc"]),
            int(payload["valid_after"]), int(payload["valid_before"]), payload["nonce"],
        )
        if ("0x" + digest.hex()) != payload.get("eip712_digest"): return False
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), bytes.fromhex(payload["signer_pubkey_hex"]))
        derived = "0x" + keccak256(bytes.fromhex(payload["signer_pubkey_hex"])[1:])[-20:].hex()
        if derived.lower() != payload["payer_address"].lower(): return False
        pub.verify(bytes.fromhex(payload["x_payment_signature"].removeprefix("0x")), digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        return True
    except (InvalidSignature, KeyError, ValueError, TypeError):
        return False


def create_stripe_issuing_card(api_key: str, cardholder_id: str, card_id: str, exact_amount_inr: float, currency: str = "inr", http_client: httpx.Client | None = None) -> dict[str, Any]:
    paise = int(round(float(exact_amount_inr) * 100))
    form = {
        "cardholder": cardholder_id, "currency": currency.lower(), "type": "virtual", "status": "active",
        "spending_controls[spending_limits][0][amount]": str(paise),
        "spending_controls[spending_limits][0][interval]": "per_authorization",
        "metadata[numen_card_id]": card_id,
    }
    own = http_client is None
    c = http_client or httpx.Client(timeout=10.0)
    try:
        r = c.post("https://api.stripe.com/v1/issuing/cards", data=form, auth=(api_key, ""))
        r.raise_for_status()
        return r.json()
    finally:
        if own: c.close()


def cancel_stripe_issuing_card(api_key: str, stripe_card_id: str, http_client: httpx.Client | None = None) -> dict[str, Any]:
    own = http_client is None
    c = http_client or httpx.Client(timeout=10.0)
    try:
        r = c.post(f"https://api.stripe.com/v1/issuing/cards/{stripe_card_id}", data={"status": "canceled"}, auth=(api_key, ""))
        r.raise_for_status()
        return r.json()
    finally:
        if own: c.close()
