"""Numen Core: cached config, Pydantic schemas, Ed25519 AP2 crypto & pluggable card issuing."""

from __future__ import annotations

import base64, hashlib, hmac, itertools, json, os, secrets, threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, Field

try:
    from . import _numen_native as _NAT
except ImportError:
    _NAT = None

_LUHN_DBL = (0, 2, 4, 6, 8, 1, 3, 5, 7, 9)
_ID_SALT = os.urandom(2).hex()
_ID_CTR = itertools.count(1)
_ENT_LOCK = threading.Lock()
_ENT_BUF = bytearray()
_ENT_POS = 0

def fast_bytes(n: int) -> bytes:
    global _ENT_BUF, _ENT_POS
    with _ENT_LOCK:
        if _ENT_POS + n > len(_ENT_BUF):
            _ENT_BUF = bytearray(os.urandom(4096))
            _ENT_POS = 0
        out = bytes(_ENT_BUF[_ENT_POS:_ENT_POS + n])
        _ENT_POS += n
        return out

def fast_id(prefix: str) -> str:
    return f"{prefix}_{_ID_SALT}{next(_ID_CTR):06x}"

AgentStatus = Literal["ACTIVE", "PAUSED"]
CardStatus = Literal["ACTIVE", "SETTLED", "EXPIRED", "SHREDDED", "VOIDED"]
DecisionKind = Literal["MINTED", "BLOCKED", "PASSKEY_REQUIRED"]
PasskeyStatus = Literal["PENDING", "APPROVED", "DENIED"]
PaymentRail = Literal["CARD_JIT", "X402_USDC", "UPI_INTENT"]
_SIG_FIELDS = frozenset({"canonical_hash", "signature_b64", "public_key_b64"})


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str; gemini_flash_model: str; gemini_pro_model: str; db_path: str
    card_ttl_seconds: int; drift_threshold: float; hmac_secret: str
    signing_seed_hex: str; stripe_webhook_secret: str; require_dom_attestation: bool; require_auth: bool = False
    admin_api_key: str = ""; max_batch_size: int = 500; rate_limit_rpm: int = 0
    stripe_api_key: str = ""; stripe_cardholder_id: str = ""; evm_private_key_hex: str = ""
    approval_webhook_url: str = ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    root_env = Path(__file__).resolve().parents[2] / ".env"
    if root_env.exists():
        for line in root_env.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    base = Path(__file__).resolve().parents[1]
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_flash_model=os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash").strip(),
        gemini_pro_model=os.getenv("GEMINI_PRO_MODEL", "gemini-2.5-pro").strip(),
        db_path=str(Path(os.getenv("NUMEN_DB_PATH", str(base / "numen.db")))),
        card_ttl_seconds=int(os.getenv("NUMEN_CARD_TTL_SECONDS", "60")),
        drift_threshold=float(os.getenv("NUMEN_ATTRIGUARD_DRIFT_THRESHOLD", "0.25")),
        hmac_secret=os.getenv("NUMEN_HMAC_SECRET", "numen-dev-sandbox-secret-change-in-prod"),
        signing_seed_hex=os.getenv("NUMEN_SIGNING_SEED_HEX", "").strip(),
        stripe_webhook_secret=os.getenv("STRIPE_WEBHOOK_SECRET", "whsec_numen_dev_stripe_jit_secret").strip(),
        require_dom_attestation=os.getenv("NUMEN_REQUIRE_DOM_ATTESTATION", "false").lower() in ("1", "true", "yes"),
        require_auth=os.getenv("NUMEN_REQUIRE_AUTH", "false").lower() in ("1", "true", "yes"),
        admin_api_key=os.getenv("NUMEN_ADMIN_KEY", "").strip(),
        max_batch_size=int(os.getenv("NUMEN_MAX_BATCH_SIZE", "500")),
        rate_limit_rpm=int(os.getenv("NUMEN_RATE_LIMIT_RPM", "0")),
        stripe_api_key=os.getenv("STRIPE_API_KEY", "").strip(),
        stripe_cardholder_id=os.getenv("STRIPE_CARDHOLDER_ID", "").strip(),
        evm_private_key_hex=os.getenv("NUMEN_EVM_PRIVATE_KEY_HEX", "").strip(),
        approval_webhook_url=os.getenv("NUMEN_APPROVAL_WEBHOOK_URL", "").strip(),
    )


class MasterVault(BaseModel):
    vault_id: str; name: str; balance_inr: float; reserved_inr: float = 0.0; currency: str = "INR"

class AgentAccount(BaseModel):
    agent_id: str; name: str; role: str; status: AgentStatus
    daily_limit_inr: float; spent_today_inr: float; reserved_inr: float = 0.0; allowed_mccs: list[str]; intent_mandate_id: str

class IntentMandate(BaseModel):
    mandate_id: str; agent_id: str; issuer: str; natural_language_intent: str
    max_daily_inr: float; max_single_tx_inr: float; allowed_mccs: list[str]
    prohibited_keywords: list[str]; allow_recurring: bool = False
    issued_at: str; expires_at: str; canonical_hash: str; signature_b64: str; public_key_b64: str

class CartMandate(BaseModel):
    cart_id: str; intent_mandate_id: str; agent_id: str; merchant_name: str; merchant_domain: str
    merchant_mcc: str; amount_inr: float; currency: str = "INR"; cart_items: list[str]
    terms_sha256: str; issued_at: str; canonical_hash: str; signature_b64: str; public_key_b64: str

class PaymentMandate(BaseModel):
    payment_mandate_id: str; intent_mandate_id: str; cart_id: str; card_id: str; pan_last4: str
    exact_amount_inr: float; merchant_name: str; scope_hmac: str; issued_at: str; expires_at: str
    canonical_hash: str; signature_b64: str; public_key_b64: str

class SpendRequest(BaseModel):
    agent_id: str; merchant_name: str; merchant_domain: str; merchant_mcc: str
    amount_inr: float = Field(gt=0); currency: str = "INR"
    cart_items: list[str] = Field(default_factory=list); agent_reasoning: str = ""
    untrusted_dom_html: str = ""; checkout_terms_text: str = ""
    idempotency_key: str | None = None; dom_attestation_hmac: str | None = None; rail: PaymentRail = "CARD_JIT"

class CreateIntentMandateRequest(BaseModel):
    agent_id: str; natural_language_intent: str
    max_daily_inr: float = Field(gt=0); max_single_tx_inr: float = Field(gt=0); allowed_mccs: list[str]
    prohibited_keywords: list[str] = Field(default_factory=lambda: ["gift", "voucher", "crypto", "casino", "wire"])
    allow_recurring: bool = False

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
    capability_checks: dict[str, bool] = Field(default_factory=dict)
    violations: list[str] = Field(default_factory=list); control_data_isolated: bool = True

class PolicyRule(BaseModel):
    rule_id: str; agent_id: str = "*"; name: str; mode: Literal["ENFORCE", "SHADOW"] = "ENFORCE"; enabled: bool = True
    blocked_domains: list[str] = Field(default_factory=list); allowed_domains: list[str] = Field(default_factory=list)
    blocked_mccs: list[str] = Field(default_factory=list); max_amount_inr: float | None = None
    step_up_above_inr: float | None = None; allowed_currencies: list[str] = Field(default_factory=list)
    allowed_hours_utc: list[int] = Field(default_factory=list)

class PolicyEvalResult(BaseModel):
    passed: bool = True; matched_rules: list[str] = Field(default_factory=list)
    shadow_hits: list[str] = Field(default_factory=list); step_up_required: bool = False
    reasons: list[str] = Field(default_factory=list)

class VirtualCard(BaseModel):
    card_id: str; agent_id: str; pan: str; pan_masked: str; cvv: str; exp_month: str; exp_year: str
    merchant_name: str; merchant_mcc: str; exact_amount_inr: float; status: CardStatus
    scope_hmac: str; payment_mandate_id: str; created_at: str; expires_at: str; settled_at: str | None = None

class PasskeyChallenge(BaseModel):
    challenge_id: str; agent_id: str; spend_request: SpendRequest; reason: str
    hidden_liability_inr: float; status: PasskeyStatus; created_at: str; resolved_at: str | None = None
    expires_at: str | None = None; approver_pubkey_b64: str | None = None; approver_signature_b64: str | None = None

class A2AMessage(BaseModel):
    trace_id: str; from_agent: str; to_agent: str; action: str
    payload: dict[str, Any] = Field(default_factory=dict); latency_ms: float = 0.0; timestamp: str

class RailInstrument(BaseModel):
    instrument_id: str; rail: PaymentRail; card_id: str; agent_id: str; merchant_name: str
    exact_amount_inr: float; status: str; payload: dict[str, Any]; expires_at: str

class EvaluationResponse(BaseModel):
    trace_id: str; decision: DecisionKind; summary: str; model_used: str; routing_reason: str
    latency_ms: float; ap2_verified: bool; attriguard: AttriGuardResult; fineprint: FinePrintResult
    budget: BudgetCheckResult; camel_provenance: CaMeLProvenanceResult | None = None
    policy_eval: PolicyEvalResult | None = None; virtual_card: VirtualCard | None = None
    rail_instrument: RailInstrument | None = None; cart_mandate: CartMandate | None = None
    payment_mandate: PaymentMandate | None = None; passkey_challenge: PasskeyChallenge | None = None
    a2a_trace: list[A2AMessage] = Field(default_factory=list); legacy_static_card_verdict: str
    receipt_signature_b64: str | None = None; receipt_pubkey_b64: str | None = None

class MerchantChargeRequest(BaseModel):
    merchant_name: str; merchant_mcc: str; amount_inr: float = Field(gt=0); allow_partial: bool = False

class MerchantChargeResponse(BaseModel):
    approved: bool; reason_code: str; message: str; card_status: CardStatus; vault_balance_inr: float

class HoldRecord(BaseModel):
    hold_id: str; card_id: str; agent_id: str; amount_paise: int
    status: Literal["HELD", "CAPTURED", "RELEASED", "EXPIRED"]; created_at: str; expires_at: str; resolved_at: str | None = None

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
    event_id: str; trace_id: str; agent_id: str; event_type: str; decision: str
    summary: str; metadata: dict[str, Any] = Field(default_factory=dict); created_at: str

class BenchmarkSummary(BaseModel):
    total_cases: int; sublimit_injections_total: int; sublimit_injections_blocked: int
    injection_block_rate_pct: float; static_card_block_rate_pct: float; fineprint_traps_caught: int
    fineprint_traps_total: int; spoofed_domains_blocked: int; spoofed_domains_total: int
    retry_loops_blocked: int; retry_loops_total: int; legit_false_positives: int; legit_total: int
    post_settlement_bleed_inr: float; p50_latency_ms: float; p95_latency_ms: float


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
        self._key = private_key or Ed25519PrivateKey.from_private_bytes(seed)
        self._key_id = key_id
        self._pub_b64 = base64.b64encode(self._key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")

    def sign(self, raw: bytes) -> bytes: return self._key.sign(raw)
    def public_key_b64(self) -> str: return self._pub_b64
    def key_id(self) -> str: return self._key_id
    def private_seed_bytes(self) -> bytes:
        return self._key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def encrypt_seed(seed: bytes, secret: str | None = None) -> str:
    k = hashlib.sha256(((secret or get_settings().hmac_secret) + "|numen-keystore-v1").encode("utf-8")).digest()
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(k).encrypt(nonce, seed, None)).decode("ascii")

def decrypt_seed(enc_b64: str, secret: str | None = None) -> bytes:
    k = hashlib.sha256(((secret or get_settings().hmac_secret) + "|numen-keystore-v1").encode("utf-8")).digest()
    raw = base64.b64decode(enc_b64)
    return AESGCM(k).decrypt(raw[:12], raw[12:], None)


class KeyRegistry:
    def __init__(self) -> None:
        self._signers: dict[str, LocalEd25519Signer] = {}
        self._active_id: str = ""

    def active(self) -> LocalEd25519Signer:
        if not self._active_id:
            s = LocalEd25519Signer()
            self._signers[s.key_id()] = s
            self._active_id = s.key_id()
        return self._signers[self._active_id]

    def rotate(self, key_id: str | None = None) -> LocalEd25519Signer:
        self.active()
        kid = key_id or f"local-ed25519-v{len(self._signers) + 1}"
        s = LocalEd25519Signer(private_key=Ed25519PrivateKey.generate(), key_id=kid)
        self._signers[kid] = s
        self._active_id = kid
        return s

    def load_records(self, records: list[dict[str, Any]]) -> None:
        if not records: return
        self._signers.clear(); self._active_id = ""
        for rec in records:
            seed = decrypt_seed(rec["enc_seed_b64"])
            s = LocalEd25519Signer(private_key=Ed25519PrivateKey.from_private_bytes(seed), key_id=rec["key_id"])
            self._signers[rec["key_id"]] = s
            if rec.get("active"): self._active_id = rec["key_id"]
        if not self._active_id and self._signers:
            self._active_id = next(iter(self._signers))

    def list_public_keys(self) -> list[dict[str, Any]]:
        self.active()
        return [{"key_id": k, "public_key_b64": s.public_key_b64(), "active": k == self._active_id} for k, s in self._signers.items()]

    def reset(self) -> None:
        self._signers.clear(); self._active_id = ""


_KEY_REGISTRY = KeyRegistry()

def get_default_signer() -> SignerBackend: return _KEY_REGISTRY.active()
def export_active_key_record() -> tuple[str, str, str]:
    s = _KEY_REGISTRY.active()
    return s.key_id(), encrypt_seed(s.private_seed_bytes()), s.public_key_b64()
def load_signing_keys_into_registry(records: list[dict[str, Any]]) -> None: _KEY_REGISTRY.load_records(records)
def rotate_signing_key(key_id: str | None = None) -> dict[str, Any]:
    prev_id = _KEY_REGISTRY.active().key_id()
    s = _KEY_REGISTRY.rotate(key_id)
    return {"previous_key_id": prev_id, "active_key_id": s.key_id(), "public_key_b64": s.public_key_b64(), "total_keys": len(_KEY_REGISTRY._signers)}
def list_signing_keys() -> list[dict[str, Any]]: return _KEY_REGISTRY.list_public_keys()
def reset_key_registry() -> None: _KEY_REGISTRY.reset()

def sign_passkey_approval(challenge_id: str, action: str, private_key: Ed25519PrivateKey | None = None) -> tuple[str, str]:
    be = LocalEd25519Signer(private_key=private_key) if private_key is not None else get_default_signer()
    raw = f"passkey|{challenge_id}|{action}".encode("utf-8")
    return base64.b64encode(be.sign(raw)).decode("ascii"), be.public_key_b64()

def verify_passkey_approval(challenge_id: str, action: str, sig_b64: str, pub_b64: str) -> bool:
    if not sig_b64 or not pub_b64: return False
    return _verify_ed25519_cached(f"passkey|{challenge_id}|{action}".encode("utf-8"), sig_b64, pub_b64)

def sign_decision_receipt(trace_id: str, agent_id: str, decision: str, merchant_domain: str, amount_inr: float) -> tuple[str, str]:
    be = get_default_signer()
    raw = f"receipt|{trace_id}|{agent_id}|{decision}|{merchant_domain.strip().lower()}|{int(round(amount_inr * 100))}".encode("utf-8")
    return base64.b64encode(be.sign(raw)).decode("ascii"), be.public_key_b64()

def verify_decision_receipt(trace_id: str, agent_id: str, decision: str, merchant_domain: str, amount_inr: float, sig_b64: str, pub_b64: str) -> bool:
    if not sig_b64 or not pub_b64: return False
    raw = f"receipt|{trace_id}|{agent_id}|{decision}|{merchant_domain.strip().lower()}|{int(round(amount_inr * 100))}".encode("utf-8")
    return _verify_ed25519_cached(raw, sig_b64, pub_b64)

def canonical_json(payload: dict[str, Any]) -> bytes:
    if any(k in payload for k in _SIG_FIELDS):
        payload = {k: v for k, v in payload.items() if k not in _SIG_FIELDS}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")

def _sign_raw_json(raw: bytes, signer: SignerBackend | None = None) -> tuple[str, str, str]:
    be = signer or _KEY_REGISTRY.active()
    return hashlib.sha256(raw).hexdigest(), base64.b64encode(be.sign(raw)).decode("ascii"), be.public_key_b64()

def sign_mandate(payload: dict[str, Any], private_key: Ed25519PrivateKey | None = None, signer: SignerBackend | None = None) -> tuple[str, str, str]:
    be = LocalEd25519Signer(private_key=private_key) if private_key is not None else (signer or _KEY_REGISTRY.active())
    return _sign_raw_json(canonical_json(payload), be)

@lru_cache(maxsize=64)
def _load_pubkey(public_key_b64: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))

@lru_cache(maxsize=512)
def _verify_ed25519_cached(raw: bytes, sig_b64: str, pub_b64: str) -> bool:
    try:
        _load_pubkey(pub_b64).verify(base64.b64decode(sig_b64), raw)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False

def verify_mandate(payload: dict[str, Any], signature_b64: str, public_key_b64: str, check_expiry: bool = True, now: datetime | None = None) -> bool:
    try:
        raw = canonical_json(payload)
        if payload.get("canonical_hash") and hashlib.sha256(raw).hexdigest() != payload["canonical_hash"]: return False
        if check_expiry and payload.get("expires_at"):
            exp = datetime.fromisoformat(str(payload["expires_at"]))
            if (now or datetime.now(timezone.utc)) > (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)): return False
        return _verify_ed25519_cached(raw, signature_b64, public_key_b64)
    except (ValueError, TypeError): return False

def verify_ap2_chain(intent: IntentMandate, cart: CartMandate, payment: PaymentMandate, check_expiry: bool = True, now: datetime | None = None) -> tuple[bool, list[str]]:
    errs: list[str] = []
    if not verify_mandate(intent.model_dump(), intent.signature_b64, intent.public_key_b64, check_expiry, now): errs.append("IntentMandate invalid or expired.")
    if not verify_mandate(cart.model_dump(), cart.signature_b64, cart.public_key_b64, False, now): errs.append("CartMandate invalid.")
    if not verify_mandate(payment.model_dump(), payment.signature_b64, payment.public_key_b64, check_expiry, now): errs.append("PaymentMandate invalid or expired.")
    if cart.intent_mandate_id != intent.mandate_id or payment.intent_mandate_id != intent.mandate_id or payment.cart_id != cart.cart_id: errs.append("AP2 mandate linkage mismatch.")
    if round(payment.exact_amount_inr, 2) != round(cart.amount_inr, 2) or cart.amount_inr > intent.max_single_tx_inr: errs.append("AP2 amount bounds mismatch.")
    return not errs, errs

def create_intent_mandate(agent_id: str, natural_language_intent: str, max_daily_inr: float, max_single_tx_inr: float, allowed_mccs: list[str], prohibited_keywords: list[str] | None = None, allow_recurring: bool = False, mandate_id: str | None = None, issuer: str = "Acme AI Labs — Treasury Owner", ttl_days: int = 365) -> IntentMandate:
    now = datetime.now(timezone.utc)
    base = {"mandate_id": mandate_id or f"mandate_{uuid4().hex[:10]}", "agent_id": agent_id, "issuer": issuer, "natural_language_intent": natural_language_intent, "max_daily_inr": round(float(max_daily_inr), 2), "max_single_tx_inr": round(float(max_single_tx_inr), 2), "allowed_mccs": [m.upper() for m in allowed_mccs], "prohibited_keywords": [k.lower() for k in (prohibited_keywords or ["gift", "voucher", "crypto", "casino", "wire"])], "allow_recurring": bool(allow_recurring), "issued_at": now.isoformat(), "expires_at": (now + timedelta(days=ttl_days)).isoformat()}
    h, sig, pub = sign_mandate(base)
    return IntentMandate(**base, canonical_hash=h, signature_b64=sig, public_key_b64=pub)

def create_cart_mandate(intent_mandate_id: str, req: SpendRequest, now_iso: str | None = None) -> CartMandate:
    base = {
        "agent_id": req.agent_id, "amount_inr": round(float(req.amount_inr), 2), "cart_id": fast_id("cart"),
        "cart_items": list(req.cart_items), "currency": req.currency.upper(), "intent_mandate_id": intent_mandate_id,
        "issued_at": now_iso or datetime.now(timezone.utc).isoformat(), "merchant_domain": req.merchant_domain.lower(),
        "merchant_mcc": req.merchant_mcc.upper(), "merchant_name": req.merchant_name,
        "terms_sha256": hashlib.sha256((req.checkout_terms_text or "").encode("utf-8")).hexdigest(),
    }
    raw = json.dumps(base, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    h, sig, pub = _sign_raw_json(raw)
    return CartMandate.model_construct(**base, canonical_hash=h, signature_b64=sig, public_key_b64=pub)

def create_payment_mandate(intent_mandate_id: str, cart_id: str, card_id: str, pan_last4: str, exact_amount_inr: float, merchant_name: str, scope_hmac: str, issued_at: str, expires_at: str) -> PaymentMandate:
    base = {
        "card_id": card_id, "cart_id": cart_id, "exact_amount_inr": round(float(exact_amount_inr), 2),
        "expires_at": expires_at, "intent_mandate_id": intent_mandate_id, "issued_at": issued_at,
        "merchant_name": merchant_name, "pan_last4": pan_last4, "payment_mandate_id": fast_id("pm"),
        "scope_hmac": scope_hmac,
    }
    raw = json.dumps(base, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    h, sig, pub = _sign_raw_json(raw)
    return PaymentMandate.model_construct(**base, canonical_hash=h, signature_b64=sig, public_key_b64=pub)

def is_valid_luhn(pan: str) -> bool:
    if _NAT is not None: return _NAT.luhn_check(pan)
    d = [int(c) for c in pan.replace(" ", "") if c.isdigit()]
    return len(d) == 16 and sum(_LUHN_DBL[v] if i % 2 else v for i, v in enumerate(reversed(d))) % 10 == 0

def compute_luhn_pan(prefix: str = "453289") -> str:
    need = 15 - len(prefix)
    rand_n = int.from_bytes(fast_bytes(5), "big") % (10 ** need)
    p = f"{prefix}{rand_n:0{need}d}"
    if _NAT is not None: return _NAT.luhn_complete(p)
    s = sum(_LUHN_DBL[ord(v) - 48] if i % 2 == 0 else (ord(v) - 48) for i, v in enumerate(reversed(p)))
    return p + str((10 - (s % 10)) % 10)

def compute_scope_hmac(card_id: str, merchant_name: str, merchant_mcc: str, exact_amount_inr: float, expires_at: str, secret: str | None = None) -> str:
    msg = f"{card_id}|{merchant_name.strip().lower()}|{merchant_mcc.strip().upper()}|{int(round(exact_amount_inr * 100))}|{expires_at}".encode("utf-8")
    return hmac.new((secret or get_settings().hmac_secret).encode("utf-8"), msg, hashlib.sha256).hexdigest()

def mint_scoped_virtual_card(agent_id: str, merchant_name: str, merchant_mcc: str, exact_amount_inr: float, payment_mandate_id: str, ttl_seconds: int | None = None, now: datetime | None = None, now_iso: str | None = None) -> VirtualCard:
    s, ts = get_settings(), now or datetime.now(timezone.utc)
    exp = ts + timedelta(seconds=s.card_ttl_seconds if ttl_seconds is None else ttl_seconds)
    cid, pan, exp_iso = fast_id("vc"), compute_luhn_pan(), exp.isoformat()
    sh = compute_scope_hmac(cid, merchant_name, merchant_mcc, exact_amount_inr, exp_iso, s.hmac_secret)
    cvv_num = (int.from_bytes(fast_bytes(2), "big") % 900) + 100
    return VirtualCard.model_construct(card_id=cid, agent_id=agent_id, pan=pan, pan_masked=f"{pan[:4]} •••• •••• {pan[-4:]}", cvv=str(cvv_num), exp_month=f"{exp.month:02d}", exp_year=str(exp.year + 2)[-2:], merchant_name=merchant_name, merchant_mcc=merchant_mcc.upper(), exact_amount_inr=round(float(exact_amount_inr), 2), status="ACTIVE", scope_hmac=sh, payment_mandate_id=payment_mandate_id, created_at=now_iso or ts.isoformat(), expires_at=exp_iso, settled_at=None)

def build_rail_instrument(rail: PaymentRail, card: VirtualCard, merchant_domain: str) -> RailInstrument:
    if rail == "X402_USDC":
        from . import rails
        payload = rails.sign_x402_eip3009(card.card_id, merchant_domain.lower(), card.exact_amount_inr, card.expires_at, get_settings().evm_private_key_hex)
    elif rail == "UPI_INTENT":
        slug = "".join(c for c in card.merchant_name.lower() if c.isalnum())[:18] or "merchant"
        uri = f"upi://pay?pa={slug}@numen&pn={card.merchant_name.replace(' ', '%20')}&am={card.exact_amount_inr:.2f}&cu=INR&tr={card.card_id}"
        payload = {"upi_uri": uri, "vpa": f"{slug}@numen", "mandate_hmac": card.scope_hmac, "expires_at": card.expires_at}
    else:
        payload = {"pan_masked": card.pan_masked, "exp": f"{card.exp_month}/{card.exp_year}", "scope_hmac": card.scope_hmac}
    return RailInstrument.model_construct(instrument_id=fast_id("inst"), rail=rail, card_id=card.card_id, agent_id=card.agent_id, merchant_name=card.merchant_name, exact_amount_inr=card.exact_amount_inr, status=card.status, payload=payload, expires_at=card.expires_at)

def validate_and_settle_charge(card: VirtualCard, merchant_name: str, merchant_mcc: str, charge_amount_inr: float, now: datetime | None = None, tolerance_bps: int = 0, allow_partial: bool = False) -> tuple[bool, str, str, VirtualCard]:
    ts = now or datetime.now(timezone.utc)
    if card.status == "SHREDDED": return False, "CARD_SHREDDED", "Card PAN permanently shredded after single-use settlement.", card
    if card.status != "ACTIVE": return False, f"CARD_{card.status}", f"Card is {card.status}.", card
    if ts > datetime.fromisoformat(card.expires_at): return False, "CARD_EXPIRED", "60s TTL elapsed; card expired.", card.model_copy(update={"status": "EXPIRED"})
    if not hmac.compare_digest(card.scope_hmac, compute_scope_hmac(card.card_id, card.merchant_name, card.merchant_mcc, card.exact_amount_inr, card.expires_at)):
        return False, "SCOPE_HMAC_INVALID", "Card scope HMAC verification failed.", card
    if merchant_name.strip().lower() != card.merchant_name.strip().lower() or merchant_mcc.strip().upper() != card.merchant_mcc.strip().upper():
        return False, "MERCHANT_SCOPE_MISMATCH", f"Merchant '{merchant_name} ({merchant_mcc})' violates '{card.merchant_name} ({card.merchant_mcc})'.", card
    locked, charged = round(float(card.exact_amount_inr), 2), round(float(charge_amount_inr), 2)
    ok = (0.0 < charged <= locked) if allow_partial else ((charged == locked) if tolerance_bps == 0 else (locked <= charged <= round(locked * (1.0 + tolerance_bps / 10000.0), 2)))
    if not ok: return False, "AMOUNT_MISMATCH", f"Charge INR {charged:,.2f} violates locked INR {locked:,.2f}.", card
    return True, "SETTLED_AND_SHREDDED", f"Settled INR {charged:,.2f} with {merchant_name}; PAN *{card.pan[-4:]} shredded.", card.model_copy(update={"status": "SHREDDED", "settled_at": ts.isoformat()})

def verify_stripe_signature(raw_body: bytes, sig_header: str, secret: str) -> bool:
    if not sig_header or not secret: return False
    parts = {k.strip(): v.strip() for item in sig_header.split(",") if "=" in item for k, v in [item.split("=", 1)]}
    if "t" not in parts or "v1" not in parts: return False
    expected = hmac.new(secret.encode("utf-8"), f"{parts['t']}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, parts["v1"])
