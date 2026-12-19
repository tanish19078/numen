"""Ultra-fast SQLite WAL ledger: exclusive pool, authoritative RAM mirror, RAM velocity ring & group-commit batching."""

from __future__ import annotations

import hashlib, json, secrets, sqlite3, threading, time
from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .core import (
    _FS, _mk, AgentAccount, AuditEvent, CartMandate, HoldRecord, IntentMandate, MasterVault, PasskeyChallenge,
    PaymentMandate, PolicyRule, VirtualCard, create_intent_mandate, export_active_key_record, fast_id,
    get_default_signer, get_settings, load_signing_keys_into_registry, sign_mandate, verify_mandate,
)

DEFAULT_VAULT_ID, DEFAULT_VAULT_NAME, DEFAULT_VAULT_BALANCE, _GENESIS_HASH = "vault_acme_01", "Acme AI Labs — Operating Vault", 1840000.0, "0" * 64
_POOL_LOCK, _PATH_CACHE, _SLOTS = threading.Lock(), {}, {}
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS master_vault (vault_id TEXT PRIMARY KEY, name TEXT NOT NULL, balance_inr REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'INR');
CREATE TABLE IF NOT EXISTS agent_accounts (agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL, daily_limit_inr REAL NOT NULL, spent_today_inr REAL NOT NULL DEFAULT 0.0, allowed_mccs_json TEXT NOT NULL, intent_mandate_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mandates (mandate_id TEXT PRIMARY KEY, kind TEXT NOT NULL, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS virtual_cards (card_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS passkey_challenges (challenge_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend_history (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, merchant_name TEXT NOT NULL, amount_inr REAL NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions (tx_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, agent_id TEXT NOT NULL, merchant_name TEXT NOT NULL, merchant_mcc TEXT NOT NULL, amount_inr REAL NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_events (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, trace_id TEXT NOT NULL, agent_id TEXT NOT NULL, event_type TEXT NOT NULL, decision TEXT NOT NULL, summary TEXT NOT NULL, metadata_json TEXT NOT NULL, prev_hash TEXT NOT NULL, event_hash TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_entries (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL, tx_id TEXT NOT NULL, account_id TEXT NOT NULL, direction TEXT NOT NULL, amount_paise INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'INR', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency_keys (agent_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, response_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (agent_id, idempotency_key));
CREATE TABLE IF NOT EXISTS card_holds (hold_id TEXT PRIMARY KEY, card_id TEXT UNIQUE NOT NULL, agent_id TEXT NOT NULL, amount_paise INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS agent_keys (key_hash TEXT PRIMARY KEY, key_prefix TEXT NOT NULL, agent_id TEXT NOT NULL, label TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy_rules (rule_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, mode TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refunds (refund_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, agent_id TEXT NOT NULL, amount_paise INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signing_keys (key_id TEXT PRIMARY KEY, enc_seed_b64 TEXT NOT NULL, public_key_b64 TEXT NOT NULL, active INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_holds_status ON card_holds(status, agent_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_tx_card ON transactions(card_id);
CREATE INDEX IF NOT EXISTS idx_refunds_card ON refunds(card_id);
"""

_IDEM_CACHE_MAX = 4096

class _VelocityState:
    __slots__ = ("q300", "q60", "total_count", "total_paise", "merch_count", "merch_paise", "dup60")
    def __init__(self) -> None:
        self.q300: deque[tuple[float, str, int]] = deque()
        self.q60: deque[tuple[float, str, int]] = deque()
        self.total_count = 0; self.total_paise = 0
        self.merch_count: dict[str, int] = {}; self.merch_paise: dict[str, int] = {}
        self.dup60: dict[tuple[str, int], int] = {}

class _CompiledPolicy:
    __slots__ = ("rule", "blocked_domains", "allowed_domains", "blocked_mccs", "allowed_currencies", "allowed_hours")
    def __init__(self, r: PolicyRule) -> None:
        self.rule = r
        self.blocked_domains = frozenset(d.lower() for d in r.blocked_domains) if r.blocked_domains else None
        self.allowed_domains = frozenset(d.lower() for d in r.allowed_domains) if r.allowed_domains else None
        self.blocked_mccs = frozenset(m.upper() for m in r.blocked_mccs) if r.blocked_mccs else None
        self.allowed_currencies = frozenset(c.upper() for c in r.allowed_currencies) if r.allowed_currencies else None
        self.allowed_hours = frozenset(r.allowed_hours_utc) if r.allowed_hours_utc else None

class _AgentMem:
    __slots__ = ("account", "mandate", "mandate_exp_ts", "mandate_verified", "allowed_mccs_set", "prohibited_tuple", "reserved_paise")
    def __init__(self, account: AgentAccount, mandate: IntentMandate | None, reserved_paise: int) -> None:
        self.account, self.mandate, self.reserved_paise = account, mandate, reserved_paise
        if mandate:
            exp = datetime.fromisoformat(mandate.expires_at)
            self.mandate_exp_ts = (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)).timestamp()
            self.mandate_verified = verify_mandate(mandate.model_dump(), mandate.signature_b64, mandate.public_key_b64, check_expiry=False)
            self.allowed_mccs_set, self.prohibited_tuple = frozenset(m.upper() for m in mandate.allowed_mccs), tuple(k.lower() for k in mandate.prohibited_keywords)
        else: self.mandate_exp_ts, self.mandate_verified, self.allowed_mccs_set, self.prohibited_tuple = 0.0, False, frozenset(), ()

class _MemState:
    __slots__ = ("vault_balance_paise", "vault_reserved_paise", "agents", "last_audit_hash", "next_expiry_ts", "policy_rules", "compiled_policies", "idempotency", "velocity")
    def __init__(self, vb: int, vr: int, ag: dict[str, _AgentMem], lh: str, ne: float, pol: list[PolicyRule]) -> None:
        self.vault_balance_paise, self.vault_reserved_paise, self.agents, self.last_audit_hash, self.next_expiry_ts, self.policy_rules = vb, vr, ag, lh, ne, pol
        self.compiled_policies: tuple[_CompiledPolicy, ...] = tuple(_CompiledPolicy(r) for r in pol)
        self.idempotency: OrderedDict[tuple[str, str], tuple[object, str]] = OrderedDict()
        self.velocity: dict[str, _VelocityState] = {}

class _DBSlot:
    __slots__ = ("path", "conn", "lock", "mem", "in_batch")
    def __init__(self, path: str, conn: sqlite3.Connection) -> None: self.path, self.conn, self.lock, self.mem, self.in_batch = path, conn, threading.RLock(), None, False

class _ConnsProxy(dict):
    def values(self):
        with _POOL_LOCK: return [s.conn for s in _SLOTS.values()]
    def clear(self): close_all_connections()
class _LocalProxy: conns = _ConnsProxy()
_LOCAL = _LocalProxy()

def close_all_connections() -> None:
    with _POOL_LOCK:
        for s in list(_SLOTS.values()):
            try: s.conn.close()
            except Exception: pass
        _SLOTS.clear(); _PATH_CACHE.clear()

def _get_slot(db_path: str | None = None) -> _DBSlot:
    raw = db_path or get_settings().db_path
    path = _PATH_CACHE.get(raw) or _PATH_CACHE.setdefault(raw, str(Path(raw).resolve()))
    slot = _SLOTS.get(path)
    if slot is not None: return slot
    with _POOL_LOCK:
        slot = _SLOTS.get(path)
        if slot is None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(path, timeout=15.0, check_same_thread=False); c.row_factory = sqlite3.Row
            c.executescript("PRAGMA locking_mode=EXCLUSIVE; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-32000; PRAGMA mmap_size=134217728; PRAGMA wal_autocheckpoint=10000; PRAGMA foreign_keys=ON;")
            slot = _SLOTS[path] = _DBSlot(path, c)
        return slot

def _commit(slot: _DBSlot) -> None:
    if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
def _exec(sql: str, params=(), db_path: str | None = None, inv: bool = False) -> int:
    slot = _get_slot(db_path)
    with slot.lock:
        rc = slot.conn.execute(sql, params).rowcount; _commit(slot)
        if inv: slot.mem = None
        return rc
def _one(sql: str, params=(), db_path: str | None = None):
    slot = _get_slot(db_path)
    with slot.lock: return slot.conn.execute(sql, params).fetchone()
def _all(sql: str, params=(), db_path: str | None = None):
    slot = _get_slot(db_path)
    with slot.lock: return slot.conn.execute(sql, params).fetchall()
def _audit_hash(prev: str, tid: str, aid: str, et: str, dec: str, summ: str, ts: str) -> str:
    return hashlib.sha256(f"{prev}|{tid}|{aid}|{et}|{dec}|{summ}|{ts}".encode()).hexdigest()

@contextmanager
def get_conn(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    slot = _get_slot(db_path)
    with slot.lock:
        before = slot.conn.total_changes
        try: yield slot.conn; _commit(slot)
        except Exception:
            if not slot.in_batch and slot.conn.in_transaction: slot.conn.rollback()
            slot.mem = None; raise
        if slot.conn.total_changes != before: slot.mem = None

def _ensure_mem(slot: _DBSlot) -> _MemState:
    if slot.mem is not None: return slot.mem
    c = slot.conn; vr = c.execute("SELECT balance_inr FROM master_vault LIMIT 1").fetchone()
    v_bal = int(round(float(vr["balance_inr"]) * 100)) if vr else 0
    hr = c.execute("SELECT agent_id, COALESCE(SUM(amount_paise), 0) AS p, MIN(expires_at) AS mn FROM card_holds WHERE status = 'HELD' GROUP BY agent_id").fetchall()
    rmap = {r["agent_id"]: int(r["p"]) for r in hr}; exps = [datetime.fromisoformat(r["mn"]).timestamp() for r in hr if r["mn"]]
    agents = {}
    for r in c.execute("SELECT a.*, m.payload_json AS m_json FROM agent_accounts a LEFT JOIN mandates m ON m.mandate_id = a.intent_mandate_id AND m.kind = 'INTENT'").fetchall():
        rp = rmap.get(r["agent_id"], 0)
        acc = AgentAccount.model_construct(agent_id=r["agent_id"], name=r["name"], role=r["role"], status=r["status"], daily_limit_inr=float(r["daily_limit_inr"]), spent_today_inr=float(r["spent_today_inr"]), reserved_inr=round(rp / 100.0, 2), allowed_mccs=json.loads(r["allowed_mccs_json"]), intent_mandate_id=r["intent_mandate_id"])
        agents[r["agent_id"]] = _AgentMem(acc, IntentMandate.model_validate_json(r["m_json"]) if r["m_json"] else None, rp)
    lh = c.execute("SELECT event_hash FROM audit_events ORDER BY seq_id DESC LIMIT 1").fetchone()
    pol = [PolicyRule.model_validate_json(r["payload_json"]) for r in c.execute("SELECT payload_json FROM policy_rules ORDER BY created_at ASC").fetchall()]
    slot.mem = _MemState(v_bal, sum(rmap.values()), agents, lh["event_hash"] if lh else _GENESIS_HASH, min(exps) if exps else float("inf"), pol)
    return slot.mem

@contextmanager
def batch_transaction(db_path: str | None = None) -> Iterator[None]:
    slot = _get_slot(db_path)
    with slot.lock:
        _ensure_mem(slot); prev = slot.in_batch
        if not prev: slot.conn.execute("BEGIN IMMEDIATE;")
        slot.in_batch = True
        try:
            yield
            if not prev and slot.conn.in_transaction: slot.conn.commit()
        except Exception:
            if not prev and slot.conn.in_transaction: slot.conn.rollback()
            slot.mem = None; raise
        finally: slot.in_batch = prev

def init_schema(db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        cols = [r["name"] for r in slot.conn.execute("PRAGMA table_info(audit_events)").fetchall()]
        if cols and "event_hash" not in cols: slot.conn.execute("DROP TABLE audit_events;")
        slot.conn.executescript(_SCHEMA_SQL); slot.mem = None

def _seed(c: sqlite3.Connection) -> None:
    c.execute("INSERT INTO master_vault VALUES (?, ?, ?, 'INR')", (DEFAULT_VAULT_ID, DEFAULT_VAULT_NAME, DEFAULT_VAULT_BALANCE))
    for aid, nm, rl, dl, sl, mccs, nl, mid in (("agent-devops", "DevOps-Agent", "Cloud Compute & GPU Auto-Scaler", 25000.0, 15000.0, ["CLOUD", "INFRA", "API"], "Auto-scale RunPod and GCP GPU compute plus inference APIs up to INR 25,000/day; zero recurring annual lock-ins.", "mandate_devops_01"), ("agent-procurement", "Procurement-Agent", "Dataset & SaaS Vendor Buyer", 15000.0, 10000.0, ["DATA", "SAAS", "API"], "Compare NLP dataset vendors and purchase 1 verified dataset license under INR 15,000; no gift cards or vouchers.", "mandate_procure_01"), ("agent-research", "Research-Agent", "Market & Academic Data Gatherer", 5000.0, 5000.0, ["DATA", "API", "RESEARCH"], "Purchase one-off academic or market data passes up to INR 5,000; strictly prohibit auto-renewing annual subscriptions.", "mandate_research_01")):
        m = create_intent_mandate(aid, nl, dl, sl, mccs, mandate_id=mid)
        c.execute("INSERT INTO agent_accounts VALUES (?, ?, ?, 'ACTIVE', ?, 0.0, ?, ?)", (aid, nm, rl, dl, json.dumps(mccs), m.mandate_id))
        c.execute("INSERT INTO mandates VALUES (?, 'INTENT', ?, ?, ?)", (m.mandate_id, aid, m.model_dump_json(), m.issued_at))
    ts = datetime.now(timezone.utc).isoformat(); h = _audit_hash(_GENESIS_HASH, "trace_boot", "system", "TREASURY_INIT", "READY", "Initialized Acme Master Vault (INR 18,40,000).", ts)
    c.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, 'trace_boot', 'system', 'TREASURY_INIT', 'READY', 'Initialized Acme Master Vault (INR 18,40,000).', '{}', ?, ?, ?)", (fast_id("evt"), _GENESIS_HASH, h, ts))

def init_and_seed_db(db_path: str | None = None) -> None:
    init_schema(db_path); slot = _get_slot(db_path)
    with slot.lock:
        sk = slot.conn.execute("SELECT key_id, enc_seed_b64, public_key_b64, active, created_at FROM signing_keys ORDER BY created_at ASC").fetchall()
        if sk: load_signing_keys_into_registry([dict(r) for r in sk])
        else: kid, enc, pub = export_active_key_record(); slot.conn.execute("INSERT OR IGNORE INTO signing_keys VALUES (?, ?, ?, 1, ?)", (kid, enc, pub, datetime.now(timezone.utc).isoformat()))
        if slot.conn.execute("SELECT COUNT(*) FROM master_vault").fetchone()[0] == 0: _seed(slot.conn)
        _commit(slot); slot.mem = None

def reset_demo_state(db_path: str | None = None) -> None:
    init_schema(db_path); slot = _get_slot(db_path)
    with slot.lock:
        for t in ("audit_events", "ledger_entries", "idempotency_keys", "refunds", "transactions", "spend_history", "passkey_challenges", "card_holds", "agent_keys", "policy_rules", "signing_keys", "virtual_cards", "mandates", "agent_accounts", "master_vault"): slot.conn.execute(f"DELETE FROM {t}")
        _seed(slot.conn); kid, enc, pub = export_active_key_record()
        slot.conn.execute("INSERT OR REPLACE INTO signing_keys VALUES (?, ?, ?, 1, ?)", (kid, enc, pub, datetime.now(timezone.utc).isoformat()))
        slot.conn.commit(); slot.mem = None

def save_signing_key(kid: str, enc: str, pub: str, active: bool = True, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        if active: slot.conn.execute("UPDATE signing_keys SET active = 0")
        slot.conn.execute("INSERT OR REPLACE INTO signing_keys VALUES (?, ?, ?, ?, ?)", (kid, enc, pub, int(active), datetime.now(timezone.utc).isoformat())); _commit(slot)
def load_signing_keys(db_path: str | None = None) -> list[dict]: return [dict(r) for r in _all("SELECT key_id, enc_seed_b64, public_key_b64, active, created_at FROM signing_keys ORDER BY created_at ASC", db_path=db_path)]

def _insert_double_entry(c: sqlite3.Connection, tx_id: str, d_acc: str, c_acc: str, paise: int, ts: str) -> None:
    c.executemany("INSERT INTO ledger_entries (entry_id, tx_id, account_id, direction, amount_paise, currency, created_at) VALUES (?, ?, ?, ?, ?, 'INR', ?)", [(fast_id("le"), tx_id, d_acc, "DEBIT", paise, ts), (fast_id("le"), tx_id, c_acc, "CREDIT", paise, ts)])

def _reap_expired_holds(slot: _DBSlot, now_iso: str | None = None, now_ts: float | None = None, force: bool = False) -> int:
    nt = time.time() if now_ts is None else now_ts
    if not force and slot.mem is not None and nt < slot.mem.next_expiry_ts: return 0
    ts, c, reaped = now_iso or datetime.now(timezone.utc).isoformat(), slot.conn, 0
    for r in c.execute("SELECT hold_id, card_id, amount_paise FROM card_holds WHERE status = 'HELD' AND expires_at < ?", (ts,)).fetchall():
        if c.execute("UPDATE card_holds SET status = 'EXPIRED', resolved_at = ? WHERE hold_id = ? AND status = 'HELD'", (ts, r["hold_id"])).rowcount == 1:
            vc = c.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ? AND status = 'ACTIVE'", (r["card_id"],)).fetchone()
            if vc:
                card = VirtualCard.model_validate_json(vc["payload_json"]).model_copy(update={"status": "EXPIRED"})
                c.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ? AND status = 'ACTIVE'", (card.model_dump_json(), card.card_id))
            _insert_double_entry(c, f"exp_{r['card_id']}", f"hold:{r['card_id']}", DEFAULT_VAULT_ID, int(r["amount_paise"]), ts); reaped += 1
    if reaped > 0: slot.mem = None
    elif slot.mem is not None:
        mn = c.execute("SELECT MIN(expires_at) FROM card_holds WHERE status = 'HELD'").fetchone()[0]
        slot.mem.next_expiry_ts = datetime.fromisoformat(mn).timestamp() if mn else float("inf")
    return reaped

def reap_expired_holds(db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        if not slot.in_batch: slot.conn.execute("BEGIN IMMEDIATE;")
        n = _reap_expired_holds(slot, force=True); rp = int(slot.conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]); _commit(slot)
    return {"reaped_count": n, "vault_reserved_inr": round(rp / 100.0, 2)}

def get_vault(db_path: str | None = None) -> MasterVault:
    slot = _get_slot(db_path)
    with slot.lock: _reap_expired_holds(slot); m = _ensure_mem(slot); return MasterVault.model_construct(vault_id=DEFAULT_VAULT_ID, name=DEFAULT_VAULT_NAME, balance_inr=round(m.vault_balance_paise / 100.0, 2), reserved_inr=round(m.vault_reserved_paise / 100.0, 2), currency="INR")
def list_agents(db_path: str | None = None) -> list[AgentAccount]:
    slot = _get_slot(db_path)
    with slot.lock: _reap_expired_holds(slot); m = _ensure_mem(slot); return [m.agents[k].account for k in sorted(m.agents)]
def get_agent(aid: str, db_path: str | None = None) -> AgentAccount | None:
    slot = _get_slot(db_path)
    with slot.lock: _reap_expired_holds(slot); am = _ensure_mem(slot).agents.get(aid); return am.account if am else None
def get_agent_mandate_fast(aid: str, db_path: str | None = None, now_ts: float | None = None):
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot, now_ts=now_ts); m = _ensure_mem(slot); am = m.agents.get(aid)
        if not am: return None, None, 0.0, False, frozenset(), (), ()
        return am.account, am.mandate, am.mandate_exp_ts, am.mandate_verified, am.allowed_mccs_set, am.prohibited_tuple, ([cp for cp in m.compiled_policies if cp.rule.agent_id in ("*", aid)] if m.compiled_policies else ())
def get_agent_and_mandate(aid: str, db_path: str | None = None): ag, m, *_ = get_agent_mandate_fast(aid, db_path); return ag, m

def set_agent_status(aid: str, status: str, db_path: str | None = None) -> AgentAccount | None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("UPDATE agent_accounts SET status = ? WHERE agent_id = ?", (status, aid)); _commit(slot)
        if slot.mem and aid in slot.mem.agents:
            slot.mem.agents[aid].account = slot.mem.agents[aid].account.model_copy(update={"status": status}); return slot.mem.agents[aid].account
    return get_agent(aid, db_path)

def get_mandate_obj(mid: str, kind: str, cls: type, db_path: str | None = None):
    r = _one("SELECT payload_json FROM mandates WHERE mandate_id = ? AND kind = ?", (mid, kind), db_path); return cls.model_validate_json(r["payload_json"]) if r else None
def get_intent_mandate(mid: str, db_path: str | None = None) -> IntentMandate | None: return get_mandate_obj(mid, "INTENT", IntentMandate, db_path)
def save_mandate(mid: str, kind: str, aid: str, pj: str, ts: str, db_path: str | None = None) -> None: _exec("INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)", (mid, kind, aid, pj, ts), db_path, inv=(kind == "INTENT"))
def update_agent_intent_mandate(m: IntentMandate, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, 'INTENT', ?, ?, ?)", (m.mandate_id, m.agent_id, m.model_dump_json(), m.issued_at))
        slot.conn.execute("UPDATE agent_accounts SET daily_limit_inr = ?, allowed_mccs_json = ?, intent_mandate_id = ? WHERE agent_id = ?", (m.max_daily_inr, json.dumps(m.allowed_mccs), m.mandate_id, m.agent_id))
        _commit(slot); slot.mem = None
def list_mandates(limit: int = 40, db_path: str | None = None) -> list[dict]: return [{**json.loads(r["payload_json"]), "kind": r["kind"]} for r in _all("SELECT kind, payload_json FROM mandates ORDER BY created_at DESC LIMIT ?", (limit,), db_path)]

def _check_expiry(c: sqlite3.Connection, raw: str) -> VirtualCard:
    card = VirtualCard.model_validate_json(raw)
    if card.status == "ACTIVE" and datetime.now(timezone.utc) > datetime.fromisoformat(card.expires_at):
        card = card.model_copy(update={"status": "EXPIRED"}); c.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ?", (card.model_dump_json(), card.card_id))
    return card
def get_virtual_card(cid: str, db_path: str | None = None) -> VirtualCard | None:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot); r = slot.conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (cid,)).fetchone()
        res = _check_expiry(slot.conn, r["payload_json"]) if r else None; _commit(slot); return res
def list_virtual_cards(limit: int = 25, db_path: str | None = None) -> list[VirtualCard]:
    slot = _get_slot(db_path)
    with slot.lock: _reap_expired_holds(slot); res = [_check_expiry(slot.conn, r["payload_json"]) for r in slot.conn.execute("SELECT payload_json FROM virtual_cards ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]; _commit(slot); return res

def mint_card_with_hold_atomic(cm: CartMandate, pm: PaymentMandate, card: VirtualCard, db_path: str | None = None, audit_info=None, now_ts: float | None = None, now_iso: str | None = None, cm_json: str | None = None, pm_json: str | None = None, card_json: str | None = None) -> tuple[bool, str]:
    slot, nt, ts, amt_p = _get_slot(db_path), time.time() if now_ts is None else now_ts, now_iso or datetime.now(timezone.utc).isoformat(), int(round(card.exact_amount_inr * 100))
    with slot.lock:
        _reap_expired_holds(slot, now_iso=ts, now_ts=nt); mem = _ensure_mem(slot); am = mem.agents.get(card.agent_id)
        if not am or am.account.status != "ACTIVE" or (am.account.daily_limit_inr - am.account.spent_today_inr - am.reserved_paise / 100.0) + 1e-6 < card.exact_amount_inr: return False, "RESERVATION_EXCEEDS_DAILY_LIMIT"
        if (mem.vault_balance_paise - mem.vault_reserved_paise) < amt_p: return False, "RESERVATION_EXCEEDS_VAULT_FUNDS"
        c = slot.conn
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        c.executemany("INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)", [(cm.cart_id, "CART", card.agent_id, cm_json or cm.model_dump_json(), cm.issued_at), (pm.payment_mandate_id, "PAYMENT", card.agent_id, pm_json or pm.model_dump_json(), pm.issued_at)])
        c.execute("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", (card.card_id, card.agent_id, card_json or card.model_dump_json(), card.status, card.created_at, card.expires_at))
        c.execute("INSERT INTO card_holds VALUES (?, ?, ?, ?, 'HELD', ?, ?, NULL)", (fast_id("hold"), card.card_id, card.agent_id, amt_p, card.created_at, card.expires_at))
        _insert_double_entry(c, f"hold_{card.card_id}", DEFAULT_VAULT_ID, f"hold:{card.card_id}", amt_p, ts)
        nh = mem.last_audit_hash
        if audit_info:
            nh = _audit_hash(mem.last_audit_hash, audit_info[0], card.agent_id, audit_info[1], audit_info[2], audit_info[3], ts)
            c.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)", (fast_id("evt"), audit_info[0], card.agent_id, audit_info[1], audit_info[2], audit_info[3], mem.last_audit_hash, nh, ts))
        _commit(slot); mem.vault_reserved_paise += amt_p; am.reserved_paise += amt_p; mem.last_audit_hash = nh
        d = dict(am.account.__dict__); d["reserved_inr"] = round(am.reserved_paise / 100.0, 2)
        am.account = _mk(AgentAccount, d, _FS[AgentAccount])
        if nt + get_settings().card_ttl_seconds < mem.next_expiry_ts: mem.next_expiry_ts = nt + get_settings().card_ttl_seconds
    return True, "HELD"

def void_card_hold_atomic(cid: str, db_path: str | None = None) -> tuple[bool, str, float, float, str, str]:
    slot, ts = _get_slot(db_path), datetime.now(timezone.utc).isoformat()
    with slot.lock:
        c = slot.conn
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        _reap_expired_holds(slot, now_iso=ts); r = c.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (cid,)).fetchone()
        if not r:
            if not slot.in_batch and c.in_transaction: c.rollback()
            raise ValueError(f"Virtual card '{cid}' not found")
        card = VirtualCard.model_validate_json(r["payload_json"]); h = c.execute("SELECT hold_id, amount_paise, status FROM card_holds WHERE card_id = ?", (cid,)).fetchone()
        if card.status != "ACTIVE" or not h or h["status"] != "HELD":
            vr = round(slot.mem.vault_reserved_paise / 100.0, 2) if slot.mem is not None else round(int(c.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2); _commit(slot)
            return False, card.status, 0.0, vr, f"Card is {card.status} and cannot be voided.", card.agent_id
        hp = int(h["amount_paise"])
        c.execute("UPDATE virtual_cards SET payload_json = ?, status = 'VOIDED' WHERE card_id = ?", (card.model_copy(update={"status": "VOIDED"}).model_dump_json(), cid))
        c.execute("UPDATE card_holds SET status = 'RELEASED', resolved_at = ? WHERE hold_id = ?", (ts, h["hold_id"]))
        _insert_double_entry(c, f"void_{cid}", f"hold:{cid}", DEFAULT_VAULT_ID, hp, ts)
        _commit(slot)
        if slot.mem is not None:
            slot.mem.vault_reserved_paise = max(0, slot.mem.vault_reserved_paise - hp)
            am = slot.mem.agents.get(card.agent_id)
            if am is not None:
                am.reserved_paise = max(0, am.reserved_paise - hp)
                d = dict(am.account.__dict__); d["reserved_inr"] = round(am.reserved_paise / 100.0, 2)
                am.account = _mk(AgentAccount, d, _FS[AgentAccount])
            vr = round(slot.mem.vault_reserved_paise / 100.0, 2)
        else:
            vr = round(int(c.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2)
        rel = round(hp / 100.0, 2)
    return True, "VOIDED", rel, vr, f"Voided card *{card.pan[-4:]} and released INR {rel:,.2f} hold.", card.agent_id

def list_holds(limit: int = 50, status: str | None = None, db_path: str | None = None) -> list[HoldRecord]:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        rows = slot.conn.execute("SELECT * FROM card_holds WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit)).fetchall() if status else slot.conn.execute("SELECT * FROM card_holds ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        _commit(slot); return [HoldRecord(**dict(r)) for r in rows]

def get_idempotent_fast(aid: str, key: str, db_path: str | None = None):
    slot = _get_slot(db_path)
    with slot.lock:
        idem = _ensure_mem(slot).idempotency; k = (aid, key)
        ent = idem.get(k)
        if ent is not None:
            idem.move_to_end(k); return ent
        r = slot.conn.execute("SELECT response_json FROM idempotency_keys WHERE agent_id = ? AND idempotency_key = ?", k).fetchone()
        if not r: return None
        ent = (None, r["response_json"]); idem[k] = ent
        if len(idem) > _IDEM_CACHE_MAX: idem.popitem(last=False)
        return ent

def get_idempotent_evaluation(aid: str, key: str, db_path: str | None = None) -> str | None:
    ent = get_idempotent_fast(aid, key, db_path); return ent[1] if ent else None

def save_idempotent_evaluation(aid: str, key: str, rj: str, db_path: str | None = None, obj=None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR IGNORE INTO idempotency_keys VALUES (?, ?, ?, ?)", (aid, key, rj, datetime.now(timezone.utc).isoformat())); _commit(slot)
        if slot.mem is not None:
            idem = slot.mem.idempotency; k = (aid, key)
            if k not in idem:
                idem[k] = (obj, rj)
                if len(idem) > _IDEM_CACHE_MAX: idem.popitem(last=False)

def bulk_mint_holds_atomic(items: list[tuple], db_path: str | None = None, now_ts: float | None = None, now_iso: str | None = None) -> list[tuple[bool, str]]:
    """Persist N minted cards + holds + double-entry ledger + hash-chained audits in 5 bulk executemany() calls + 1 COMMIT."""
    if not items: return []
    slot, nt, ts = _get_slot(db_path), time.time() if now_ts is None else now_ts, now_iso or datetime.now(timezone.utc).isoformat()
    ttl = get_settings().card_ttl_seconds
    with slot.lock:
        _reap_expired_holds(slot, now_iso=ts, now_ts=nt); mem = _ensure_mem(slot)
        m_rows, c_rows, h_rows, l_rows, a_rows, out, touched = [], [], [], [], [], [], set()
        nh = mem.last_audit_hash
        for it in items:
            cm, pm, card, ainfo = it[0], it[1], it[2], it[3]
            cm_j = it[4] if len(it) > 4 else cm.model_dump_json()
            pm_j = it[5] if len(it) > 5 else pm.model_dump_json()
            cd_j = it[6] if len(it) > 6 else card.model_dump_json()
            amt_p = int(round(card.exact_amount_inr * 100)); am = mem.agents.get(card.agent_id)
            if not am or am.account.status != "ACTIVE" or (am.account.daily_limit_inr - am.account.spent_today_inr - am.reserved_paise / 100.0) + 1e-6 < card.exact_amount_inr:
                out.append((False, "RESERVATION_EXCEEDS_DAILY_LIMIT")); continue
            if (mem.vault_balance_paise - mem.vault_reserved_paise) < amt_p:
                out.append((False, "RESERVATION_EXCEEDS_VAULT_FUNDS")); continue
            mem.vault_reserved_paise += amt_p; am.reserved_paise += amt_p; touched.add(am)
            m_rows.append((cm.cart_id, "CART", card.agent_id, cm_j, cm.issued_at))
            m_rows.append((pm.payment_mandate_id, "PAYMENT", card.agent_id, pm_j, pm.issued_at))
            c_rows.append((card.card_id, card.agent_id, cd_j, card.status, card.created_at, card.expires_at))
            h_rows.append((fast_id("hold"), card.card_id, card.agent_id, amt_p, "HELD", card.created_at, card.expires_at, None))
            l_rows.append((fast_id("le"), f"hold_{card.card_id}", DEFAULT_VAULT_ID, "DEBIT", amt_p, ts))
            l_rows.append((fast_id("le"), f"hold_{card.card_id}", f"hold:{card.card_id}", "CREDIT", amt_p, ts))
            prev = nh; nh = _audit_hash(prev, ainfo[0], card.agent_id, ainfo[1], ainfo[2], ainfo[3], ts)
            a_rows.append((fast_id("evt"), ainfo[0], card.agent_id, ainfo[1], ainfo[2], ainfo[3], "{}", prev, nh, ts))
            out.append((True, "HELD"))
        for am in touched:
            d = dict(am.account.__dict__); d["reserved_inr"] = round(am.reserved_paise / 100.0, 2)
            am.account = _mk(AgentAccount, d, _FS[AgentAccount])
        if m_rows:
            c = slot.conn
            if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
            c.executemany("INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)", m_rows)
            c.executemany("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", c_rows)
            c.executemany("INSERT INTO card_holds VALUES (?, ?, ?, ?, ?, ?, ?, ?)", h_rows)
            c.executemany("INSERT INTO ledger_entries (entry_id, tx_id, account_id, direction, amount_paise, currency, created_at) VALUES (?, ?, ?, ?, ?, 'INR', ?)", l_rows)
            c.executemany("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", a_rows)
            _commit(slot); mem.last_audit_hash = nh
            if nt + ttl < mem.next_expiry_ts: mem.next_expiry_ts = nt + ttl
    return out

def bulk_record_audit_events(events: list[tuple[str, str, str, str, str]], db_path: str | None = None, now_iso: str | None = None) -> None:
    if not events: return
    slot, ts = _get_slot(db_path), now_iso or datetime.now(timezone.utc).isoformat()
    with slot.lock:
        mem, c = _ensure_mem(slot), slot.conn
        nh = mem.last_audit_hash; rows = []
        for tid, aid, et, dec, summ in events:
            prev = nh; nh = _audit_hash(prev, tid, aid, et, dec, summ, ts)
            rows.append((fast_id("evt"), tid, aid, et, dec, summ, "{}", prev, nh, ts))
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        c.executemany("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        _commit(slot); mem.last_audit_hash = nh

def settle_card_atomic(card: VirtualCard, amt_inr: float, db_path: str | None = None) -> tuple[bool, str, MasterVault | None]:
    slot, ts, amt = _get_slot(db_path), datetime.now(timezone.utc).isoformat(), round(float(amt_inr), 2)
    paise, tx_id, m_acc = int(round(amt * 100)), fast_id("tx"), f"merchant:{card.merchant_name.strip().lower()}"
    with slot.lock:
        c = slot.conn
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        hold = c.execute("SELECT amount_paise FROM card_holds WHERE card_id = ? AND status = 'HELD'", (card.card_id,)).fetchone()
        if c.execute("UPDATE virtual_cards SET payload_json = ?, status = ? WHERE card_id = ? AND status = 'ACTIVE'", (card.model_dump_json(), card.status, card.card_id)).rowcount != 1:
            if not slot.in_batch: c.rollback()
            return False, "CARD_ALREADY_SETTLED_OR_CONFLICT", None
        if c.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr - ?, 2) WHERE vault_id = ? AND balance_inr >= ?", (amt, DEFAULT_VAULT_ID, amt)).rowcount != 1:
            if not slot.in_batch: c.rollback()
            return False, "INSUFFICIENT_VAULT_FUNDS", None
        c.execute("UPDATE agent_accounts SET spent_today_inr = ROUND(spent_today_inr + ?, 2) WHERE agent_id = ?", (amt, card.agent_id))
        c.execute("INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?)", (tx_id, card.card_id, card.agent_id, card.merchant_name, card.merchant_mcc, amt, ts))
        hp = 0
        if hold:
            hp = int(hold["amount_paise"]); c.execute("UPDATE card_holds SET status = 'CAPTURED', resolved_at = ? WHERE card_id = ? AND status = 'HELD'", (ts, card.card_id))
            _insert_double_entry(c, tx_id, f"hold:{card.card_id}", m_acc, min(paise, hp), ts)
            if paise > hp: _insert_double_entry(c, tx_id, DEFAULT_VAULT_ID, m_acc, paise - hp, ts)
            elif paise < hp: _insert_double_entry(c, tx_id, f"hold:{card.card_id}", DEFAULT_VAULT_ID, hp - paise, ts)
        else: _insert_double_entry(c, tx_id, DEFAULT_VAULT_ID, m_acc, paise, ts)
        _commit(slot)
        if slot.mem is not None:
            mem = slot.mem; mem.vault_balance_paise -= paise
            if hold: mem.vault_reserved_paise = max(0, mem.vault_reserved_paise - hp)
            am = mem.agents.get(card.agent_id)
            if am is not None:
                if hold: am.reserved_paise = max(0, am.reserved_paise - hp)
                d = dict(am.account.__dict__)
                d["spent_today_inr"] = round(am.account.spent_today_inr + amt, 2)
                d["reserved_inr"] = round(am.reserved_paise / 100.0, 2)
                am.account = _mk(AgentAccount, d, _FS[AgentAccount])
            return True, "SETTLED", _mk(MasterVault, {"vault_id": DEFAULT_VAULT_ID, "name": DEFAULT_VAULT_NAME, "balance_inr": round(mem.vault_balance_paise / 100.0, 2), "reserved_inr": round(mem.vault_reserved_paise / 100.0, 2), "currency": "INR"}, _FS[MasterVault])
    return True, "SETTLED", get_vault(db_path)

def list_ledger_entries(limit: int = 100, db_path: str | None = None) -> dict:
    rows = _all("SELECT entry_id, tx_id, account_id, direction, amount_paise, currency, created_at FROM ledger_entries ORDER BY seq_id DESC LIMIT ?", (limit,), db_path)
    tot = _one("SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount_paise ELSE 0 END),0) AS d, COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE 0 END),0) AS c FROM ledger_entries", db_path=db_path)
    return {"entries": [dict(r) for r in rows], "total_debits_paise": int(tot["d"]), "total_credits_paise": int(tot["c"]), "balanced": int(tot["d"]) == int(tot["c"])}

def save_passkey_challenge(ch: PasskeyChallenge, db_path: str | None = None) -> None: _exec("INSERT OR REPLACE INTO passkey_challenges VALUES (?, ?, ?, ?, ?)", (ch.challenge_id, ch.agent_id, ch.model_dump_json(), ch.status, ch.created_at), db_path)
def get_passkey_challenge(cid: str, db_path: str | None = None) -> PasskeyChallenge | None:
    r = _one("SELECT payload_json FROM passkey_challenges WHERE challenge_id = ?", (cid,), db_path); return PasskeyChallenge.model_validate_json(r["payload_json"]) if r else None
def list_passkeys(db_path: str | None = None) -> list[PasskeyChallenge]: return [PasskeyChallenge.model_validate_json(r["payload_json"]) for r in _all("SELECT payload_json FROM passkey_challenges ORDER BY created_at DESC LIMIT 20", db_path=db_path)]

def record_and_check_velocity(aid: str, merch: str, amt_inr: float, db_path: str | None = None, now_ts: float | None = None) -> tuple[int, int, float, int, float]:
    slot, nt, m, amt_p = _get_slot(db_path), time.time() if now_ts is None else now_ts, merch.strip().lower(), int(round(float(amt_inr) * 100))
    cut60, cut300 = nt - 60.0, nt - 300.0
    with slot.lock:
        vel = _ensure_mem(slot).velocity
        vs = vel.get(aid)
        if vs is None: vs = vel[aid] = _VelocityState()
        q300, q60, mc, mp, d60 = vs.q300, vs.q60, vs.merch_count, vs.merch_paise, vs.dup60
        while q300 and q300[0][0] < cut300:
            _, mi, ap = q300.popleft()
            vs.total_count -= 1; vs.total_paise -= ap
            nc = mc[mi] - 1
            if nc: mc[mi] = nc; mp[mi] -= ap
            else: del mc[mi], mp[mi]
        while q60 and q60[0][0] < cut60:
            _, mi, ap = q60.popleft()
            dk = (mi, ap); nd = d60[dk] - 1
            if nd: d60[dk] = nd
            else: del d60[dk]
        q300.append((nt, m, amt_p)); q60.append((nt, m, amt_p))
        vs.total_count += 1; vs.total_paise += amt_p
        m_cnt = mc.get(m, 0) + 1; mc[m] = m_cnt
        m_pai = mp.get(m, 0) + amt_p; mp[m] = m_pai
        dk = (m, amt_p); dup = d60.get(dk, 0) + 1; d60[dk] = dup
        return dup, m_cnt, round(m_pai / 100.0, 2), vs.total_count, round(vs.total_paise / 100.0, 2)
def record_spend_attempt_for_loop_check(aid: str, merch: str, amt_inr: float, db_path: str | None = None) -> int: return record_and_check_velocity(aid, merch, amt_inr, db_path)[0]

def record_audit_event(tid: str, aid: str, et: str, dec: str, summ: str, metadata: dict | None = None, db_path: str | None = None, now_iso: str | None = None) -> AuditEvent:
    slot, ts = _get_slot(db_path), now_iso or datetime.now(timezone.utc).isoformat()
    ev = AuditEvent.model_construct(event_id=fast_id("evt"), trace_id=tid, agent_id=aid, event_type=et, decision=dec, summary=summ, metadata=metadata or {}, created_at=ts)
    with slot.lock:
        mem, c = _ensure_mem(slot), slot.conn
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        eh = _audit_hash(mem.last_audit_hash, tid, aid, et, dec, summ, ts)
        c.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (ev.event_id, tid, aid, et, dec, summ, json.dumps(ev.metadata) if ev.metadata else "{}", mem.last_audit_hash, eh, ts))
        _commit(slot); mem.last_audit_hash = eh
    return ev

def verify_audit_log_chain(db_path: str | None = None) -> dict:
    rows = _all("SELECT event_id, trace_id, agent_id, event_type, decision, summary, prev_hash, event_hash, created_at FROM audit_events ORDER BY seq_id ASC", db_path=db_path)
    exp, sha = _GENESIS_HASH, hashlib.sha256
    for r in rows:
        ph = r[6]
        if ph != exp or sha(f"{ph}|{r[1]}|{r[2]}|{r[3]}|{r[4]}|{r[5]}|{r[8]}".encode()).hexdigest() != r[7]:
            return {"valid": False, "checked_events": len(rows), "broken_event_id": r[0]}
        exp = r[7]
    return {"valid": True, "checked_events": len(rows), "broken_event_id": None}
def list_audit_events(limit: int = 40, db_path: str | None = None) -> list[AuditEvent]: return [AuditEvent.model_construct(event_id=r["event_id"], trace_id=r["trace_id"], agent_id=r["agent_id"], event_type=r["event_type"], decision=r["decision"], summary=r["summary"], metadata=json.loads(r["metadata_json"]), created_at=r["created_at"]) for r in _all("SELECT * FROM audit_events ORDER BY seq_id DESC LIMIT ?", (limit,), db_path)]

def issue_agent_api_key(aid: str, label: str = "default", db_path: str | None = None) -> dict:
    raw, ts = f"nmn_{secrets.token_urlsafe(24)}", datetime.now(timezone.utc).isoformat()
    _exec("INSERT INTO agent_keys VALUES (?, ?, ?, ?, 0, ?)", (hashlib.sha256(raw.encode()).hexdigest(), raw[:12], aid, label, ts), db_path)
    return {"api_key": raw, "key_prefix": raw[:12], "agent_id": aid, "label": label, "created_at": ts}
def verify_agent_api_key(raw: str, db_path: str | None = None) -> dict | None:
    if not raw: return None
    r = _one("SELECT agent_id, label, key_prefix FROM agent_keys WHERE key_hash = ? AND revoked = 0", (hashlib.sha256(raw.encode()).hexdigest(),), db_path); return dict(r) if r else None

def save_policy_rule(rule: PolicyRule, db_path: str | None = None) -> PolicyRule: _exec("INSERT OR REPLACE INTO policy_rules VALUES (?, ?, ?, ?, ?)", (rule.rule_id, rule.agent_id, rule.mode, rule.model_dump_json(), datetime.now(timezone.utc).isoformat()), db_path, inv=True); return rule
def list_policy_rules(aid: str | None = None, db_path: str | None = None) -> list[PolicyRule]:
    slot = _get_slot(db_path)
    with slot.lock: rules = _ensure_mem(slot).policy_rules; return [r for r in rules if r.agent_id in ("*", aid)] if aid else list(rules)
def delete_policy_rule(rid: str, db_path: str | None = None) -> bool: return _exec("DELETE FROM policy_rules WHERE rule_id = ?", (rid,), db_path, inv=True) > 0

def refund_settled_card_atomic(cid: str, amt_inr: float, reason: str = "merchant_refund", db_path: str | None = None) -> tuple[bool, str, float, float, float, str, str]:
    slot, ts, ref_amt = _get_slot(db_path), datetime.now(timezone.utc).isoformat(), round(float(amt_inr), 2); ref_p = int(round(ref_amt * 100))
    with slot.lock:
        c = slot.conn
        if not slot.in_batch: c.execute("BEGIN IMMEDIATE;")
        tx = c.execute("SELECT agent_id, merchant_name, amount_inr FROM transactions WHERE card_id = ? LIMIT 1", (cid,)).fetchone()
        if not tx:
            if not slot.in_batch and c.in_transaction: c.rollback()
            raise ValueError(f"No settled transaction for card '{cid}'")
        sp, pp = int(round(float(tx["amount_inr"]) * 100)), int(c.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM refunds WHERE card_id = ?", (cid,)).fetchone()[0])
        vb = round(float(c.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2)
        if ref_p <= 0 or pp + ref_p > sp:
            if not slot.in_batch: c.rollback()
            return False, "", 0.0, round(pp / 100.0, 2), vb, f"Refund exceeds remaining settled amount (INR {(sp - pp) / 100.0:,.2f}).", tx["agent_id"]
        rid = fast_id("ref"); c.execute("INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?)", (rid, cid, tx["agent_id"], ref_p, reason, ts))
        c.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr + ?, 2) WHERE vault_id = ?", (ref_amt, DEFAULT_VAULT_ID))
        c.execute("UPDATE agent_accounts SET spent_today_inr = MAX(0.0, ROUND(spent_today_inr - ?, 2)) WHERE agent_id = ?", (ref_amt, tx["agent_id"]))
        _insert_double_entry(c, rid, f"merchant:{tx['merchant_name'].strip().lower()}", DEFAULT_VAULT_ID, ref_p, ts)
        nb = round(float(c.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2); _commit(slot)
        if slot.mem is not None:
            slot.mem.vault_balance_paise += ref_p
            am = slot.mem.agents.get(tx["agent_id"])
            if am is not None:
                d = dict(am.account.__dict__); d["spent_today_inr"] = max(0.0, round(am.account.spent_today_inr - ref_amt, 2))
                am.account = _mk(AgentAccount, d, _FS[AgentAccount])
    return True, rid, ref_amt, round((pp + ref_p) / 100.0, 2), nb, f"Refunded INR {ref_amt:,.2f} to vault.", tx["agent_id"]

def reconcile_vault_and_ledger(db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot); c = slot.conn
        le = c.execute("SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount_paise ELSE 0 END),0), COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE 0 END),0), COALESCE(SUM(CASE WHEN account_id=? THEN (CASE WHEN direction='CREDIT' THEN amount_paise ELSE -amount_paise END) ELSE 0 END),0), COALESCE(SUM(CASE WHEN account_id LIKE 'hold:%' THEN (CASE WHEN direction='CREDIT' THEN amount_paise ELSE -amount_paise END) ELSE 0 END),0) FROM ledger_entries", (DEFAULT_VAULT_ID,)).fetchone()
        hp = int(c.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0])
        vb = float(c.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0])
    dp, cp, vf, ep = int(le[0]), int(le[1]), int(le[2]), int(le[3])
    exp_a, act_a = int(round(DEFAULT_VAULT_BALANCE * 100)) + vf, int(round(vb * 100)) - hp
    bal = dp == cp
    return {"reconciled": bal and exp_a == act_a and ep == hp, "double_entry_balanced": bal, "total_debits_paise": dp, "total_credits_paise": cp, "expected_available_vault_paise": exp_a, "actual_available_vault_paise": act_a, "vault_variance_paise": act_a - exp_a, "escrow_ledger_paise": ep, "active_holds_paise": hp, "escrow_variance_paise": ep - hp}

def export_compliance_bundle(card_id: str | None = None, db_path: str | None = None) -> dict:
    holds = [h.model_dump() for h in list_holds(100, db_path=db_path) if not card_id or h.card_id == card_id]
    mandates = [m for m in list_mandates(100, db_path=db_path) if not card_id or m.get("card_id") == card_id]
    payload = {"vault": get_vault(db_path).model_dump(), "reconciliation": reconcile_vault_and_ledger(db_path), "audit_chain": verify_audit_log_chain(db_path), "holds": holds, "mandates_count": len(mandates), "card_filter": card_id, "signer_key_id": get_default_signer().key_id(), "exported_at": datetime.now(timezone.utc).isoformat()}
    h, sig, pub = sign_mandate(payload); return {**payload, "canonical_hash": h, "signature_b64": sig, "public_key_b64": pub}
