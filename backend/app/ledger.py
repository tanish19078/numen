"""High-speed SQLite WAL ledger with thread-local pooled connections, atomic CAS, double-entry paise & hash-chained audits."""

from __future__ import annotations

import hashlib, json, secrets, sqlite3, threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from .core import AgentAccount, AuditEvent, CartMandate, HoldRecord, IntentMandate, MasterVault, PasskeyChallenge, PaymentMandate, PolicyRule, VirtualCard, create_intent_mandate, get_default_signer, get_settings, sign_mandate

DEFAULT_VAULT_ID, DEFAULT_VAULT_NAME, DEFAULT_VAULT_BALANCE = "vault_acme_01", "Acme AI Labs — Operating Vault", 1840000.0
_GENESIS_HASH, _LOCAL = "0" * 64, threading.local()
_PATH_CACHE: dict[str, str] = {}
_NEXT_EXPIRY: dict[str, str] = {}
_POLICY_CACHE: dict[str, list[PolicyRule]] = {}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS master_vault (vault_id TEXT PRIMARY KEY, name TEXT NOT NULL, balance_inr REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'INR');
CREATE TABLE IF NOT EXISTS agent_accounts (agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL, daily_limit_inr REAL NOT NULL, spent_today_inr REAL NOT NULL DEFAULT 0.0, allowed_mccs_json TEXT NOT NULL, intent_mandate_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mandates (mandate_id TEXT PRIMARY KEY, kind TEXT NOT NULL, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS virtual_cards (card_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS passkey_challenges (challenge_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend_history (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, merchant_name TEXT NOT NULL, amount_inr REAL NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions (tx_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, agent_id TEXT NOT NULL, merchant_name TEXT NOT NULL, merchant_mcc TEXT NOT NULL, amount_inr REAL NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_events (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, trace_id TEXT NOT NULL, agent_id TEXT NOT NULL, event_type TEXT NOT NULL, decision TEXT NOT NULL, summary TEXT NOT NULL, metadata_json TEXT NOT NULL, prev_hash TEXT NOT NULL, event_hash TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_entries (seq_id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT UNIQUE NOT NULL, tx_id TEXT NOT NULL, account_id TEXT NOT NULL, direction TEXT NOT NULL, amount_paise INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'INR', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency_keys (agent_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, response_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (agent_id, idempotency_key));
CREATE TABLE IF NOT EXISTS card_holds (hold_id TEXT PRIMARY KEY, card_id TEXT UNIQUE NOT NULL, agent_id TEXT NOT NULL, amount_paise INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS agent_keys (key_hash TEXT PRIMARY KEY, key_prefix TEXT NOT NULL, agent_id TEXT NOT NULL, label TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy_rules (rule_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, mode TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refunds (refund_id TEXT PRIMARY KEY, card_id TEXT NOT NULL, agent_id TEXT NOT NULL, amount_paise INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_holds_status ON card_holds(status, agent_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_spend_hist_agent_ts ON spend_history(agent_id, created_at);
"""


def _audit_hash(prev_hash: str, trace_id: str, agent_id: str, event_type: str, decision: str, summary: str, created_at: str) -> str:
    return hashlib.sha256(f"{prev_hash}|{trace_id}|{agent_id}|{event_type}|{decision}|{summary}|{created_at}".encode("utf-8")).hexdigest()


def _resolve_path(db_path: str | None = None) -> str:
    raw = db_path or get_settings().db_path
    p = _PATH_CACHE.get(raw)
    if p is None:
        p = str(Path(raw).resolve())
        _PATH_CACHE[raw] = p
    return p


@contextmanager
def get_conn(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    path = _resolve_path(db_path)
    conns: dict[str, sqlite3.Connection] = getattr(_LOCAL, "conns", {})
    if not hasattr(_LOCAL, "conns"): _LOCAL.conns = conns
    conn = conns.get(path)
    if conn is None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-16000; PRAGMA mmap_size=67108864; PRAGMA foreign_keys=ON;")
        conns[path] = conn
        _NEXT_EXPIRY.pop(path, None)
        _POLICY_CACHE.pop(path, None)
    try:
        yield conn
        if conn.in_transaction: conn.commit()
    except Exception:
        if conn.in_transaction: conn.rollback()
        raise


def init_schema(db_path: str | None = None) -> None:
    with get_conn(db_path) as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(audit_events)").fetchall()]
        if cols and "event_hash" not in cols: conn.execute("DROP TABLE audit_events;")
        conn.executescript(_SCHEMA_SQL)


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
    conn.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, 'trace_boot', 'system', 'TREASURY_INIT', 'READY', 'Initialized Acme Master Vault (INR 18,40,000).', '{}', ?, ?, ?)", (f"evt_{uuid4().hex[:8]}", _GENESIS_HASH, h, ts))


def init_and_seed_db(db_path: str | None = None) -> None:
    init_schema(db_path)
    with get_conn(db_path) as conn:
        if conn.execute("SELECT COUNT(*) FROM master_vault").fetchone()[0] == 0: _seed(conn)


def reset_demo_state(db_path: str | None = None) -> None:
    init_schema(db_path)
    pk = _resolve_path(db_path)
    _NEXT_EXPIRY.pop(pk, None); _POLICY_CACHE.pop(pk, None)
    with get_conn(db_path) as conn:
        for t in ("audit_events", "ledger_entries", "idempotency_keys", "refunds", "transactions", "spend_history", "passkey_challenges", "card_holds", "agent_keys", "policy_rules", "virtual_cards", "mandates", "agent_accounts", "master_vault"):
            conn.execute(f"DELETE FROM {t}")
        _seed(conn)


def _insert_double_entry(conn: sqlite3.Connection, tx_id: str, debit_acc: str, credit_acc: str, paise: int, ts: str) -> None:
    conn.execute("INSERT INTO ledger_entries (entry_id, tx_id, account_id, direction, amount_paise, currency, created_at) VALUES (?, ?, ?, 'DEBIT', ?, 'INR', ?)", (f"le_{uuid4().hex[:10]}", tx_id, debit_acc, paise, ts))
    conn.execute("INSERT INTO ledger_entries (entry_id, tx_id, account_id, direction, amount_paise, currency, created_at) VALUES (?, ?, ?, 'CREDIT', ?, 'INR', ?)", (f"le_{uuid4().hex[:10]}", tx_id, credit_acc, paise, ts))

def _reap_expired_holds(conn: sqlite3.Connection, now_iso: str | None = None, path_key: str | None = None, force: bool = False) -> int:
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    if path_key and not force and path_key in _NEXT_EXPIRY:
        nxt = _NEXT_EXPIRY[path_key]
        if nxt == "" or ts < nxt: return 0
    rows = conn.execute("SELECT hold_id, card_id, amount_paise FROM card_holds WHERE status = 'HELD' AND expires_at < ?", (ts,)).fetchall()
    reaped = 0
    for r in rows:
        if conn.execute("UPDATE card_holds SET status = 'EXPIRED', resolved_at = ? WHERE hold_id = ? AND status = 'HELD'", (ts, r["hold_id"])).rowcount == 1:
            vc = conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ? AND status = 'ACTIVE'", (r["card_id"],)).fetchone()
            if vc:
                c = VirtualCard.model_validate_json(vc["payload_json"]).model_copy(update={"status": "EXPIRED"})
                conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ? AND status = 'ACTIVE'", (c.model_dump_json(), c.card_id))
            _insert_double_entry(conn, f"exp_{r['card_id']}", f"hold:{r['card_id']}", DEFAULT_VAULT_ID, int(r["amount_paise"]), ts)
            reaped += 1
    if path_key:
        mn = conn.execute("SELECT MIN(expires_at) FROM card_holds WHERE status = 'HELD'").fetchone()[0]
        _NEXT_EXPIRY[path_key] = mn or ""
    return reaped

def _reserved_map(conn: sqlite3.Connection, path_key: str | None = None) -> tuple[float, dict[str, float]]:
    _reap_expired_holds(conn, path_key=path_key)
    rows = conn.execute("SELECT agent_id, COALESCE(SUM(amount_paise), 0) AS p FROM card_holds WHERE status = 'HELD' GROUP BY agent_id").fetchall()
    return round(sum(int(r["p"]) for r in rows) / 100.0, 2), {r["agent_id"]: round(int(r["p"]) / 100.0, 2) for r in rows}

def reap_expired_holds(db_path: str | None = None) -> dict:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        n = _reap_expired_holds(conn, path_key=pk, force=True)
        res_p = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0])
    return {"reaped_count": n, "vault_reserved_inr": round(res_p / 100.0, 2)}

def _row_agent(r: sqlite3.Row, reserved_inr: float = 0.0) -> AgentAccount:
    return AgentAccount(agent_id=r["agent_id"], name=r["name"], role=r["role"], status=r["status"], daily_limit_inr=float(r["daily_limit_inr"]), spent_today_inr=float(r["spent_today_inr"]), reserved_inr=reserved_inr, allowed_mccs=json.loads(r["allowed_mccs_json"]), intent_mandate_id=r["intent_mandate_id"])

def get_vault(db_path: str | None = None) -> MasterVault:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        vault_res, _ = _reserved_map(conn, pk)
        r = conn.execute("SELECT * FROM master_vault LIMIT 1").fetchone()
    return MasterVault(vault_id=r["vault_id"], name=r["name"], balance_inr=round(float(r["balance_inr"]), 2), reserved_inr=vault_res, currency=r["currency"])

def list_agents(db_path: str | None = None) -> list[AgentAccount]:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _, by_agent = _reserved_map(conn, pk)
        return [_row_agent(r, by_agent.get(r["agent_id"], 0.0)) for r in conn.execute("SELECT * FROM agent_accounts ORDER BY agent_id").fetchall()]

def get_agent(agent_id: str, db_path: str | None = None) -> AgentAccount | None:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _, by_agent = _reserved_map(conn, pk)
        r = conn.execute("SELECT * FROM agent_accounts WHERE agent_id = ?", (agent_id,)).fetchone()
    return _row_agent(r, by_agent.get(agent_id, 0.0)) if r else None

def get_agent_and_mandate(agent_id: str, db_path: str | None = None) -> tuple[AgentAccount | None, IntentMandate | None]:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _reap_expired_holds(conn, path_key=pk)
        r = conn.execute("SELECT a.*, m.payload_json AS m_json, COALESCE((SELECT SUM(amount_paise) FROM card_holds WHERE agent_id = a.agent_id AND status = 'HELD'), 0) AS res_p FROM agent_accounts a LEFT JOIN mandates m ON m.mandate_id = a.intent_mandate_id AND m.kind = 'INTENT' WHERE a.agent_id = ?", (agent_id,)).fetchone()
    if not r: return None, None
    return _row_agent(r, round(int(r["res_p"]) / 100.0, 2)), (IntentMandate.model_validate_json(r["m_json"]) if r["m_json"] else None)

def set_agent_status(agent_id: str, status: str, db_path: str | None = None) -> AgentAccount | None:
    with get_conn(db_path) as conn: conn.execute("UPDATE agent_accounts SET status = ? WHERE agent_id = ?", (status, agent_id))
    return get_agent(agent_id, db_path)

def get_mandate_obj(mandate_id: str, kind: str, cls: type, db_path: str | None = None):
    with get_conn(db_path) as conn: r = conn.execute("SELECT payload_json FROM mandates WHERE mandate_id = ? AND kind = ?", (mandate_id, kind)).fetchone()
    return cls.model_validate_json(r["payload_json"]) if r else None

def get_intent_mandate(mid: str, db_path: str | None = None) -> IntentMandate | None:
    return get_mandate_obj(mid, "INTENT", IntentMandate, db_path)

def save_mandate(mandate_id: str, kind: str, agent_id: str, payload_json: str, created_at: str, db_path: str | None = None) -> None:
    with get_conn(db_path) as conn: conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, ?, ?, ?, ?)", (mandate_id, kind, agent_id, payload_json, created_at))

def update_agent_intent_mandate(m: IntentMandate, db_path: str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, 'INTENT', ?, ?, ?)", (m.mandate_id, m.agent_id, m.model_dump_json(), m.issued_at))
        conn.execute("UPDATE agent_accounts SET daily_limit_inr = ?, allowed_mccs_json = ?, intent_mandate_id = ? WHERE agent_id = ?", (m.max_daily_inr, json.dumps(m.allowed_mccs), m.mandate_id, m.agent_id))

def list_mandates(limit: int = 40, db_path: str | None = None) -> list[dict]:
    with get_conn(db_path) as conn: return [{**json.loads(r["payload_json"]), "kind": r["kind"]} for r in conn.execute("SELECT kind, payload_json FROM mandates ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]

def save_virtual_card(card: VirtualCard, db_path: str | None = None) -> None:
    with get_conn(db_path) as conn: conn.execute("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", (card.card_id, card.agent_id, card.model_dump_json(), card.status, card.created_at, card.expires_at))

def _check_expiry(conn: sqlite3.Connection, raw_json: str) -> VirtualCard:
    c = VirtualCard.model_validate_json(raw_json)
    if c.status == "ACTIVE" and datetime.now(timezone.utc) > datetime.fromisoformat(c.expires_at):
        c = c.model_copy(update={"status": "EXPIRED"})
        conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'EXPIRED' WHERE card_id = ?", (c.model_dump_json(), c.card_id))
    return c

def get_virtual_card(card_id: str, db_path: str | None = None) -> VirtualCard | None:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _reap_expired_holds(conn, path_key=pk)
        r = conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (card_id,)).fetchone()
        return _check_expiry(conn, r["payload_json"]) if r else None

def list_virtual_cards(limit: int = 25, db_path: str | None = None) -> list[VirtualCard]:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _reap_expired_holds(conn, path_key=pk)
        return [_check_expiry(conn, r["payload_json"]) for r in conn.execute("SELECT payload_json FROM virtual_cards ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]

def mint_card_with_hold_atomic(cm: CartMandate, pm: PaymentMandate, card: VirtualCard, db_path: str | None = None, audit_info: tuple[str, str, str, str] | None = None) -> tuple[bool, str]:
    pk, ts, amt_paise = _resolve_path(db_path), datetime.now(timezone.utc).isoformat(), int(round(card.exact_amount_inr * 100))
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        _reap_expired_holds(conn, ts, path_key=pk)
        ag = conn.execute("SELECT status, daily_limit_inr, spent_today_inr FROM agent_accounts WHERE agent_id = ?", (card.agent_id,)).fetchone()
        v = conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()
        ag_res = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE agent_id = ? AND status = 'HELD'", (card.agent_id,)).fetchone()[0]) / 100.0
        v_res = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0
        if not ag or ag["status"] != "ACTIVE" or (float(ag["daily_limit_inr"]) - float(ag["spent_today_inr"]) - ag_res) + 1e-6 < card.exact_amount_inr:
            conn.rollback(); return False, "RESERVATION_EXCEEDS_DAILY_LIMIT"
        if not v or (float(v["balance_inr"]) - v_res) + 1e-6 < card.exact_amount_inr:
            conn.rollback(); return False, "RESERVATION_EXCEEDS_VAULT_FUNDS"
        conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, 'CART', ?, ?, ?)", (cm.cart_id, card.agent_id, cm.model_dump_json(), cm.issued_at))
        conn.execute("INSERT OR REPLACE INTO mandates VALUES (?, 'PAYMENT', ?, ?, ?)", (pm.payment_mandate_id, card.agent_id, pm.model_dump_json(), pm.issued_at))
        conn.execute("INSERT OR REPLACE INTO virtual_cards VALUES (?, ?, ?, ?, ?, ?)", (card.card_id, card.agent_id, card.model_dump_json(), card.status, card.created_at, card.expires_at))
        conn.execute("INSERT INTO card_holds VALUES (?, ?, ?, ?, 'HELD', ?, ?, NULL)", (f"hold_{uuid4().hex[:10]}", card.card_id, card.agent_id, amt_paise, card.created_at, card.expires_at))
        _insert_double_entry(conn, f"hold_{card.card_id}", DEFAULT_VAULT_ID, f"hold:{card.card_id}", amt_paise, ts)
        if audit_info: _append_audit_in_conn(conn, audit_info[0], card.agent_id, audit_info[1], audit_info[2], audit_info[3])
        cur_nxt = _NEXT_EXPIRY.get(pk)
        _NEXT_EXPIRY[pk] = card.expires_at if not cur_nxt else min(cur_nxt, card.expires_at)
    return True, "HELD"

def void_card_hold_atomic(card_id: str, db_path: str | None = None) -> tuple[bool, str, float, float, str, str]:
    pk, ts = _resolve_path(db_path), datetime.now(timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        _reap_expired_holds(conn, ts, path_key=pk)
        r = conn.execute("SELECT payload_json FROM virtual_cards WHERE card_id = ?", (card_id,)).fetchone()
        if not r: raise ValueError(f"Virtual card '{card_id}' not found")
        card = VirtualCard.model_validate_json(r["payload_json"])
        h = conn.execute("SELECT hold_id, amount_paise, status FROM card_holds WHERE card_id = ?", (card_id,)).fetchone()
        if card.status != "ACTIVE" or not h or h["status"] != "HELD":
            v_res = round(int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2)
            return False, card.status, 0.0, v_res, f"Card is {card.status} and cannot be voided.", card.agent_id
        voided_card = card.model_copy(update={"status": "VOIDED"})
        conn.execute("UPDATE virtual_cards SET payload_json = ?, status = 'VOIDED' WHERE card_id = ?", (voided_card.model_dump_json(), card_id))
        conn.execute("UPDATE card_holds SET status = 'RELEASED', resolved_at = ? WHERE hold_id = ?", (ts, h["hold_id"]))
        _insert_double_entry(conn, f"void_{card_id}", f"hold:{card_id}", DEFAULT_VAULT_ID, int(h["amount_paise"]), ts)
        v_res = round(int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM card_holds WHERE status = 'HELD'").fetchone()[0]) / 100.0, 2)
        rel_inr = round(int(h["amount_paise"]) / 100.0, 2)
        _NEXT_EXPIRY.pop(pk, None)
    return True, "VOIDED", rel_inr, v_res, f"Voided card *{card.pan[-4:]} and released INR {rel_inr:,.2f} hold.", card.agent_id

def list_holds(limit: int = 50, status: str | None = None, db_path: str | None = None) -> list[HoldRecord]:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _reap_expired_holds(conn, path_key=pk)
        rows = conn.execute("SELECT * FROM card_holds WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit)).fetchall() if status else conn.execute("SELECT * FROM card_holds ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [HoldRecord(**dict(r)) for r in rows]

def get_idempotent_evaluation(agent_id: str, key: str, db_path: str | None = None) -> str | None:
    with get_conn(db_path) as conn: r = conn.execute("SELECT response_json FROM idempotency_keys WHERE agent_id = ? AND idempotency_key = ?", (agent_id, key)).fetchone()
    return r["response_json"] if r else None

def save_idempotent_evaluation(agent_id: str, key: str, resp_json: str, db_path: str | None = None) -> None:
    with get_conn(db_path) as conn: conn.execute("INSERT OR IGNORE INTO idempotency_keys VALUES (?, ?, ?, ?)", (agent_id, key, resp_json, datetime.now(timezone.utc).isoformat()))


def settle_card_atomic(card: VirtualCard, amount_inr: float, db_path: str | None = None) -> tuple[bool, str, MasterVault | None]:
    ts, amt = datetime.now(timezone.utc).isoformat(), round(float(amount_inr), 2)
    paise, tx_id, merch_acc = int(round(amt * 100)), f"tx_{uuid4().hex[:10]}", f"merchant:{card.merchant_name.strip().lower()}"
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        hold = conn.execute("SELECT amount_paise FROM card_holds WHERE card_id = ? AND status = 'HELD'", (card.card_id,)).fetchone()
        if conn.execute("UPDATE virtual_cards SET payload_json = ?, status = ? WHERE card_id = ? AND status = 'ACTIVE'", (card.model_dump_json(), card.status, card.card_id)).rowcount != 1:
            conn.rollback(); return False, "CARD_ALREADY_SETTLED_OR_CONFLICT", None
        if conn.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr - ?, 2) WHERE vault_id = ? AND balance_inr >= ?", (amt, DEFAULT_VAULT_ID, amt)).rowcount != 1:
            conn.rollback(); return False, "INSUFFICIENT_VAULT_FUNDS", None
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
        _NEXT_EXPIRY.pop(_resolve_path(db_path), None)
    return True, "SETTLED", get_vault(db_path)


def list_ledger_entries(limit: int = 100, db_path: str | None = None) -> dict:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT entry_id, tx_id, account_id, direction, amount_paise, currency, created_at FROM ledger_entries ORDER BY seq_id DESC LIMIT ?", (limit,)).fetchall()
        tot = conn.execute("SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount_paise ELSE 0 END),0) AS d, COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount_paise ELSE 0 END),0) AS c FROM ledger_entries").fetchone()
        return {"entries": [dict(r) for r in rows], "total_debits_paise": int(tot["d"]), "total_credits_paise": int(tot["c"]), "balanced": int(tot["d"]) == int(tot["c"])}

def save_passkey_challenge(ch: PasskeyChallenge, db_path: str | None = None) -> None:
    with get_conn(db_path) as conn: conn.execute("INSERT OR REPLACE INTO passkey_challenges VALUES (?, ?, ?, ?, ?)", (ch.challenge_id, ch.agent_id, ch.model_dump_json(), ch.status, ch.created_at))

def get_passkey_challenge(cid: str, db_path: str | None = None) -> PasskeyChallenge | None:
    with get_conn(db_path) as conn: r = conn.execute("SELECT payload_json FROM passkey_challenges WHERE challenge_id = ?", (cid,)).fetchone()
    return PasskeyChallenge.model_validate_json(r["payload_json"]) if r else None

def list_passkeys(db_path: str | None = None) -> list[PasskeyChallenge]:
    with get_conn(db_path) as conn: return [PasskeyChallenge.model_validate_json(r["payload_json"]) for r in conn.execute("SELECT payload_json FROM passkey_challenges ORDER BY created_at DESC LIMIT 20").fetchall()]

def record_and_check_velocity(agent_id: str, merchant_name: str, amount_inr: float, db_path: str | None = None) -> tuple[int, int, float, int, float]:
    now = datetime.now(timezone.utc)
    cut60, cut300, m, amt = (now - timedelta(seconds=60)).isoformat(), (now - timedelta(seconds=300)).isoformat(), merchant_name.strip().lower(), round(float(amount_inr), 2)
    with get_conn(db_path) as conn:
        conn.execute("INSERT INTO spend_history (agent_id, merchant_name, amount_inr, created_at) VALUES (?, ?, ?, ?)", (agent_id, m, amt, now.isoformat()))
        dup = int(conn.execute("SELECT COUNT(*) FROM spend_history WHERE agent_id = ? AND merchant_name = ? AND amount_inr = ? AND created_at >= ?", (agent_id, m, amt, cut60)).fetchone()[0])
        mr = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(amount_inr), 0.0) AS s FROM spend_history WHERE agent_id = ? AND merchant_name = ? AND created_at >= ?", (agent_id, m, cut300)).fetchone()
        ar = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(amount_inr), 0.0) AS s FROM spend_history WHERE agent_id = ? AND created_at >= ?", (agent_id, cut300)).fetchone()
        return dup, int(mr["c"]), round(float(mr["s"]), 2), int(ar["c"]), round(float(ar["s"]), 2)

def record_spend_attempt_for_loop_check(agent_id: str, merchant_name: str, amount_inr: float, db_path: str | None = None) -> int:
    return record_and_check_velocity(agent_id, merchant_name, amount_inr, db_path)[0]

def _append_audit_in_conn(conn: sqlite3.Connection, trace_id: str, agent_id: str, event_type: str, decision: str, summary: str, metadata: dict | None = None) -> AuditEvent:
    ev = AuditEvent(event_id=f"evt_{uuid4().hex[:8]}", trace_id=trace_id, agent_id=agent_id, event_type=event_type, decision=decision, summary=summary, metadata=metadata or {}, created_at=datetime.now(timezone.utc).isoformat())
    last = conn.execute("SELECT event_hash FROM audit_events ORDER BY seq_id DESC LIMIT 1").fetchone()
    prev = last["event_hash"] if last else _GENESIS_HASH
    eh = _audit_hash(prev, ev.trace_id, ev.agent_id, ev.event_type, ev.decision, ev.summary, ev.created_at)
    conn.execute("INSERT INTO audit_events (event_id, trace_id, agent_id, event_type, decision, summary, metadata_json, prev_hash, event_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (ev.event_id, ev.trace_id, ev.agent_id, ev.event_type, ev.decision, ev.summary, json.dumps(ev.metadata), prev, eh, ev.created_at))
    return ev

def record_audit_event(trace_id: str, agent_id: str, event_type: str, decision: str, summary: str, metadata: dict | None = None, db_path: str | None = None) -> AuditEvent:
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        return _append_audit_in_conn(conn, trace_id, agent_id, event_type, decision, summary, metadata)

def verify_audit_log_chain(db_path: str | None = None) -> dict:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT event_id, trace_id, agent_id, event_type, decision, summary, prev_hash, event_hash, created_at FROM audit_events ORDER BY seq_id ASC").fetchall()
    exp = _GENESIS_HASH
    for r in rows:
        if r["prev_hash"] != exp or _audit_hash(r["prev_hash"], r["trace_id"], r["agent_id"], r["event_type"], r["decision"], r["summary"], r["created_at"]) != r["event_hash"]:
            return {"valid": False, "checked_events": len(rows), "broken_event_id": r["event_id"]}
        exp = r["event_hash"]
    return {"valid": True, "checked_events": len(rows), "broken_event_id": None}

def list_audit_events(limit: int = 40, db_path: str | None = None) -> list[AuditEvent]:
    with get_conn(db_path) as conn:
        return [AuditEvent(event_id=r["event_id"], trace_id=r["trace_id"], agent_id=r["agent_id"], event_type=r["event_type"], decision=r["decision"], summary=r["summary"], metadata=json.loads(r["metadata_json"]), created_at=r["created_at"]) for r in conn.execute("SELECT * FROM audit_events ORDER BY seq_id DESC LIMIT ?", (limit,)).fetchall()]

def issue_agent_api_key(agent_id: str, label: str = "default", db_path: str | None = None) -> dict:
    raw = f"nmn_{secrets.token_urlsafe(24)}"
    kh, ts = hashlib.sha256(raw.encode("utf-8")).hexdigest(), datetime.now(timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        conn.execute("INSERT INTO agent_keys VALUES (?, ?, ?, ?, 0, ?)", (kh, raw[:12], agent_id, label, ts))
    return {"api_key": raw, "key_prefix": raw[:12], "agent_id": agent_id, "label": label, "created_at": ts}

def verify_agent_api_key(raw_key: str, db_path: str | None = None) -> dict | None:
    if not raw_key: return None
    kh = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    with get_conn(db_path) as conn:
        r = conn.execute("SELECT agent_id, label, key_prefix FROM agent_keys WHERE key_hash = ? AND revoked = 0", (kh,)).fetchone()
    return dict(r) if r else None

def save_policy_rule(rule: PolicyRule, db_path: str | None = None) -> PolicyRule:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        conn.execute("INSERT OR REPLACE INTO policy_rules VALUES (?, ?, ?, ?, ?)", (rule.rule_id, rule.agent_id, rule.mode, rule.model_dump_json(), datetime.now(timezone.utc).isoformat()))
    _POLICY_CACHE.pop(pk, None)
    return rule

def list_policy_rules(agent_id: str | None = None, db_path: str | None = None) -> list[PolicyRule]:
    pk = _resolve_path(db_path)
    rules = _POLICY_CACHE.get(pk)
    if rules is None:
        with get_conn(db_path) as conn:
            rules = [PolicyRule.model_validate_json(r["payload_json"]) for r in conn.execute("SELECT payload_json FROM policy_rules ORDER BY created_at ASC").fetchall()]
        _POLICY_CACHE[pk] = rules
    return [r for r in rules if r.agent_id in ("*", agent_id)] if agent_id else list(rules)

def delete_policy_rule(rule_id: str, db_path: str | None = None) -> bool:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        deleted = conn.execute("DELETE FROM policy_rules WHERE rule_id = ?", (rule_id,)).rowcount > 0
    _POLICY_CACHE.pop(pk, None)
    return deleted

def refund_settled_card_atomic(card_id: str, amount_inr: float, reason: str = "merchant_refund", db_path: str | None = None) -> tuple[bool, str, float, float, float, str, str]:
    ts, ref_amt = datetime.now(timezone.utc).isoformat(), round(float(amount_inr), 2)
    ref_p = int(round(ref_amt * 100))
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        tx = conn.execute("SELECT agent_id, merchant_name, amount_inr FROM transactions WHERE card_id = ? LIMIT 1", (card_id,)).fetchone()
        if not tx: raise ValueError(f"No settled transaction for card '{card_id}'")
        settled_p = int(round(float(tx["amount_inr"]) * 100))
        prior_p = int(conn.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM refunds WHERE card_id = ?", (card_id,)).fetchone()[0])
        v_bal = round(float(conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2)
        if ref_p <= 0 or prior_p + ref_p > settled_p:
            conn.rollback()
            return False, "", 0.0, round(prior_p / 100.0, 2), v_bal, f"Refund exceeds remaining settled amount (INR {(settled_p - prior_p) / 100.0:,.2f}).", tx["agent_id"]
        rid = f"ref_{uuid4().hex[:10]}"
        conn.execute("INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?)", (rid, card_id, tx["agent_id"], ref_p, reason, ts))
        conn.execute("UPDATE master_vault SET balance_inr = ROUND(balance_inr + ?, 2) WHERE vault_id = ?", (ref_amt, DEFAULT_VAULT_ID))
        conn.execute("UPDATE agent_accounts SET spent_today_inr = MAX(0.0, ROUND(spent_today_inr - ?, 2)) WHERE agent_id = ?", (ref_amt, tx["agent_id"]))
        _insert_double_entry(conn, rid, f"merchant:{tx['merchant_name'].strip().lower()}", DEFAULT_VAULT_ID, ref_p, ts)
        new_bal = round(float(conn.execute("SELECT balance_inr FROM master_vault WHERE vault_id = ?", (DEFAULT_VAULT_ID,)).fetchone()[0]), 2)
    return True, rid, ref_amt, round((prior_p + ref_p) / 100.0, 2), new_bal, f"Refunded INR {ref_amt:,.2f} to vault.", tx["agent_id"]

def reconcile_vault_and_ledger(db_path: str | None = None) -> dict:
    pk = _resolve_path(db_path)
    with get_conn(db_path) as conn:
        _reap_expired_holds(conn, path_key=pk)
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
