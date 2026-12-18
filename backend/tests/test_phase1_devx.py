"""Phase 1 tests: NumenClient SDK, @guard_spend, OpenAI tool export, stdio MCP server & CLI."""

from __future__ import annotations

import io, json
import pytest
from fastapi.testclient import TestClient

from app import cli, core, ledger, mcp_stdio
from app.main import app
from app.sdk import NumenClient, export_openai_tools, guard_spend


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "phase1.db")
    monkeypatch.setenv("NUMEN_DB_PATH", db_file)
    core.get_settings.cache_clear()
    ledger.init_and_seed_db(db_file)
    yield db_file
    ledger.close_all_connections()
    core.reset_key_registry()
    core.get_settings.cache_clear()


def test_sdk_client_guard_decorator_and_openai_tools(temp_db):
    tools = export_openai_tools()
    assert len(tools) == 4 and {t["function"]["name"] for t in tools} >= {"request_scoped_card", "void_ephemeral_card"}

    with TestClient(app) as tc:
        sdk = NumenClient(client=tc)
        ev = sdk.request_card("agent-devops", "RunPod Cloud", "runpod.io", "CLOUD", 1200.0, auto_idempotency=True)
        assert ev["decision"] == "MINTED"
        cid = ev["virtual_card"]["card_id"]
        assert sdk.charge_card(cid, "RunPod Cloud", "CLOUD", 800.0, allow_partial=True)["approved"] is True
        assert sdk.refund_card(cid, 200.0)["refunded"] is True

        ev2 = sdk.request_card("agent-devops", "RunPod Cloud", "runpod.io", "CLOUD", 500.0)
        assert sdk.void_card(ev2["virtual_card"]["card_id"])["voided"] is True
        assert sdk.reconcile()["reconciled"] is True
        proof = sdk.compliance_proof(cid)
        assert core.verify_mandate(proof, proof["signature_b64"], proof["public_key_b64"], check_expiry=False) is True

        @guard_spend(sdk, "agent-devops", "RunPod Cloud", "runpod.io", "CLOUD", amount_inr=lambda hrs: hrs * 300.0)
        def rent_gpu(hrs: int, numen_eval=None):
            return numen_eval["virtual_card"]["exact_amount_inr"]

        assert rent_gpu(2) == 600.0

        @guard_spend(sdk, "agent-devops", "Spoof", "runp0d.io", "CLOUD", amount_inr=500.0)
        def bad_call(): return "never"

        with pytest.raises(PermissionError, match="BLOCKED"):
            bad_call()


def test_mcp_stdio_transport_and_cli(temp_db, capsys):
    in_lines = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),  # notification -> no output
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "request_scoped_card", "arguments": {"agent_id": "agent-devops", "merchant_name": "RunPod Cloud", "merchant_domain": "runpod.io", "merchant_mcc": "CLOUD", "amount_inr": 900.0}}}),
        "{malformed-json",
    ]) + "\n"
    out = io.StringIO()
    mcp_stdio.process_stdio_stream(io.StringIO(in_lines), out, db_path=temp_db)
    resps = [json.loads(line) for line in out.getvalue().strip().splitlines()]
    assert len(resps) == 4
    assert resps[0]["result"]["protocolVersion"] == "2025-03-26"
    assert len(resps[1]["result"]["tools"]) == 4
    assert resps[2]["result"]["structuredContent"]["decision"] == "MINTED"
    assert resps[3]["error"]["code"] == -32700

    assert cli.main(["bench"]) == 0
    assert json.loads(capsys.readouterr().out)["total_cases"] == 240
    assert cli.main(["reconcile", "--db", temp_db]) == 0
    assert json.loads(capsys.readouterr().out)["reconciled"] is True
