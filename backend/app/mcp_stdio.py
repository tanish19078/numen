"""Standard stdio JSON-RPC 2.0 MCP server transport for Claude Desktop, Cursor & local agent runtimes."""

from __future__ import annotations

import argparse, json, sys
from typing import TextIO

from . import ledger, main as app_main


def process_stdio_stream(in_stream: TextIO, out_stream: TextIO, db_path: str | None = None) -> None:
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line: continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}}
            out_stream.write(json.dumps(err, separators=(",", ":")) + "\n")
            out_stream.flush()
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue
        resp = app_main.handle_mcp_rpc(msg, db_path=db_path)
        out_stream.write(json.dumps(resp, separators=(",", ":")) + "\n")
        out_stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="numen-mcp", description="Numen stdio MCP JSON-RPC 2.0 server")
    parser.add_argument("--db", default=None, help="Optional SQLite DB path")
    args = parser.parse_args(argv)
    ledger.init_and_seed_db(args.db)
    process_stdio_stream(sys.stdin, sys.stdout, db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
