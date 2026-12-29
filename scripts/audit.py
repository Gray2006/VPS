#!/usr/bin/env python
"""Offline fill audit. Never logs into exchange; requires exported files and specifications."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quantlab.crypto.attribution import audit_fills  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="离线成交归因审计（不访问账户）")
    ap.add_argument("--fills-file", type=Path, required=True)
    ap.add_argument("--contracts-file", type=Path, required=True)
    ap.add_argument("--provenance-file", type=Path)
    ap.add_argument("--equity", type=float, help="回放起始权益（非当前账户余额）")
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()

    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    try:
        r = audit_fills(read(args.fills_file), read(args.contracts_file),
                        read(args.provenance_file) if args.provenance_file else None,
                        initial_equity=args.equity)
        encoded = json.dumps(r, indent=2, ensure_ascii=False, allow_nan=False)
        if args.json:
            args.json.write_text(encoded + "\n", encoding="utf-8")
        else:
            print(encoded)
        return 0
    except (OSError, ValueError, TypeError, KeyError) as exc:
        ap.exit(1, f"invalid audit input: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
