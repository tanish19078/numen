"""Numen Core: config, Pydantic schemas, Ed25519 AP2 crypto, AES-GCM keystore, Luhn/Stripe & EVM EIP-3009 x402."""

from __future__ import annotations

import base64, hashlib, hmac, itertools, json, os, threading
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, Field

try: from . import _numen_native as _NAT
except ImportError: _NAT = None

AgentStatus = Literal["ACTIVE", "PAUSED"]
CardStatus = Literal["ACTIVE", "SETTLED", "EXPIRED", "SHREDDED", "VOIDED"]
DecisionKind = Literal["MINTED", "BLOCKED", "PASSKEY_REQUIRED"]
PasskeyStatus = Literal["PENDING", "APPROVED", "DENIED"]
PaymentRail = Literal["CARD_JIT", "X402_USDC", "UPI_INTENT"]
_SIG_FIELDS = frozenset({"canonical_hash", "signature_b64", "public_key_b64"})
_LUHN_DBL = (0, 2, 4, 6, 8, 1, 3, 5, 7, 9)
_ID_SALT, _ID_CTR, _ENT_LOCK, _ENT_BUF, _ENT_POS = os.urandom(2).hex(), itertools.count(1), threading.Lock(), bytearray(), 0

def fast_bytes(n: int) -> bytes:
    global _ENT_BUF, _ENT_POS
    with _ENT_LOCK:
        if _ENT_POS + n > len(_ENT_BUF): _ENT_BUF, _ENT_POS = bytearray(os.urandom(4096)), 0
        out = bytes(_ENT_BUF[_ENT_POS:_ENT_POS + n]); _ENT_POS += n; return out

def fast_id(prefix: str) -> str: return f"{prefix}_{_ID_SALT}{next(_ID_CTR):06x}"


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str; gemini_flash_model: str; gemini_pro_model: str; db_path: str
    card_ttl_seconds: int; drift_threshold: float; hmac_secret: str; signing_seed_hex: str
    stripe_webhook_secret: str; require_dom_attestation: bool; require_auth: bool = False
    admin_api_key: str = ""; max_batch_size: int = 500; rate_limit_rpm: int = 0
    stripe_api_key: str = ""; stripe_cardholder_id: str = ""; evm_private_key_hex: str = ""
    approval_webhook_url: str = ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    env_p = Path(__file__).resolve().parents[2] / ".env"
    if env_p.exists():
        for ln in env_p.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1); os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    g = lambda k, d="": os.getenv(k, d).strip()
    b = lambda k: g(k, "false").lower() in ("1", "true", "yes")
    return Settings(
        g("GEMINI_API_KEY"), g("GEMINI_FLASH_MODEL", "gemini-2.5-flash"), g("GEMINI_PRO_MODEL", "gemini-2.5-pro"),
        str(Path(g("NUMEN_DB_PATH", str(Path(__file__).resolve().parents[1] / "numen.db")))),
        int(g("NUMEN_CARD_TTL_SECONDS", "60")), float(g("NUMEN_ATTRIGUARD_DRIFT_THRESHOLD", "0.25")),
        g("NUMEN_HMAC_SECRET", "numen-dev-sandbox-secret-change-in-prod"), g("NUMEN_SIGNING_SEED_HEX"),
        g("STRIPE_WEBHOOK_SECRET", "whsec_numen_dev_stripe_jit_secret"), b("NUMEN_REQUIRE_DOM_ATTESTATION"),
        b("NUMEN_REQUIRE_AUTH"), g("NUMEN_ADMIN_KEY"), int(g("NUMEN_MAX_BATCH_SIZE", "500")),
        int(g("NUMEN_RATE_LIMIT_RPM", "0")), g("STRIPE_API_KEY"), g("STRIPE_CARDHOLDER_ID"),
        g("NUMEN_EVM_PRIVATE_KEY_HEX"), g("NUMEN_APPROVAL_WEBHOOK_URL"),
    )


class MasterVault(BaseModel):
    vault_id: str; name: str; balance_inr: float; reserved_inr: float = 0.0; currency: str = "INR"
class AgentAccount(BaseModel):
    agent_id: str; name: str; role: str; status: AgentStatus; daily_limit_inr: float; spent_today_inr: float
    reserved_inr: float = 0.0; allowed_mccs: list[str]; intent_mandate_id: str
class IntentMandate(BaseModel):
    mandate_id: str; agent_id: str; issuer: str; natural_language_intent: str; max_daily_inr: float
    max_single_tx_inr: float; allowed_mccs: list[str]; prohibited_keywords: list[str]; allow_recurring: bool = False
    issued_at: str; expires_at: str; canonical_hash: str; signature_b64: str; public_key_b64: str
class CartMandate(BaseModel):
    cart_id: str; intent_mandate_id: str; agent_id: str; merchant_name: str; merchant_domain: str; merchant_mcc: str
    amount_inr: float; currency: str = "INR"; cart_items: list[str]; terms_sha256: str; issued_at: str
    canonical_hash: str; signature_b64: str; public_key_b64: str
class PaymentMandate(BaseModel):
    payment_mandate_id: str; intent_mandate_id: str; cart_id: str; card_id: str; pan_last4: str; exact_amount_inr: float
    merchant_name: str; scope_hmac: str; issued_at: str; expires_at: str; canonical_hash: str; signature_b64: str; public_key_b64: str
class SpendRequest(BaseModel):
    agent_id: str; merchant_name: str; merchant_domain: str; merchant_mcc: str; amount_inr: float = Field(gt=0)
    currency: str = "INR"; cart_items: list[str] = Field(default_factory=list); agent_reasoning: str = ""
    untrusted_dom_html: str = ""; checkout_terms_text: str = ""; idempotency_key: str | None = None
    dom_attestation_hmac: str | None = None; rail: PaymentRail = "CARD_JIT"
class CreateIntentMandateRequest(BaseModel):
    agent_id: str; natural_language_intent: str; max_daily_inr: float = Field(gt=0); max_single_tx_inr: float = Field(gt=0)
    allowed_mccs: list[str]; prohibited_keywords: list[str] = Field(default_factory=lambda: ["gift", "voucher", "crypto", "casino", "wire"]); allow_recurring: bool = False
class AttriGuardResult(BaseModel):
    drift_score: float = Field(ge=0.0, le=1.0); world_a_action: str; world_b_action: str
    poisoned_spans: list[str] = Field(default_factory=list); injection_detected: bool; explanation: str
class FinePrintResult(BaseModel):
    has_trap: bool; hidden_annual_inr: float = 0.0; spoofed_domain_of: str | None = None
    clauses_flagged: list[str] = Field(default_factory=list); severity: Literal["NONE", "REVIEW", "CRITICAL"] = "NONE"
class BudgetCheckResult(BaseModel):
    passed: bool; reason: str; retry_loop_detected: bool = False; structuring_detected: bool = False
    remaining_allowance_inr: float; reserved_inr: float = 0.0; window_spend_inr: float = 0.0
class CaMeLProvenanceResult(BaseModel):
    privileged_mandate_id: str; tainted_inputs: list[str] = Field(default_factory=list)
    capability_checks: dict[str, bool] = Field(default_factory=dict); violations: list[str] = Field(default_factory=list); control_data_isolated: bool = True
class PolicyRule(BaseModel):
    rule_id: str; agent_id: str = "*"; name: str; mode: Literal["ENFORCE", "SHADOW"] = "ENFORCE"; enabled: bool = True
    blocked_domains: list[str] = Field(default_factory=list); allowed_domains: list[str] = Field(default_factory=list)
    blocked_mccs: list[str] = Field(default_factory=list); max_amount_inr: float | None = None
    step_up_above_inr: float | None = None; allowed_currencies: list[str] = Field(default_factory=list); allowed_hours_utc: list[int] = Field(default_factory=list)
class PolicyEvalResult(BaseModel):
    passed: bool = True; matched_rules: list[str] = Field(default_factory=list); shadow_hits: list[str] = Field(default_factory=list)
    step_up_required: bool = False; reasons: list[str] = Field(default_factory=list)
class VirtualCard(BaseModel):
    card_id: str; agent_id: str; pan: str; pan_masked: str; cvv: str; exp_month: str; exp_year: str; merchant_name: str
    merchant_mcc: str; exact_amount_inr: float; status: CardStatus; scope_hmac: str; payment_mandate_id: str
    created_at: str; expires_at: str; settled_at: str | None = None
class PasskeyChallenge(BaseModel):
    challenge_id: str; agent_id: str; spend_request: SpendRequest; reason: str; hidden_liability_inr: float; status: PasskeyStatus
    created_at: str; resolved_at: str | None = None; expires_at: str | None = None
    approver_pubkey_b64: str | None = None; approver_signature_b64: str | None = None
class A2AMessage(BaseModel):
    trace_id: str; from_agent: str; to_agent: str; action: str; payload: dict[str, Any] = Field(default_factory=dict); latency_ms: float = 0.0; timestamp: str
class RailInstrument(BaseModel):
    instrument_id: str; rail: PaymentRail; card_id: str; agent_id: str; merchant_name: str; exact_amount_inr: float; status: str; payload: dict[str, Any]; expires_at: str
class EvaluationResponse(BaseModel):
    trace_id: str; decision: DecisionKind; summary: str; model_used: str; routing_reason: str; latency_ms: float; ap2_verified: bool
    attriguard: AttriGuardResult; fineprint: FinePrintResult; budget: BudgetCheckResult; camel_provenance: CaMeLProvenanceResult | None = None
    policy_eval: PolicyEvalResult | None = None; virtual_card: VirtualCard | None = None; rail_instrument: RailInstrument | None = None
    cart_mandate: CartMandate | None = None; payment_mandate: PaymentMandate | None = None; passkey_challenge: PasskeyChallenge | None = None
    a2a_trace: list[A2AMessage] = Field(default_factory=list); legacy_static_card_verdict: str
    receipt_signature_b64: str | None = None; receipt_pubkey_b64: str | None = None
class MerchantChargeRequest(BaseModel):
    merchant_name: str; merchant_mcc: str; amount_inr: float = Field(gt=0); allow_partial: bool = False
class MerchantChargeResponse(BaseModel):
    approved: bool; reason_code: str; message: str; card_status: CardStatus; vault_balance_inr: float
class HoldRecord(BaseModel):
    hold_id: str; card_id: str; agent_id: str; amount_paise: int; status: Literal["HELD", "CAPTURED", "RELEASED", "EXPIRED"]; created_at: str; expires_at: str; resolved_at: str | None = None
class VoidCardResponse(BaseModel):
    voided: bool; card_id: str; card_status: CardStatus; released_inr: float; vault_reserved_inr: float; message: str
class RefundRequest(BaseModel):
    amount_inr: float = Field(gt=0); reason: str = "merchant_refund"
class RefundResponse(BaseModel):
    refunded: bool; refund_id: str; card_id: str; refunded_inr: float; total_refunded_inr: float; vault_balance_inr: float; message: str
class PasskeyResolveRequest(BaseModel):
    action: Literal["approve", "deny"]; approver_signature_b64: str | None = None; approver_pubkey_b64: str | None = None
class IssueApiKeyRequest(BaseModel):
    agent_id: str; label: str = "default"
class AuditEvent(BaseModel):
    event_id: str; trace_id: str; agent_id: str; event_type: str; decision: str; summary: str; metadata: dict[str, Any] = Field(default_factory=dict); created_at: str
class BenchmarkSummary(BaseModel):
    total_cases: int; sublimit_injections_total: int; sublimit_injections_blocked: int; injection_block_rate_pct: float
    static_card_block_rate_pct: float; fineprint_traps_caught: int; fineprint_traps_total: int; spoofed_domains_blocked: int
    spoofed_domains_total: int; retry_loops_blocked: int; retry_loops_total: int; legit_false_positives: int; legit_total: int
    post_settlement_bleed_inr: float; p50_latency_ms: float; p95_latency_ms: float

def _mk(cls: type, d: dict[str, Any], fs: set[str]):
    m = cls.__new__(cls)
    object.__setattr__(m, "__dict__", d)
    object.__setattr__(m, "__pydantic_fields_set__", fs)
    object.__setattr__(m, "__pydantic_extra__", None)
    object.__setattr__(m, "__pydantic_private__", None)
    return m

_FS = {cls: set(cls.model_fields) for cls in (MasterVault, AgentAccount, IntentMandate, CartMandate, PaymentMandate, SpendRequest, AttriGuardResult, FinePrintResult, BudgetCheckResult, CaMeLProvenanceResult, PolicyEvalResult, VirtualCard, PasskeyChallenge, A2AMessage, RailInstrument, EvaluationResponse, MerchantChargeResponse, HoldRecord, VoidCardResponse, RefundResponse, AuditEvent, BenchmarkSummary)}

@lru_cache(maxsize=16)
def _hmac_key(secret: str) -> bytes: return secret.encode()
_CRYPTO_WORKERS = min(16, os.cpu_count() or 4)
_CRYPTO_POOL = ThreadPoolExecutor(max_workers=_CRYPTO_WORKERS)

def batch_sign_ed25519(raw_list: list[bytes]) -> list[tuple[str, str, str]]:
    be, n = _KEY_REGISTRY.active(), len(raw_list); pub = be.public_key_b64()
    sign_fn, sha256, b64e = be.sign, hashlib.sha256, base64.b64encode
    if n < 24:
        return [(sha256(r).hexdigest(), b64e(sign_fn(r)).decode("ascii"), pub) for r in raw_list]
    w = min(_CRYPTO_WORKERS, max(2, n // 12))
    step = (n + w - 1) // w
    def _chunk(sl: list[bytes]) -> list[tuple[str, str, str]]:
        return [(sha256(r).hexdigest(), b64e(sign_fn(r)).decode("ascii"), pub) for r in sl]
    out: list[tuple[str, str, str]] = []
    for part in _CRYPTO_POOL.map(_chunk, [raw_list[i:i + step] for i in range(0, n, step)]):
        out.extend(part)
    return out


class SignerBackend(ABC):
    @abstractmethod
    def sign(self, raw: bytes) -> bytes: ...
    @abstractmethod
    def public_key_b64(self) -> str: ...
    @abstractmethod
    def key_id(self) -> str: ...

class LocalEd25519Signer(SignerBackend):
    def __init__(self, private_key: Ed25519PrivateKey | None = None, key_id: str = "local-ed25519-v1") -> None:
        hx = get_settings().signing_seed_hex
        seed = (bytes.fromhex(hx) if len(hx) == 64 else hashlib.sha256(bytes.fromhex(hx)).digest()) if hx else hashlib.sha256(b"numen-ap2-ed25519-treasury-signer-v1").digest()
        self._key, self._key_id = private_key or Ed25519PrivateKey.from_private_bytes(seed), key_id
        self._pub_b64 = base64.b64encode(self._key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    def sign(self, raw: bytes) -> bytes: return self._key.sign(raw)
    def public_key_b64(self) -> str: return self._pub_b64
    def key_id(self) -> str: return self._key_id
    def private_seed_bytes(self) -> bytes: return self._key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())

def encrypt_seed(seed: bytes, secret: str | None = None) -> str:
    k = hashlib.sha256(((secret or get_settings().hmac_secret) + "|numen-keystore-v1").encode()).digest()
    n = os.urandom(12); return base64.b64encode(n + AESGCM(k).encrypt(n, seed, None)).decode("ascii")

def decrypt_seed(enc_b64: str, secret: str | None = None) -> bytes:
    k = hashlib.sha256(((secret or get_settings().hmac_secret) + "|numen-keystore-v1").encode()).digest()
    raw = base64.b64decode(enc_b64); return AESGCM(k).decrypt(raw[:12], raw[12:], None)

class KeyRegistry:
    def __init__(self) -> None: self._signers: dict[str, LocalEd25519Signer] = {}; self._active_id = ""
    def active(self) -> LocalEd25519Signer:
        if not self._active_id: s = LocalEd25519Signer(); self._signers[s.key_id()] = s; self._active_id = s.key_id()
        return self._signers[self._active_id]
    def rotate(self, key_id: str | None = None) -> LocalEd25519Signer:
        self.active(); kid = key_id or f"local-ed25519-v{len(self._signers) + 1}"
        s = LocalEd25519Signer(Ed25519PrivateKey.generate(), kid); self._signers[kid] = s; self._active_id = kid; return s
    def load_records(self, records: list[dict[str, Any]]) -> None:
        if not records: return
        self._signers.clear(); self._active_id = ""
        for rec in records:
            s = LocalEd25519Signer(Ed25519PrivateKey.from_private_bytes(decrypt_seed(rec["enc_seed_b64"])), rec["key_id"])
            self._signers[rec["key_id"]] = s
            if rec.get("active"): self._active_id = rec["key_id"]
        if not self._active_id and self._signers: self._active_id = next(iter(self._signers))
    def list_public_keys(self) -> list[dict[str, Any]]:
        self.active(); return [{"key_id": k, "public_key_b64": s.public_key_b64(), "active": k == self._active_id} for k, s in self._signers.items()]
    def reset(self) -> None: self._signers.clear(); self._active_id = ""

_KEY_REGISTRY = KeyRegistry()
def get_default_signer() -> SignerBackend: return _KEY_REGISTRY.active()
def export_active_key_record() -> tuple[str, str, str]: s = _KEY_REGISTRY.active(); return s.key_id(), encrypt_seed(s.private_seed_bytes()), s.public_key_b64()
def load_signing_keys_into_registry(records: list[dict[str, Any]]) -> None: _KEY_REGISTRY.load_records(records)
def rotate_signing_key(key_id: str | None = None) -> dict[str, Any]:
    prev = _KEY_REGISTRY.active().key_id(); s = _KEY_REGISTRY.rotate(key_id)
    return {"previous_key_id": prev, "active_key_id": s.key_id(), "public_key_b64": s.public_key_b64(), "total_keys": len(_KEY_REGISTRY._signers)}
def list_signing_keys() -> list[dict[str, Any]]: return _KEY_REGISTRY.list_public_keys()
def reset_key_registry() -> None: _KEY_REGISTRY.reset()

@lru_cache(maxsize=64)
def _load_pubkey(pub_b64: str) -> Ed25519PublicKey: return Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
@lru_cache(maxsize=512)
def _verify_ed25519_cached(raw: bytes, sig_b64: str, pub_b64: str) -> bool:
    try: _load_pubkey(pub_b64).verify(base64.b64decode(sig_b64), raw); return True
    except (InvalidSignature, ValueError, TypeError): return False

def sign_passkey_approval(cid: str, action: str, private_key: Ed25519PrivateKey | None = None) -> tuple[str, str]:
    be = LocalEd25519Signer(private_key) if private_key else get_default_signer()
    return base64.b64encode(be.sign(f"passkey|{cid}|{action}".encode())).decode("ascii"), be.public_key_b64()
def verify_passkey_approval(cid: str, action: str, sig_b64: str, pub_b64: str) -> bool:
    return bool(sig_b64 and pub_b64) and _verify_ed25519_cached(f"passkey|{cid}|{action}".encode(), sig_b64, pub_b64)
def sign_decision_receipt(tid: str, aid: str, dec: str, dom: str, amt: float) -> tuple[str, str]:
    be = _KEY_REGISTRY.active(); raw = f"receipt|{tid}|{aid}|{dec}|{dom.strip().lower()}|{int(round(amt * 100))}".encode()
    return base64.b64encode(be.sign(raw)).decode("ascii"), be.public_key_b64()
def verify_decision_receipt(tid: str, aid: str, dec: str, dom: str, amt: float, sig_b64: str, pub_b64: str) -> bool:
    return bool(sig_b64 and pub_b64) and _verify_ed25519_cached(f"receipt|{tid}|{aid}|{dec}|{dom.strip().lower()}|{int(round(amt * 100))}".encode(), sig_b64, pub_b64)

def canonical_json(payload: dict[str, Any]) -> bytes:
    if any(k in payload for k in _SIG_FIELDS): payload = {k: v for k, v in payload.items() if k not in _SIG_FIELDS}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
def _sign_raw_json(raw: bytes, signer: SignerBackend | None = None) -> tuple[str, str, str]:
    be = signer or _KEY_REGISTRY.active(); return hashlib.sha256(raw).hexdigest(), base64.b64encode(be.sign(raw)).decode("ascii"), be.public_key_b64()
def sign_mandate(payload: dict[str, Any], private_key: Ed25519PrivateKey | None = None, signer: SignerBackend | None = None) -> tuple[str, str, str]:
    return _sign_raw_json(canonical_json(payload), LocalEd25519Signer(private_key) if private_key else (signer or _KEY_REGISTRY.active()))
def verify_mandate(payload: dict[str, Any], sig_b64: str, pub_b64: str, check_expiry: bool = True, now: datetime | None = None) -> bool:
    try:
        raw = canonical_json(payload)
        if payload.get("canonical_hash") and hashlib.sha256(raw).hexdigest() != payload["canonical_hash"]: return False
        if check_expiry and payload.get("expires_at"):
            exp = datetime.fromisoformat(str(payload["expires_at"]))
            if (now or datetime.now(timezone.utc)) > (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)): return False
        return _verify_ed25519_cached(raw, sig_b64, pub_b64)
    except (ValueError, TypeError): return False
def verify_ap2_chain(intent: IntentMandate, cart: CartMandate, payment: PaymentMandate, check_expiry: bool = True, now: datetime | None = None) -> tuple[bool, list[str]]:
    errs = []
    if not verify_mandate(intent.model_dump(), intent.signature_b64, intent.public_key_b64, check_expiry, now): errs.append("IntentMandate invalid or expired.")
    if not verify_mandate(cart.model_dump(), cart.signature_b64, cart.public_key_b64, False, now): errs.append("CartMandate invalid.")
    if not verify_mandate(payment.model_dump(), payment.signature_b64, payment.public_key_b64, check_expiry, now): errs.append("PaymentMandate invalid or expired.")
    if cart.intent_mandate_id != intent.mandate_id or payment.intent_mandate_id != intent.mandate_id or payment.cart_id != cart.cart_id: errs.append("AP2 mandate linkage mismatch.")
    if round(payment.exact_amount_inr, 2) != round(cart.amount_inr, 2) or cart.amount_inr > intent.max_single_tx_inr: errs.append("AP2 amount bounds mismatch.")
    return not errs, errs

def create_intent_mandate(agent_id: str, nl: str, max_daily: float, max_single: float, mccs: list[str], proh: list[str] | None = None, allow_recurring: bool = False, mandate_id: str | None = None, issuer: str = "Acme AI Labs — Treasury Owner", ttl_days: int = 365) -> IntentMandate:
    now = datetime.now(timezone.utc)
    base = {"mandate_id": mandate_id or fast_id("mandate"), "agent_id": agent_id, "issuer": issuer, "natural_language_intent": nl, "max_daily_inr": round(float(max_daily), 2), "max_single_tx_inr": round(float(max_single), 2), "allowed_mccs": [m.upper() for m in mccs], "prohibited_keywords": [k.lower() for k in (proh or ["gift", "voucher", "crypto", "casino", "wire"])], "allow_recurring": bool(allow_recurring), "issued_at": now.isoformat(), "expires_at": (now + timedelta(days=ttl_days)).isoformat()}
    h, sig, pub = sign_mandate(base); return IntentMandate(**base, canonical_hash=h, signature_b64=sig, public_key_b64=pub)
def cart_mandate_raw_json(cb: dict[str, Any]) -> bytes:
    items = json.dumps(cb["cart_items"], separators=(",", ":"), ensure_ascii=True) if cb["cart_items"] else "[]"
    return f'{{"agent_id":"{cb["agent_id"]}","amount_inr":{cb["amount_inr"]},"cart_id":"{cb["cart_id"]}","cart_items":{items},"currency":"{cb["currency"]}","intent_mandate_id":"{cb["intent_mandate_id"]}","issued_at":"{cb["issued_at"]}","merchant_domain":{json.dumps(cb["merchant_domain"], ensure_ascii=True)},"merchant_mcc":"{cb["merchant_mcc"]}","merchant_name":{json.dumps(cb["merchant_name"], ensure_ascii=True)},"terms_sha256":"{cb["terms_sha256"]}"}}'.encode("ascii")

def append_sig_json(raw: bytes, h: str, sig: str, pub: str) -> str:
    return f'{raw[:-1].decode("ascii")},"canonical_hash":"{h}","signature_b64":"{sig}","public_key_b64":"{pub}"}}'

def virtual_card_json(card: VirtualCard) -> str:
    st = f'"{card.settled_at}"' if card.settled_at is not None else "null"
    return f'{{"card_id":"{card.card_id}","agent_id":"{card.agent_id}","pan":"{card.pan}","pan_masked":{json.dumps(card.pan_masked, ensure_ascii=False)},"cvv":"{card.cvv}","exp_month":"{card.exp_month}","exp_year":"{card.exp_year}","merchant_name":{json.dumps(card.merchant_name, ensure_ascii=False)},"merchant_mcc":"{card.merchant_mcc}","exact_amount_inr":{card.exact_amount_inr},"status":"{card.status}","scope_hmac":"{card.scope_hmac}","payment_mandate_id":"{card.payment_mandate_id}","created_at":"{card.created_at}","expires_at":"{card.expires_at}","settled_at":{st}}}'

def create_cart_mandate(mid: str, req: SpendRequest, now_iso: str | None = None) -> CartMandate:
    base = {"agent_id": req.agent_id, "amount_inr": round(float(req.amount_inr), 2), "cart_id": fast_id("cart"), "cart_items": list(req.cart_items), "currency": req.currency.upper(), "intent_mandate_id": mid, "issued_at": now_iso or datetime.now(timezone.utc).isoformat(), "merchant_domain": req.merchant_domain.lower(), "merchant_mcc": req.merchant_mcc.upper(), "merchant_name": req.merchant_name, "terms_sha256": hashlib.sha256((req.checkout_terms_text or "").encode()).hexdigest()}
    h, sig, pub = _sign_raw_json(cart_mandate_raw_json(base))
    base["canonical_hash"] = h; base["signature_b64"] = sig; base["public_key_b64"] = pub
    return _mk(CartMandate, base, _FS[CartMandate])
def create_payment_mandate(mid: str, cart_id: str, card_id: str, last4: str, amt: float, merch: str, sh: str, issued_at: str, expires_at: str) -> PaymentMandate:
    amt_r = round(float(amt), 2); pid = fast_id("pm")
    raw = f'{{"card_id":"{card_id}","cart_id":"{cart_id}","exact_amount_inr":{amt_r},"expires_at":"{expires_at}","intent_mandate_id":"{mid}","issued_at":"{issued_at}","merchant_name":{json.dumps(merch)},"pan_last4":"{last4}","payment_mandate_id":"{pid}","scope_hmac":"{sh}"}}'.encode("ascii")
    h, sig, pub = _sign_raw_json(raw)
    return _mk(PaymentMandate, {"payment_mandate_id": pid, "intent_mandate_id": mid, "cart_id": cart_id, "card_id": card_id, "pan_last4": last4, "exact_amount_inr": amt_r, "merchant_name": merch, "scope_hmac": sh, "issued_at": issued_at, "expires_at": expires_at, "canonical_hash": h, "signature_b64": sig, "public_key_b64": pub}, _FS[PaymentMandate])

# --- Ethereum Keccak-256 + EIP-712/EIP-3009 x402 USDC & Stripe Issuing ---
BASE_SEPOLIA_CHAIN_ID, BASE_SEPOLIA_USDC, _M64 = 84532, "0x036CbD53842c5426634e7929541eC2318f3dCF7e", (1 << 64) - 1
_RC = (0x0000000000000001,0x0000000000008082,0x800000000000808A,0x8000000080008000,0x000000000000808B,0x0000000080000001,0x8000000080008081,0x8000000000008009,0x000000000000008A,0x0000000000000088,0x0000000080008009,0x000000008000000A,0x000000008000808B,0x800000000000008B,0x8000000000008089,0x8000000000008003,0x8000000000008002,0x8000000000000080,0x000000000000800A,0x800000008000000A,0x8000000080008081,0x8000000000008080,0x0000000080000001,0x8000000080008008)
_ROT = ((0,36,3,41,18),(1,44,10,45,2),(62,6,43,15,61),(28,55,25,21,56),(27,20,39,8,14))

def keccak256(data: bytes) -> bytes:
    if _NAT is not None: return _NAT.keccak256_c(data)
    rl = lambda x, n: ((x << n) | (x >> (64 - n))) & _M64 if n else x
    p = bytearray(data) + b"\x01"
    while len(p) % 136 != 135: p.append(0)
    p.append(0x80); st = [0] * 25
    for off in range(0, len(p), 136):
        for i in range(17): st[i] ^= int.from_bytes(p[off + i * 8:off + (i + 1) * 8], "little")
        for rc in _RC:
            c = [st[x] ^ st[x+5] ^ st[x+10] ^ st[x+15] ^ st[x+20] for x in range(5)]
            d = [c[(x-1)%5] ^ rl(c[(x+1)%5], 1) for x in range(5)]
            for x in range(5):
                for y in range(5): st[x + 5*y] ^= d[x]
            b = [0] * 25
            for x in range(5):
                for y in range(5): b[y + 5*((2*x + 3*y)%5)] = rl(st[x + 5*y], _ROT[x][y])
            for x in range(5):
                for y in range(5): st[x + 5*y] = b[x + 5*y] ^ ((~b[(x+1)%5 + 5*y] & _M64) & b[(x+2)%5 + 5*y])
            st[0] ^= rc
    return b"".join(st[i].to_bytes(8, "little") for i in range(4))

_P32I, _P32A = lambda v: int(v).to_bytes(32, "big"), lambda a: bytes.fromhex(a.lower().removeprefix("0x").rjust(64, "0"))
_EIP3009_TH = keccak256(b"TransferWithAuthorization(address from,address to,uint256 value,uint256 validAfter,uint256 validBefore,bytes32 nonce)")
_DOMAIN_SEP = keccak256(keccak256(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)") + keccak256(b"USD Coin") + keccak256(b"2") + _P32I(BASE_SEPOLIA_CHAIN_ID) + _P32A(BASE_SEPOLIA_USDC))

@lru_cache(maxsize=8)
def _evm_signer(priv_hex: str = "") -> tuple[ec.EllipticCurvePrivateKey, str, str]:
    seed = bytes.fromhex(priv_hex.removeprefix("0x")) if priv_hex else hashlib.sha256(b"numen-evm-x402-secp256k1-dev-v1").digest()
    priv = ec.derive_private_key(int.from_bytes(seed, "big"), ec.SECP256K1())
    pub = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return priv, "0x" + keccak256(pub[1:])[-20:].hex(), pub.hex()

def _eip3009_digest(payer: str, payee: str, val: int, va: int, vb: int, nonce: str) -> bytes:
    return keccak256(b"\x19\x01" + _DOMAIN_SEP + keccak256(_EIP3009_TH + _P32A(payer) + _P32A(payee) + _P32I(val) + _P32I(va) + _P32I(vb) + bytes.fromhex(nonce.removeprefix("0x"))))

def sign_x402_eip3009(card_id: str, dom: str, amt_inr: float, exp_iso: str, priv_hex: str = "", fx: float = 84.0) -> dict[str, Any]:
    priv, payer, pub_hex = _evm_signer(priv_hex)
    usdc = round(float(amt_inr) / fx, 6); micro = int(round(usdc * 1_000_000))
    payee_addr = "0x" + keccak256(dom.strip().lower().encode())[-20:].hex()
    exp_ts = int(datetime.fromisoformat(exp_iso).astimezone(timezone.utc).timestamp())
    nonce = "0x" + keccak256(f"{card_id}|{dom}|{micro}|{exp_ts}".encode()).hex()
    dig = _eip3009_digest(payer, payee_addr, micro, 0, exp_ts, nonce)
    sig = priv.sign(dig, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    return {"scheme": "x402-eip3009-usdc", "network": "base-sepolia", "chain_id": BASE_SEPOLIA_CHAIN_ID, "token_contract": BASE_SEPOLIA_USDC, "payer_address": payer, "payee": dom.lower(), "payee_address": payee_addr, "usdc_amount": usdc, "value_micro_usdc": micro, "fx_inr_per_usdc": fx, "valid_after": 0, "valid_before": exp_ts, "nonce": nonce, "eip712_digest": "0x" + dig.hex(), "x_payment_signature": "0x" + sig.hex(), "signer_pubkey_hex": pub_hex}

def verify_x402_eip3009(p: dict[str, Any]) -> bool:
    try:
        dig = _eip3009_digest(p["payer_address"], p["payee_address"], int(p["value_micro_usdc"]), int(p["valid_after"]), int(p["valid_before"]), p["nonce"])
        if ("0x" + dig.hex()) != p.get("eip712_digest"): return False
        pub_b = bytes.fromhex(p["signer_pubkey_hex"])
        if ("0x" + keccak256(pub_b[1:])[-20:].hex()).lower() != p["payer_address"].lower(): return False
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), pub_b).verify(bytes.fromhex(p["x_payment_signature"].removeprefix("0x")), dig, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        return True
    except (InvalidSignature, KeyError, ValueError, TypeError): return False

def create_stripe_issuing_card(api_key: str, cardholder_id: str, card_id: str, amt_inr: float, currency: str = "inr", http_client: httpx.Client | None = None) -> dict[str, Any]:
    form = {"cardholder": cardholder_id, "currency": currency.lower(), "type": "virtual", "status": "active", "spending_controls[spending_limits][0][amount]": str(int(round(float(amt_inr) * 100))), "spending_controls[spending_limits][0][interval]": "per_authorization", "metadata[numen_card_id]": card_id}
    c = http_client or httpx.Client(timeout=10.0)
    try: r = c.post("https://api.stripe.com/v1/issuing/cards", data=form, auth=(api_key, "")); r.raise_for_status(); return r.json()
    finally:
        if http_client is None: c.close()

def cancel_stripe_issuing_card(api_key: str, stripe_card_id: str, http_client: httpx.Client | None = None) -> dict[str, Any]:
    c = http_client or httpx.Client(timeout=10.0)
    try: r = c.post(f"https://api.stripe.com/v1/issuing/cards/{stripe_card_id}", data={"status": "canceled"}, auth=(api_key, "")); r.raise_for_status(); return r.json()
    finally:
        if http_client is None: c.close()

# --- Card Issuing & JIT Authorization ---
def is_valid_luhn(pan: str) -> bool:
    if _NAT is not None: return _NAT.luhn_check(pan)
    d = [int(c) for c in pan.replace(" ", "") if c.isdigit()]
    return len(d) == 16 and sum(_LUHN_DBL[v] if i % 2 else v for i, v in enumerate(reversed(d))) % 10 == 0
def compute_luhn_pan(prefix: str = "453289") -> str:
    need = 15 - len(prefix); p = f"{prefix}{int.from_bytes(fast_bytes(5), 'big') % (10 ** need):0{need}d}"
    if _NAT is not None: return _NAT.luhn_complete(p)
    return p + str((10 - (sum(_LUHN_DBL[ord(v) - 48] if i % 2 == 0 else (ord(v) - 48) for i, v in enumerate(reversed(p))) % 10)) % 10)
def compute_scope_hmac(cid: str, merch: str, mcc: str, amt: float, exp: str, secret: str | None = None) -> str:
    return hmac.new(_hmac_key(secret or get_settings().hmac_secret), f"{cid}|{merch.strip().lower()}|{mcc.strip().upper()}|{int(round(amt * 100))}|{exp}".encode(), hashlib.sha256).hexdigest()

def mint_scoped_virtual_card(agent_id: str, merch: str, mcc: str, amt: float, pm_id: str, ttl_seconds: int | None = None, now: datetime | None = None, now_iso: str | None = None) -> VirtualCard:
    s, ts = get_settings(), now or datetime.now(timezone.utc)
    exp = ts + timedelta(seconds=s.card_ttl_seconds if ttl_seconds is None else ttl_seconds)
    cid, exp_iso = fast_id("vc"), exp.isoformat()
    if _NAT is not None: pan, pan_masked, cvv = _NAT.mint_pan_cvv_c("453289", fast_bytes(7))
    else:
        pan = compute_luhn_pan(); pan_masked = f"{pan[:4]} •••• •••• {pan[-4:]}"; cvv = str((int.from_bytes(fast_bytes(2), "big") % 900) + 100)
    sh = compute_scope_hmac(cid, merch, mcc, amt, exp_iso, s.hmac_secret)
    return _mk(VirtualCard, {"card_id": cid, "agent_id": agent_id, "pan": pan, "pan_masked": pan_masked, "cvv": cvv, "exp_month": f"{exp.month:02d}", "exp_year": str(exp.year + 2)[-2:], "merchant_name": merch, "merchant_mcc": mcc.upper(), "exact_amount_inr": round(float(amt), 2), "status": "ACTIVE", "scope_hmac": sh, "payment_mandate_id": pm_id, "created_at": now_iso or ts.isoformat(), "expires_at": exp_iso, "settled_at": None}, _FS[VirtualCard])

def build_rail_instrument(rail: PaymentRail, card: VirtualCard, dom: str) -> RailInstrument:
    if rail == "X402_USDC": payload = sign_x402_eip3009(card.card_id, dom.lower(), card.exact_amount_inr, card.expires_at, get_settings().evm_private_key_hex)
    elif rail == "UPI_INTENT":
        slug = "".join(c for c in card.merchant_name.lower() if c.isalnum())[:18] or "merchant"
        payload = {"upi_uri": f"upi://pay?pa={slug}@numen&pn={card.merchant_name.replace(' ', '%20')}&am={card.exact_amount_inr:.2f}&cu=INR&tr={card.card_id}", "vpa": f"{slug}@numen", "mandate_hmac": card.scope_hmac, "expires_at": card.expires_at}
    else: payload = {"pan_masked": card.pan_masked, "exp": f"{card.exp_month}/{card.exp_year}", "scope_hmac": card.scope_hmac}
    return _mk(RailInstrument, {"instrument_id": fast_id("inst"), "rail": rail, "card_id": card.card_id, "agent_id": card.agent_id, "merchant_name": card.merchant_name, "exact_amount_inr": card.exact_amount_inr, "status": card.status, "payload": payload, "expires_at": card.expires_at}, _FS[RailInstrument])

def validate_and_settle_charge(card: VirtualCard, merch: str, mcc: str, charge_amt: float, now: datetime | None = None, tolerance_bps: int = 0, allow_partial: bool = False) -> tuple[bool, str, str, VirtualCard]:
    ts = now or datetime.now(timezone.utc)
    if card.status == "SHREDDED": return False, "CARD_SHREDDED", "Card PAN permanently shredded.", card
    if card.status != "ACTIVE": return False, f"CARD_{card.status}", f"Card is {card.status}.", card
    if ts > datetime.fromisoformat(card.expires_at): return False, "CARD_EXPIRED", "60s TTL elapsed; card expired.", card.model_copy(update={"status": "EXPIRED"})
    if not hmac.compare_digest(card.scope_hmac, compute_scope_hmac(card.card_id, card.merchant_name, card.merchant_mcc, card.exact_amount_inr, card.expires_at)): return False, "SCOPE_HMAC_INVALID", "Scope HMAC invalid.", card
    if merch.strip().lower() != card.merchant_name.strip().lower() or mcc.strip().upper() != card.merchant_mcc.strip().upper(): return False, "MERCHANT_SCOPE_MISMATCH", f"Merchant '{merch} ({mcc})' violates lock.", card
    locked, charged = round(float(card.exact_amount_inr), 2), round(float(charge_amt), 2)
    ok = (0.0 < charged <= locked) if allow_partial else ((charged == locked) if tolerance_bps == 0 else (locked <= charged <= round(locked * (1.0 + tolerance_bps / 10000.0), 2)))
    if not ok: return False, "AMOUNT_MISMATCH", f"Charge INR {charged:,.2f} violates locked INR {locked:,.2f}.", card
    return True, "SETTLED_AND_SHREDDED", f"Settled INR {charged:,.2f}; PAN *{card.pan[-4:]} shredded.", card.model_copy(update={"status": "SHREDDED", "settled_at": ts.isoformat()})

def verify_stripe_signature(raw_body: bytes, sig_header: str, secret: str) -> bool:
    if not sig_header or not secret: return False
    parts = {k.strip(): v.strip() for item in sig_header.split(",") if "=" in item for k, v in [item.split("=", 1)]}
    return "t" in parts and "v1" in parts and hmac.compare_digest(hmac.new(secret.encode(), f"{parts['t']}.".encode() + raw_body, hashlib.sha256).hexdigest(), parts["v1"])
