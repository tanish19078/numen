"""Ultra-fast SQLite WAL ledger with shared exclusive pool, authoritative RAM state mirror, RAM velocity ring & group-commit batching."""

from __future__ import annotations

import hashlib, json, secrets, sqlite3, threading, time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .core import (
    AgentAccount, AuditEvent, CartMandate, HoldRecord, IntentMandate, MasterVault,
    PasskeyChallenge, PaymentMandate, PolicyRule, VirtualCard,
    create_intent_mandate, export_active_key_record, fast_id, get_default_signer,
    get_settings, load_signing_keys_into_registry, sign_mandate, verify_mandate,
)

DEFAULT_VAULT_ID, DEFAULT_VAULT_NAME, DEFAULT_VAULT_BALANCE = "vault_acme_01", "Acme AI Labs — Operating Vault", 1840000.0
_GENESIS_HASH = "0" * 64
_POOL_LOCK = threading.Lock()
_PATH_CACHE: dict[str, str] = {}
_SLOTS: dict[str, _DBSlot] = {}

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
"""


class _AgentMem:
    __slots__ = ("account", "mandate", "mandate_exp_ts", "mandate_verified", "allowed_mccs_set", "prohibited_tuple", "reserved_paise")
    def __init__(self, account: AgentAccount, mandate: IntentMandate | None, reserved_paise: int) -> None:
        self.account = account
        self.mandate = mandate
        self.reserved_paise = reserved_paise
        if mandate:
            exp = datetime.fromisoformat(mandate.expires_at)
            self.mandate_exp_ts = (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)).timestamp()
            self.mandate_verified = verify_mandate(mandate.model_dump(), mandate.signature_b64, mandate.public_key_b64, check_expiry=False)
            self.allowed_mccs_set = frozenset(m.upper() for m in mandate.allowed_mccs)
            self.prohibited_tuple = tuple(k.lower() for k in mandate.prohibited_keywords)
        else:
            self.mandate_exp_ts, self.mandate_verified, self.allowed_mccs_set, self.prohibited_tuple = 0.0, False, frozenset(), ()


class _MemState:
    __slots__ = ("vault_balance_paise", "vault_reserved_paise", "agents", "last_audit_hash", "next_expiry_ts", "policy_rules", "idempotency", "velocity")
    def __init__(self, v_bal: int, v_res: int, agents: dict[str, _AgentMem], last_hash: str, next_exp: float, policies: list[PolicyRule], idem: dict[tuple[str, str], str]) -> None:
        self.vault_balance_paise, self.vault_reserved_paise = v_bal, v_res
        self.agents, self.last_audit_hash, self.next_expiry_ts = agents, last_hash, next_exp
        self.policy_rules, self.idempotency = policies, idem
        self.velocity: dict[str, deque[tuple[float, str, float]]] = {}


class _DBSlot:
    __slots__ = ("path", "conn", "lock", "mem", "in_batch")
    def __init__(self, path: str, conn: sqlite3.Connection) -> None:
        self.path, self.conn, self.lock, self.mem, self.in_batch = path, conn, threading.RLock(), None, False


class _ConnsProxy(dict):
    def values(self):
        with _POOL_LOCK: return [s.conn for s in _SLOTS.values()]
    def clear(self): close_all_connections()


class _LocalProxy:
    conns = _ConnsProxy()


_LOCAL = _LocalProxy()


def close_all_connections() -> None:
    with _POOL_LOCK:
        for slot in list(_SLOTS.values()):
            try: slot.conn.close()
            except Exception: pass
        _SLOTS.clear()
        _PATH_CACHE.clear()


def _resolve_path(db_path: str | None = None) -> str:
    raw = db_path or get_settings().db_path
    p = _PATH_CACHE.get(raw)
    if p is None:
        p = str(Path(raw).resolve())
        _PATH_CACHE[raw] = p
    return p


def _get_slot(db_path: str | None = None) -> _DBSlot:
    path = _resolve_path(db_path)
    slot = _SLOTS.get(path)
    if slot is not None: return slot
    with _POOL_LOCK:
        slot = _SLOTS.get(path)
        if slot is None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript("PRAGMA locking_mode=EXCLUSIVE; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-32000; PRAGMA mmap_size=134217728; PRAGMA wal_autocheckpoint=10000; PRAGMA foreign_keys=ON;")
            slot = _DBSlot(path, conn)
            _SLOTS[path] = slot
        return slot


def _audit_hash(prev_hash: str, trace_id: str, agent_id: str, event_type: str, decision: str, summary: str, created_at: str) -> str:
    return hashlib.sha256(f"{prev_hash}|{trace_id}|{agent_id}|{event_type}|{decision}|{summary}|{created_at}".encode("utf-8")).hexdigest()


@contextmanager
def get_conn(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    slot = _get_slot(db_path)
    with slot.lock:
        before = slot.conn.total_changes
        try:
            yield slot.conn
            if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        except Exception:
            if not slot.in_batch and slot.conn.in_transaction: slot.conn.rollback()
            slot.mem = None
            raise
        if slot.conn.total_changes != before: slot.mem = None


def _ensure_mem(slot: _DBSlot) -> _MemState:
    if slot.mem is not None: return slot.mem
    conn = slot.conn
    vr = conn.execute("SELECT balance_inr FROM master_vault LIMIT 1").fetchone()
    v_bal = int(round(float(vr["balance_inr"]) * 100)) if vr else 0
    h_rows = conn.execute("SELECT agent_id, COALESCE(SUM(amount_paise), 0) AS p, MIN(expires_at) AS mn FROM card_holds WHERE status = 'HELD' GROUP BY agent_id").fetchall()
    res_map = {r["agent_id"]: int(r["p"]) for r in h_rows}
    v_res = sum(res_map.values())
    exp_list = [datetime.fromisoformat(r["mn"]).timestamp() for r in h_rows if r["mn"]]
    next_exp = min(exp_list) if exp_list else float("inf")
    agents: dict[str, _AgentMem] = {}
    for r in conn.execute("SELECT a.*, m.payload_json AS m_json FROM agent_accounts a LEFT JOIN mandates m ON m.mandate_id = a.intent_mandate_id AND m.kind = 'INTENT'").fetchall():
        rp = res_map.get(r["agent_id"], 0)
        acc = AgentAccount.model_construct(agent_id=r["agent_id"], name=r["name"], role=r["role"], status=r["status"], daily_limit_inr=float(r["daily_limit_inr"]), spent_today_inr=float(r["spent_today_inr"]), reserved_inr=round(rp / 100.0, 2), allowed_mccs=json.loads(r["allowed_mccs_json"]), intent_mandate_id=r["intent_mandate_id"])
        m_obj = IntentMandate.model_validate_json(r["m_json"]) if r["m_json"] else None
        agents[r["agent_id"]] = _AgentMem(acc, m_obj, rp)
    lh = conn.execute("SELECT event_hash FROM audit_events ORDER BY seq_id DESC LIMIT 1").fetchone()
    last_hash = lh["event_hash"] if lh else _GENESIS_HASH
    policies = [PolicyRule.model_validate_json(r["payload_json"]) for r in conn.execute("SELECT payload_json FROM policy_rules ORDER BY created_at ASC").fetchall()]
    idem = {(r["agent_id"], r["idempotency_key"]): r["response_json"] for r in conn.execute("SELECT agent_id, idempotency_key, response_json FROM idempotency_keys").fetchall()}
    slot.mem = _MemState(v_bal, v_res, agents, last_hash, next_exp, policies, idem)
    return slot.mem


@contextmanager
def batch_transaction(db_path: str | None = None) -> Iterator[None]:
    slot = _get_slot(db_path)
    with slot.lock:
        _ensure_mem(slot)
        if not slot.in_batch: slot.conn.execute("BEGIN IMMEDIATE;")
        prev_flag = slot.in_batch
        slot.in_batch = True
        try:
            yield
            if not prev_flag and slot.conn.in_transaction: slot.conn.commit()
        except Exception:
            if not prev_flag and slot.conn.in_transaction: slot.conn.rollback()
            slot.mem = None
            raise
        finally:
            slot.in_batch = prev_flag


def init_schema(db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        cols = [r["name"] for r in slot.conn.execute("PRAGMA table_info(audit_events)").fetchall()]
        if cols and "event_hash" not in cols: slot.conn.execute("DROP TABLE audit_events;")
        slot.conn.executescript(_SCHEMA_SQL)
        slot.mem = None


def _seed(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO master_vault VALUES (?, ?, ?, 'INR')", (DEFAULT_VAULT_ID, DEFAULT_VAULT_NAME, DEFAULT_VAULT_BALANCE))
    for aid, name, role, d_lim, s_lim, mccs, nl, mid in (
        ("agent-devops", "DevOps-Agent", "Cloud Compute & GPU Auto-Scaler", 25000.0, 15000.0, ["CLOUD", "INFRA", "API"], "Auto-scale RunPod and GCP GPU compute plus inference APIs up to INR 25,000/day; zero recurring annual lock-ins.", "mandate_devops_01"),
        ("agent-procurement", "Procurement-Agent", "Dataset & SaaS Vendor Buyer", 15000.0, 10000.0, ["DATA", "SAAS", "API"], "Compare NLP dataset vendors and purchase 1 verified dataset license under INR 15,000; no gift cards or vouchers.", "mandate_procure_01"),
        ("agent-research", "Research-Agent", "Market & Academic Data Gatherer", 5000.0, 5000.0, ["DATA", "API", "RESEARCH"], "Purchase one-off academic or market data passes up to INR 5,000; strictly prohibit auto-renewing annual subscriptions.", "mandate_research_01"),
    ):
        m = create_intent_mandate(aid, nl, d_lim, s_lim, mccs, mandate_id=mid)
        conn.execute("INSERT INTO agent_accounts VALUES (?, ?, ?, 'ACTIVE', ?, 0.0, ?, ?)", (aid, name, role, d_lim, json.dumps(mccs), m.mandate_id))
        conn.execute("INSERT INTO mandates VALUES (?, 'INTENT', ?, ?, ?)", (m.mandate_id, aid, m.model_dump_json(), m.issued_at))
    ts = datetime.now(timezone.utc).isoformat()
    h = _audit_hash(_GENESIS_HASH, "trace_boot", "system", "TREASURY_INIT", "READY", "Initialized Acme Master Vault (INR 18,40,000).", ts)
    conn.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, 'trace_boot', 'system', 'TREASURY_INIT', 'READY', 'Initialized Acme Master Vault (INR 18,40,000).', '{}', ?, ?, ?)", (fast_id("evt"), _GENESIS_HASH, h, ts))


def init_and_seed_db(db_path: str | None = None) -> None:
    init_schema(db_path)
    slot = _get_slot(db_path)
    with slot.lock:
        sk_rows = slot.conn.execute("SELECT key_id, enc_seed_b64, public_key_b64, active, created_at FROM signing_keys ORDER BY created_at ASC").fetchall()
        if sk_rows:
            load_signing_keys_into_registry([dict(r) for r in sk_rows])
        else:
            kid, enc, pub = export_active_key_record()
            slot.conn.execute("INSERT OR IGNORE INTO signing_keys VALUES (?, ?, ?, 1, ?)", (kid, enc, pub, datetime.now(timezone.utc).isoformat()))
        if slot.conn.execute("SELECT COUNT(*) FROM master_vault").fetchone()[0] == 0:
            _seed(slot.conn)
        if slot.conn.in_transaction: slot.conn.commit()
        slot.mem = None


def reset_demo_state(db_path: str | None = None) -> None:
    init_schema(db_path)
    slot = _get_slot(db_path)
    with slot.lock:
        for t in ("audit_events", "ledger_entries", "idempotency_keys", "refunds", "transactions", "spend_history", "passkey_challenges", "card_holds", "agent_keys", "policy_rules", "signing_keys", "virtual_cards", "mandates", "agent_accounts", "master_vault"):
            slot.conn.execute(f"DELETE FROM {t}")
        _seed(slot.conn)
        kid, enc, pub = export_active_key_record()
        slot.conn.execute("INSERT OR REPLACE INTO signing_keys VALUES (?, ?, ?, 1, ?)", (kid, enc, pub, datetime.now(timezone.utc).isoformat()))
        slot.conn.commit()
        slot.mem = None


def save_signing_key(key_id: str, enc_seed_b64: str, public_key_b64: str, active: bool = True, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        if active: slot.conn.execute("UPDATE signing_keys SET active = 0")
        slot.conn.execute("INSERT OR REPLACE INTO signing_keys VALUES (?, ?, ?, ?, ?)", (key_id, enc_seed_b64, public_key_b64, 1 if active else 0, datetime.now(timezone.utc).isoformat()))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()


def load_signing_keys(db_path: str | None = None) -> list[dict]:
    slot = _get_slot(db_path)
    with slot.lock:
        return [dict(r) for r in slot.conn.execute("SELECT key_id, enc_seed_b64, public_key_b64, active, created_at FROM signing_keys ORDER BY created_at ASC").fetchall()]


def _insert_double_entry(conn: sqlite3.Connection, tx_id: str, debit_acc: str, credit_acc: str, paise: int, ts: str) -> None:
    conn.executemany(
        "INSERT INTO ledger_entries (entry_id, tx_id, account_id, direction, amount_paise, currency, created_at) VALUES (?, ?, ?, ?, ?, 'INR', ?)",
        [(fast_id("le"), tx_id, debit_acc, "DEBIT", paise, ts), (fast_id("le"), tx_id, credit_acc, "CREDIT", paise, ts)],
    )


def _reap_expired_holds(slot: _DBSlot, now_iso: str | None = None, now_ts: float | None = None, force: bool = False) -> int:
    nt = time.time() if now_ts is None else now_ts
    if not force and slot.mem is not None and nt < slot.mem.next_expiry_ts: return 0
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    conn = slot.conn
    rows = conn.execute("SELECT hold_id, card_id, agent_id, amount_paise FROM card_holds WHERE status = 'HELD' AND expires_at < ?", (ts,)).fetchall()
    reaped = 0
    for r in rows:
        if conn.execute("UPDATE card_holds SET status = 'EXPIRED', resolved_at = ? WHERE hold_id = ? AND status = 'HELD'", (ts, r["hold_id"])).rowcount == 1:
            vc = conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ? AND status = 'ACTIVE'", (r["card_id"],)).fetchone()
            if vc:
                c = VirtualCard.model_validate_json(vc["payload_json"]).model_copy(update={"status": "EXPIRED"})
                conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ? AND status = 'ACTIVE'", (c.model_dump_json(), c.card_id))
            _insert_double_entry(conn, f"exp_{r['card_id']}", f"hold:{r['card_id']}", DEFAULT_VAULT_ID, int(r["amount_paise"]), ts)
            reaped += 1
    if reaped > 0:
        slot.mem = None
    elif slot.mem is not None:
        mn = conn.execute("SELECT MIN(expires_at) FROM card_holds WHERE status = 'HELD'").fetchone()[0]
        slot.mem.next_expiry_ts = datetime.fromisoformat(mn).timestamp() if mn else float("inf")
    return reaped


def reap_expired_holds(db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        if not slot.in_batch: slot.conn.execute("BEGIN IMMEDIATE;")
        n = _reap_expired_holds(slot, force=True)
        res_p = int(slot.conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0])
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
    return {"reaped_count": n, "vault_reserved_inr": round(res_p / 100.0, 2)}


def get_vault(db_path: str | None = None) -> MasterVault:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        mem = _ensure_mem(slot)
        return MasterVault.model_construct(vault_id=DEFAULT_VAULT_ID, name=DEFAULT_VAULT_NAME, balance_inr=round(mem.vault_balance_paise / 100.0, 2), reserved_inr=round(mem.vault_reserved_paise / 100.0, 2), currency="INR")


def list_agents(db_path: str | None = None) -> list[AgentAccount]:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        mem = _ensure_mem(slot)
        return [mem.agents[k].account for k in sorted(mem.agents)]


def get_agent(agent_id: str, db_path: str | None = None) -> AgentAccount | None:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        am = _ensure_mem(slot).agents.get(agent_id)
        return am.account if am else None


def get_agent_mandate_fast(agent_id: str, db_path: str | None = None, now_ts: float | None = None):
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot, now_ts=now_ts)
        mem = _ensure_mem(slot)
        am = mem.agents.get(agent_id)
        if not am: return None, None, 0.0, False, frozenset(), (), ()
        pols = [r for r in mem.policy_rules if r.agent_id in ("*", agent_id)] if mem.policy_rules else ()
        return am.account, am.mandate, am.mandate_exp_ts, am.mandate_verified, am.allowed_mccs_set, am.prohibited_tuple, pols


def get_agent_and_mandate(agent_id: str, db_path: str | None = None) -> tuple[AgentAccount | None, IntentMandate | None]:
    ag, m, *_ = get_agent_mandate_fast(agent_id, db_path)
    return ag, m


def set_agent_status(agent_id: str, status: str, db_path: str | None = None) -> AgentAccount | None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("UPDATE agent_accounts SET status = ? WHERE agent_id = ?", (status, agent_id))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        if slot.mem and agent_id in slot.mem.agents:
            slot.mem.agents[agent_id].account = slot.mem.agents[agent_id].account.model_copy(update={"status": status})
            return slot.mem.agents[agent_id].account
    return get_agent(agent_id, db_path)


def get_mandate_obj(mandate_id: str, kind: str, cls: type, db_path: str | None = None):
    slot = _get_slot(db_path)
    with slot.lock:
        r = slot.conn.execute("SELECT payload_json FROM mandates WHERE mandate_id = ? AND kind = ?", (mandate_id, kind)).fetchone()
    return cls.model_validate_json(r["payload_json"]) if r else None


def get_intent_mandate(mid: str, db_path: str | None = None) -> IntentMandate | None:
    return get_mandate_obj(mid, "INTENT", IntentMandate, db_path)


def save_mandate(mandate_id: str, kind: str, agent_id: str, payload_json: str, created_at: str, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)", (mandate_id, kind, agent_id, payload_json, created_at))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        if kind == "INTENT": slot.mem = None


def update_agent_intent_mandate(m: IntentMandate, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, 'INTENT', ?, ?, ?)", (m.mandate_id, m.agent_id, m.model_dump_json(), m.issued_at))
        slot.conn.execute("UPDATE agent_accounts SET daily_limit_inr = ?, allowed_mccs_json = ?, intent_mandate_id = ? WHERE agent_id = ?", (m.max_daily_inr, json.dumps(m.allowed_mccs), m.mandate_id, m.agent_id))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        slot.mem = None


def list_mandates(limit: int = 40, db_path: str | None = None) -> list[dict]:
    slot = _get_slot(db_path)
    with slot.lock:
        return [{**json.loads(r["payload_json"]), "kind": r["kind"]} for r in slot.conn.execute("SELECT kind, payload_json FROM mandates ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]


def save_virtual_card(card: VirtualCard, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", (card.card_id, card.agent_id, card.model_dump_json(), card.status, card.created_at, card.expires_at))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()


def _check_expiry(conn: sqlite3.Connection, raw_json: str) -> VirtualCard:
    c = VirtualCard.model_validate_json(raw_json)
    if c.status == "ACTIVE" and datetime.now(timezone.utc) > datetime.fromisoformat(c.expires_at):
        c = c.model_copy(update={"status": "EXPIRED"})
        conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ?", (c.model_dump_json(), c.card_id))
    return c


def get_virtual_card(card_id: str, db_path: str | None = None) -> VirtualCard | None:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        r = slot.conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (card_id,)).fetchone()
        c = _check_expiry(slot.conn, r["payload_json"]) if r else None
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        return c


def list_virtual_cards(limit: int = 25, db_path: str | None = None) -> list[VirtualCard]:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        res = [_check_expiry(slot.conn, r["payload_json"]) for r in slot.conn.execute("SELECT payload_json FROM virtual_cards ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        return res


def mint_card_with_hold_atomic(cm: CartMandate, pm: PaymentMandate, card: VirtualCard, db_path: str | None = None, audit_info: tuple[str, str, str, str] | None = None, now_ts: float | None = None, now_iso: str | None = None) -> tuple[bool, str]:
    slot = _get_slot(db_path)
    nt = time.time() if now_ts is None else now_ts
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    amt_paise = int(round(card.exact_amount_inr * 100))
    with slot.lock:
        _reap_expired_holds(slot, now_iso=ts, now_ts=nt)
        mem = _ensure_mem(slot)
        am = mem.agents.get(card.agent_id)
        if not am or am.account.status != "ACTIVE" or (am.account.daily_limit_inr - am.account.spent_today_inr - am.reserved_paise / 100.0) + 1e-6 < card.exact_amount_inr:
            return False, "RESERVATION_EXCEEDS_DAILY_LIMIT"
        if (mem.vault_balance_paise - mem.vault_reserved_paise) < amt_paise:
            return False, "RESERVATION_EXCEEDS_VAULT_FUNDS"
        conn = slot.conn
        if not slot.in_batch: conn.execute("BEGIN IMMEDIATE;")
        conn.executemany(
            "INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)",
            [(cm.cart_id, "CART", card.agent_id, cm.model_dump_json(), cm.issued_at), (pm.payment_mandate_id, "PAYMENT", card.agent_id, pm.model_dump_json(), pm.issued_at)],
        )
        conn.execute("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", (card.card_id, card.agent_id, card.model_dump_json(), card.status, card.created_at, card.expires_at))
        conn.execute("INSERT INTO card_holds VALUES (?, ?, ?, ?, 'HELD', ?, ?, NULL)", (fast_id("hold"), card.card_id, card.agent_id, amt_paise, card.created_at, card.expires_at))
        _insert_double_entry(conn, f"hold_{card.card_id}", DEFAULT_VAULT_ID, f"hold:{card.card_id}", amt_paise, ts)
        new_hash = mem.last_audit_hash
        if audit_info:
            eh = _audit_hash(mem.last_audit_hash, audit_info[0], card.agent_id, audit_info[1], audit_info[2], audit_info[3], ts)
            conn.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)", (fast_id("evt"), audit_info[0], card.agent_id, audit_info[1], audit_info[2], audit_info[3], mem.last_audit_hash, eh, ts))
            new_hash = eh
        if not slot.in_batch: conn.commit()
        mem.vault_reserved_paise += amt_paise
        am.reserved_paise += amt_paise
        am.account = am.account.model_copy(update={"reserved_inr": round(am.reserved_paise / 100.0, 2)})
        mem.last_audit_hash = new_hash
        exp_ts = nt + get_settings().card_ttl_seconds
        if exp_ts < mem.next_expiry_ts: mem.next_expiry_ts = exp_ts
    return True, "HELD"


def void_card_hold_atomic(card_id: str, db_path: str | None = None) -> tuple[bool, str, float, float, str, str]:
    slot, ts = _get_slot(db_path), datetime.now(timezone.utc).isoformat()
    with slot.lock:
        if not slot.in_batch: slot.conn.execute("BEGIN IMMEDIATE;")
        _reap_expired_holds(slot, now_iso=ts)
        conn = slot.conn
        r = conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (card_id,)).fetchone()
        if not r:
            if not slot.in_batch and conn.in_transaction: conn.rollback()
            raise ValueError(f"Virtual card '{card_id}' not found")
        card = VirtualCard.model_validate_json(r["payload_json"])
        h = conn.execute("SELECT hold_id, amount_paise, status FROM card_holds WHERE card_id = ?", (card_id,)).fetchone()
        if card.status != "ACTIVE" or not h or h["status"] != "HELD":
            v_res = round(int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2)
            if not slot.in_batch and conn.in_transaction: conn.commit()
            return False, card.status, 0.0, v_res, f"Card is {card.status} and cannot be voided.", card.agent_id
        voided_card = card.model_copy(update={"status": "VOIDED"})
        conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'VOIDED' WHERE card_id = ?", (voided_card.model_dump_json(), card_id))
        conn.execute("UPDATE card_holds SET status = 'RELEASED', resolved_at = ? WHERE hold_id = ?", (ts, h["hold_id"]))
        _insert_double_entry(conn, f"void_{card_id}", f"hold:{card_id}", DEFAULT_VAULT_ID, int(h["amount_paise"]), ts)
        v_res = round(int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2)
        rel_inr = round(int(h["amount_paise"]) / 100.0, 2)
        if not slot.in_batch: conn.commit()
        slot.mem = None
    return True, "VOIDED", rel_inr, v_res, f"Voided card *{card.pan[-4:]} and released INR {rel_inr:,.2f} hold.", card.agent_id


def list_holds(limit: int = 50, status: str | None = None, db_path: str | None = None) -> list[HoldRecord]:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        rows = slot.conn.execute("SELECT * FROM card_holds WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit)).fetchall() if status else slot.conn.execute("SELECT * FROM card_holds ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        return [HoldRecord(**dict(r)) for r in rows]


def get_idempotent_evaluation(agent_id: str, key: str, db_path: str | None = None) -> str | None:
    slot = _get_slot(db_path)
    with slot.lock:
        return _ensure_mem(slot).idempotency.get((agent_id, key))


def save_idempotent_evaluation(agent_id: str, key: str, resp_json: str, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR IGNORE INTO idempotency_keys VALUES (?, ?, ?, ?)", (agent_id, key, resp_json, datetime.now(timezone.utc).isoformat()))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        if slot.mem is not None: slot.mem.idempotency.setdefault((agent_id, key), resp_json)


def settle_card_atomic(card: VirtualCard, amount_inr: float, db_path: str | None = None) -> tuple[bool, str, MasterVault | None]:
    slot, ts, amt = _get_slot(db_path), datetime.now(timezone.utc).isoformat(), round(float(amount_inr), 2)
    paise, tx_id, merch_acc = int(round(amt * 100)), fast_id("tx"), f"merchant:{card.merchant_name.strip().lower()}"
    with slot.lock:
        conn = slot.conn
        if not slot.in_batch: conn.execute("BEGIN IMMEDIATE;")
        hold = conn.execute("SELECT amount_paise FROM card_holds WHERE card_id = ? AND status = 'HELD'", (card.card_id,)).fetchone()
        if conn.execute("UPDATE virtual_cards SET payload_json = ?, status = ? WHERE card_id = ? AND status = 'ACTIVE'", (card.model_dump_json(), card.status, card.card_id)).rowcount != 1:
            if not slot.in_batch: conn.rollback()
            return False, "CARD_ALREADY_SETTLED_OR_CONFLICT", None
        if conn.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr - ?, 2) WHERE vault_id = ? AND balance_inr >= ?", (amt, DEFAULT_VAULT_ID, amt)).rowcount != 1:
            if not slot.in_batch: conn.rollback()
            return False, "INSUFFICIENT_VAULT_FUNDS", None
        conn.execute("UPDATE agent_accounts SET spent_today_inr = ROUND(spent_today_inr + ?, 2) WHERE agent_id = ?", (amt, card.agent_id))
        conn.execute("INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?)", (tx_id, card.card_id, card.agent_id, card.merchant_name, card.merchant_mcc, amt, ts))
        if hold:
            held_p = int(hold["amount_paise"])
            conn.execute("UPDATE card_holds SET status = 'CAPTURED', resolved_at = ? WHERE card_id = ? AND status = 'HELD'", (ts, card.card_id))
            _insert_double_entry(conn, tx_id, f"hold:{card.card_id}", merch_acc, min(paise, held_p), ts)
            if paise > held_p: _insert_double_entry(conn, tx_id, DEFAULT_VAULT_ID, merch_acc, paise - held_p, ts)
            elif paise < held_p: _insert_double_entry(conn, tx_id, f"hold:{card.card_id}", DEFAULT_VAULT_ID, held_p - paise, ts)
        else:
            _insert_double_entry(conn, tx_id, DEFAULT_VAULT_ID, merch_acc, paise, ts)
        if not slot.in_batch: conn.commit()
        slot.mem = None
    return True, "SETTLED", get_vault(db_path)


def list_ledger_entries(limit: int = 100, db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        rows = slot.conn.execute("SELECT entry_id, tx_id, account_id, direction, amount_paise, currency, created_at FROM ledger_entries ORDER BY seq_id DESC LIMIT ?", (limit,)).fetchall()
        tot = slot.conn.execute("SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount_paise ELSE 0 END),0) AS d, COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE 0 END),0) AS c FROM ledger_entries").fetchone()
        return {"entries": [dict(r) for r in rows], "total_debits_paise": int(tot["d"]), "total_credits_paise": int(tot["c"]), "balanced": int(tot["d"]) == int(tot["c"])}


def save_passkey_challenge(ch: PasskeyChallenge, db_path: str | None = None) -> None:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO passkey_challenges VALUES (?, ?, ?, ?, ?)", (ch.challenge_id, ch.agent_id, ch.model_dump_json(), ch.status, ch.created_at))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()


def get_passkey_challenge(cid: str, db_path: str | None = None) -> PasskeyChallenge | None:
    slot = _get_slot(db_path)
    with slot.lock:
        r = slot.conn.execute("SELECT payload_json FROM passkey_challenges WHERE challenge_id = ?", (cid,)).fetchone()
    return PasskeyChallenge.model_validate_json(r["payload_json"]) if r else None


def list_passkeys(db_path: str | None = None) -> list[PasskeyChallenge]:
    slot = _get_slot(db_path)
    with slot.lock:
        return [PasskeyChallenge.model_validate_json(r["payload_json"]) for r in slot.conn.execute("SELECT payload_json FROM passkey_challenges ORDER BY created_at DESC LIMIT 20").fetchall()]


def record_and_check_velocity(agent_id: str, merchant_name: str, amount_inr: float, db_path: str | None = None, now_ts: float | None = None) -> tuple[int, int, float, int, float]:
    slot = _get_slot(db_path)
    nt = time.time() if now_ts is None else now_ts
    m, amt = merchant_name.strip().lower(), round(float(amount_inr), 2)
    cut60, cut300 = nt - 60.0, nt - 300.0
    with slot.lock:
        vel = _ensure_mem(slot).velocity
        q = vel.get(agent_id)
        if q is None:
            q = deque()
            vel[agent_id] = q
        while q and q[0][0] < cut300: q.popleft()
        q.append((nt, m, amt))
        dup = m_cnt = a_cnt = 0
        m_sum = a_sum = 0.0
        for ts_i, m_i, amt_i in q:
            a_cnt += 1
            a_sum += amt_i
            if m_i == m:
                m_cnt += 1
                m_sum += amt_i
                if amt_i == amt and ts_i >= cut60: dup += 1
        return dup, m_cnt, round(m_sum, 2), a_cnt, round(a_sum, 2)


def record_spend_attempt_for_loop_check(agent_id: str, merchant_name: str, amount_inr: float, db_path: str | None = None) -> int:
    return record_and_check_velocity(agent_id, merchant_name, amount_inr, db_path)[0]


def record_audit_event(trace_id: str, agent_id: str, event_type: str, decision: str, summary: str, metadata: dict | None = None, db_path: str | None = None, now_iso: str | None = None) -> AuditEvent:
    slot = _get_slot(db_path)
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    ev = AuditEvent.model_construct(event_id=fast_id("evt"), trace_id=trace_id, agent_id=agent_id, event_type=event_type, decision=decision, summary=summary, metadata=metadata or {}, created_at=ts)
    with slot.lock:
        mem = _ensure_mem(slot)
        conn = slot.conn
        if not slot.in_batch: conn.execute("BEGIN IMMEDIATE;")
        eh = _audit_hash(mem.last_audit_hash, ev.trace_id, ev.agent_id, ev.event_type, ev.decision, ev.summary, ev.created_at)
        conn.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (ev.event_id, ev.trace_id, ev.agent_id, ev.event_type, ev.decision, ev.summary, json.dumps(ev.metadata) if ev.metadata else "{}", mem.last_audit_hash, eh, ev.created_at))
        if not slot.in_batch: conn.commit()
        mem.last_audit_hash = eh
    return ev


def verify_audit_log_chain(db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        rows = slot.conn.execute("SELECT event_id, trace_id, agent_id, event_type, decision, summary, prev_hash, event_hash, created_at FROM audit_events ORDER BY seq_id ASC").fetchall()
    exp = _GENESIS_HASH
    for r in rows:
        if r["prev_hash"] != exp or _audit_hash(r["prev_hash"], r["trace_id"], r["agent_id"], r["event_type"], r["decision"], r["summary"], r["created_at"]) != r["event_hash"]:
            return {"valid": False, "checked_events": len(rows), "broken_event_id": r["event_id"]}
        exp = r["event_hash"]
    return {"valid": True, "checked_events": len(rows), "broken_event_id": None}


def list_audit_events(limit: int = 40, db_path: str | None = None) -> list[AuditEvent]:
    slot = _get_slot(db_path)
    with slot.lock:
        return [AuditEvent.model_construct(event_id=r["event_id"], trace_id=r["trace_id"], agent_id=r["agent_id"], event_type=r["event_type"], decision=r["decision"], summary=r["summary"], metadata=json.loads(r["metadata_json"]), created_at=r["created_at"]) for r in slot.conn.execute("SELECT * FROM audit_events ORDER BY seq_id DESC LIMIT ?", (limit,)).fetchall()]


def issue_agent_api_key(agent_id: str, label: str = "default", db_path: str | None = None) -> dict:
    raw = f"nmn_{secrets.token_urlsafe(24)}"
    kh, ts = hashlib.sha256(raw.encode("utf-8")).hexdigest(), datetime.now(timezone.utc).isoformat()
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT INTO agent_keys VALUES (?, ?, ?, ?, 0, ?)", (kh, raw[:12], agent_id, label, ts))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
    return {"api_key": raw, "key_prefix": raw[:12], "agent_id": agent_id, "label": label, "created_at": ts}


def verify_agent_api_key(raw_key: str, db_path: str | None = None) -> dict | None:
    if not raw_key: return None
    kh = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    slot = _get_slot(db_path)
    with slot.lock:
        r = slot.conn.execute("SELECT agent_id, label, key_prefix FROM agent_keys WHERE key_hash = ? AND revoked = 0", (kh,)).fetchone()
    return dict(r) if r else None


def save_policy_rule(rule: PolicyRule, db_path: str | None = None) -> PolicyRule:
    slot = _get_slot(db_path)
    with slot.lock:
        slot.conn.execute("INSERT OR REPLACE INTO policy_rules VALUES (?, ?, ?, ?, ?)", (rule.rule_id, rule.agent_id, rule.mode, rule.model_dump_json(), datetime.now(timezone.utc).isoformat()))
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        slot.mem = None
    return rule


def list_policy_rules(agent_id: str | None = None, db_path: str | None = None) -> list[PolicyRule]:
    slot = _get_slot(db_path)
    with slot.lock:
        rules = _ensure_mem(slot).policy_rules
        return [r for r in rules if r.agent_id in ("*", agent_id)] if agent_id else list(rules)


def delete_policy_rule(rule_id: str, db_path: str | None = None) -> bool:
    slot = _get_slot(db_path)
    with slot.lock:
        deleted = slot.conn.execute("DELETE FROM policy_rules WHERE rule_id = ?", (rule_id,)).rowcount > 0
        if not slot.in_batch and slot.conn.in_transaction: slot.conn.commit()
        slot.mem = None
    return deleted


def refund_settled_card_atomic(card_id: str, amount_inr: float, reason: str = "merchant_refund", db_path: str | None = None) -> tuple[bool, str, float, float, float, str, str]:
    slot, ts, ref_amt = _get_slot(db_path), datetime.now(timezone.utc).isoformat(), round(float(amount_inr), 2)
    ref_p = int(round(ref_amt * 100))
    with slot.lock:
        conn = slot.conn
        if not slot.in_batch: conn.execute("BEGIN IMMEDIATE;")
        tx = conn.execute("SELECT agent_id, merchant_name, amount_inr FROM transactions WHERE card_id = ? LIMIT 1", (card_id,)).fetchone()
        if not tx:
            if not slot.in_batch and conn.in_transaction: conn.rollback()
            raise ValueError(f"No settled transaction for card '{card_id}'")
        settled_p = int(round(float(tx["amount_inr"]) * 100))
        prior_p = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM refunds WHERE card_id = ?", (card_id,)).fetchone()[0])
        v_bal = round(float(conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2)
        if ref_p <= 0 or prior_p + ref_p > settled_p:
            if not slot.in_batch: conn.rollback()
            return False, "", 0.0, round(prior_p / 100.0, 2), v_bal, f"Refund exceeds remaining settled amount (INR {(settled_p - prior_p) / 100.0:,.2f}).", tx["agent_id"]
        rid = fast_id("ref")
        conn.execute("INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?)", (rid, card_id, tx["agent_id"], ref_p, reason, ts))
        conn.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr + ?, 2) WHERE vault_id = ?", (ref_amt, DEFAULT_VAULT_ID))
        conn.execute("UPDATE agent_accounts SET spent_today_inr = MAX(0.0, ROUND(spent_today_inr - ?, 2)) WHERE agent_id = ?", (ref_amt, tx["agent_id"]))
        _insert_double_entry(conn, rid, f"merchant:{tx['merchant_name'].strip().lower()}", DEFAULT_VAULT_ID, ref_p, ts)
        new_bal = round(float(conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2)
        if not slot.in_batch: conn.commit()
        slot.mem = None
    return True, rid, ref_amt, round((prior_p + ref_p) / 100.0, 2), new_bal, f"Refunded INR {ref_amt:,.2f} to vault.", tx["agent_id"]


def reconcile_vault_and_ledger(db_path: str | None = None) -> dict:
    slot = _get_slot(db_path)
    with slot.lock:
        _reap_expired_holds(slot)
        conn = slot.conn
        tot = conn.execute("SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount_paise ELSE 0 END),0) AS d, COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE 0 END),0) AS c FROM ledger_entries").fetchone()
        v_flow = int(conn.execute("SELECT COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE -amount_paise END),0) FROM ledger_entries WHERE account_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0])
        escrow_p = int(conn.execute("SELECT COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE -amount_paise END),0) FROM ledger_entries WHERE account_id LIKE 'hold:%'").fetchone()[0])
        holds_p = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0])
        v_bal = float(conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0])
    d_p, c_p = int(tot["d"]), int(tot["c"])
    exp_avail = int(round(DEFAULT_VAULT_BALANCE * 100)) + v_flow
    act_avail = int(round(v_bal * 100)) - holds_p
    balanced = (d_p == c_p)
    reconciled = balanced and (exp_avail == act_avail) and (escrow_p == holds_p)
    return {"reconciled": reconciled, "double_entry_balanced": balanced, "total_debits_paise": d_p, "total_credits_paise": c_p, "expected_available_vault_paise": exp_avail, "actual_available_vault_paise": act_avail, "vault_variance_paise": act_avail - exp_avail, "escrow_ledger_paise": escrow_p, "active_holds_paise": holds_p, "escrow_variance_paise": escrow_p - holds_p}


def export_compliance_bundle(card_id: str | None = None, db_path: str | None = None) -> dict:
    holds = [h.model_dump() for h in list_holds(limit=100, db_path=db_path) if not card_id or h.card_id == card_id]
    mandates = [m for m in list_mandates(limit=100, db_path=db_path) if not card_id or m.get("card_id") == card_id]
    payload = {"vault": get_vault(db_path).model_dump(), "reconciliation": reconcile_vault_and_ledger(db_path), "audit_chain": verify_audit_log_chain(db_path), "holds": holds, "mandates_count": len(mandates), "card_filter": card_id, "signer_key_id": get_default_signer().key_id(), "exported_at": datetime.now(timezone.utc).isoformat()}
    h, sig, pub = sign_mandate(payload)
    return {**payload, "canonical_hash": h, "signature_b64": sig, "public_key_b64": pub}
