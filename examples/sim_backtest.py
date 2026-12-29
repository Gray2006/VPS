#!/usr/bin/env python
"""Synthetic demonstration; deterministic next-open replay, no exchange or credentials."""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quantlab.crypto.backtest import run_backtest


def make_bars(symbol: str, n: int = 200) -> list[dict]:
    rng = random.Random(sum(ord(ch) for ch in symbol) * 7919)
    drift = {"BTCUSDT": .0008, "ETHUSDT": .0005, "SOLUSDT": .0002, "DOGEUSDT": -.0004}.get(symbol, 0)
    vol = {"BTCUSDT": .012, "ETHUSDT": .016, "SOLUSDT": .022, "DOGEUSDT": .028}.get(symbol, .015)
    price = 100.
    out = []
    for i in range(n):
        opening = price * math.exp(rng.gauss(0, vol * .2))
        price = opening * math.exp(drift + rng.gauss(0, vol))
        out.append({"t": 1_700_000_000_000 + i * 3_600_000, "o": opening,
                    "h": max(price, opening) * (1 + abs(rng.gauss(0, vol * .5))),
                    "l": min(price, opening) * math.exp(-abs(rng.gauss(0, vol * .5))),
                    "c": price, "v": abs(rng.gauss(1_000_000, 200_000))})
    return out


def main() -> int:
    # Redirected Windows console streams otherwise inherit legacy code pages.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"]
    history = {s: make_bars(s) for s in symbols}
    as_of_ms = history["BTCUSDT"][-1]["t"] + 3_600_000
    result = run_backtest(symbols, history=history, as_of_ms=as_of_ms, initial=10_000.)
    if not result["ok"]:
        print(result)
        return 1
    print(json.dumps({k: result[k] for k in ("schema", "snapshot_sha256", "summary", "ledger",
                                           "concentration", "assumptions", "n_trades")},
                     ensure_ascii=False, indent=2))
    print("合成数据：不证明收益，不模拟真实永续合约资金费、杠杆和强平。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
