"""Phase 2 tests: Admin RBAC, AES-GCM encrypted persistent keystore, rate limiting & batch size cap."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import core, ledger, main as app_main


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "phase2.db")
    monkeypatch.setenv("NUMEN_DB_PATH", db_file)
    core.get_settings.cache_clear()
    app_main._RATE_LIMITER.reset()
    ledger.init_and_seed_db(db_file)
    yield db_file
    ledger.close_all_connections()
    app_main._RATE_LIMITER.reset()
    core.reset_key_registry()
    core.get_settings.cache_clear()


def test_admin_rbac_and_encrypted_persistent_keystore(temp_db, monkeypatch):
    monkeypatch.setenv("NUMEN_ADMIN_KEY", "adm_super_secret_key")
    core.get_settings.cache_clear()
    with TestClient(app_main.app) as client:
        k_dev = client.post("/api/auth/keys", json={"agent_id": "agent-devops"}, headers={"X-Agent-Key": "adm_super_secret_key"}).json()["api_key"]
        assert client.post("/api/keys/rotate", headers={"X-Agent-Key": k_dev}).status_code == 403
        assert client.post("/api/policies", json={"rule_id": "r1", "name": "test"}, headers={"X-Agent-Key": k_dev}).status_code == 403

        rot = client.post("/api/keys/rotate", headers={"X-Agent-Key": "adm_super_secret_key"}).json()
        active_pub = rot["public_key_b64"]
        assert len(ledger.load_signing_keys(temp_db)) == 2

        # Simulate full process restart: clear in-memory registry and reload from encrypted SQLite keystore
        core.reset_key_registry()
        ledger.init_and_seed_db(temp_db)
        assert core.get_default_signer().public_key_b64() == active_pub
        assert len(core.list_signing_keys()) == 2


def test_rate_limiter_and_batch_size_cap(temp_db, monkeypatch):
    monkeypatch.setenv("NUMEN_RATE_LIMIT_RPM", "2")
    monkeypatch.setenv("NUMEN_MAX_BATCH_SIZE", "2")
    core.get_settings.cache_clear()
    body = {"agent_id": "agent-devops", "merchant_name": "RunPod Cloud", "merchant_domain": "runpod.io", "merchant_mcc": "CLOUD", "amount_inr": 100.0}
    with TestClient(app_main.app) as client:
        assert client.post("/api/spend/batch", json=[body, body, body]).status_code == 400
        assert client.post("/api/spend/evaluate", json=body).status_code == 200
        assert client.post("/api/spend/evaluate", json={**body, "amount_inr": 101.0}).status_code == 200
        assert client.post("/api/spend/evaluate", json={**body, "amount_inr": 102.0}).status_code == 429
