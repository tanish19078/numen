"""Numen CLI: serve, mcp, bench, reconcile & compliance proof export."""

from __future__ import annotations

import argparse, json, sys

from . import firewall, ledger, mcp_stdio


def run_server(host: str = "127.0.0.1", port: int = 8000) -> int:
    import uvicorn
    uvicorn.run("app.main:app", host=host, port=port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="numen", description="Numen Agentic Payment Control Plane CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve", help="Run FastAPI control-plane server")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)

    p_mcp = sub.add_parser("mcp", help="Run stdio MCP JSON-RPC 2.0 server")
    p_mcp.add_argument("--db", default=None)

    sub.add_parser("bench", help="Run 240-scenario firewall benchmark")

    p_rec = sub.add_parser("reconcile", help="Run 3-way vault-ledger-escrow reconciliation")
    p_rec.add_argument("--db", default=None)

    p_prf = sub.add_parser("proof", help="Export Ed25519-signed compliance proof bundle")
    p_prf.add_argument("--card-id", default=None)
    p_prf.add_argument("--db", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return run_server(args.host, args.port)
    if args.cmd == "mcp":
        ledger.init_and_seed_db(args.db)
        mcp_stdio.process_stdio_stream(sys.stdin, sys.stdout, db_path=args.db)
        return 0
    if args.cmd == "bench":
        print(firewall.run_240_benchmarks().model_dump_json(indent=2))
        return 0
    if args.cmd == "reconcile":
        ledger.init_and_seed_db(args.db)
        rec = ledger.reconcile_vault_and_ledger(args.db)
        print(json.dumps(rec, indent=2))
        return 0 if rec["reconciled"] else 1
    if args.cmd == "proof":
        ledger.init_and_seed_db(args.db)
        print(json.dumps(ledger.export_compliance_bundle(args.card_id, args.db), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
