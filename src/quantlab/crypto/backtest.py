"""Historical replay entry point; offline snapshots are reproducible and never place orders."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .research import INTERVALS, replay, screen


def load_history(pool: list[str], bar: str, bars: int = 1000) -> dict[str, list[dict]]:
    """拉历史。Binance 单次上限 1000 根,不够就往前翻页。"""
    from . import feed
    out: dict[str, list[dict]] = {}
    for sym in pool:
        chunks: list[list[dict]] = []
        got = 0
        end = None
        try:
            first = feed.klines(sym, bar, 1000)
        except Exception:
            continue
        if not first:
            continue
        chunks.append(first)
        got = len(first)
        while got < bars:
            end = int(first[0]["t"]) - 1
            try:
                more = feed.klines(sym, bar, 1000, end_time=end)
            except Exception:
                break
            if not more:
                break
            chunks.insert(0, more)
            got += len(more)
            first = more
        merged: list[dict] = []
        for ch in chunks:
            merged.extend(ch)
        # 去重 + 排序 + 只留需要的尾部
        seen = set()
        clean = []
        for b in merged:
            t = int(b["t"])
            if t in seen:
                continue
            seen.add(t)
            clean.append(b)
        clean.sort(key=lambda x: int(x["t"]))
        out[sym] = clean[-bars:]
    return out


def run_backtest(pool: list[str], bar: str = "1h", bars: int = 1000,
                 initial: float = 100000.0, params: dict | None = None,
                 fee_rate: float = 0.001, slippage_bps: float = 2.0,
                 max_positions: int = 6, top_pct: float = 0.20,
                 cooldown_bars: int = 18, breadth_min: float = 0.30,
                 min_hold_bars: int = 0, weights: dict | None = None,
                 strict_regime: bool = True, max_atr: float = 0.0,
                 leverage: float = 1.0, maintenance_margin: float = 0.005,
                 scalp: bool = False, scalp_take: float = 0.004,
                 scalp_stop: float = 0.006, min_edge: float = 0.0,
                 allow_short: bool = False, *, history: dict | None = None,
                 as_of_ms: int | None = None, funding_rate_per_bar: float | None = None) -> dict:
    try:
        if history is not None and as_of_ms is None:
            raise ValueError("offline history requires explicit as_of_ms")
        cutoff = as_of_ms if as_of_ms is not None else int(time.time() * 1000)
        if history is None:
            if bar not in INTERVALS:
                raise ValueError("unsupported bar")
            history = load_history(pool, bar, bars + 1)
            width = INTERVALS[bar] * 1000
            history = {s: [b for b in rows if b["t"] + width <= cutoff][-bars:]
                       for s, rows in history.items()}
        if len(set(pool)) != len(pool) or set(history) != set(pool):
            raise ValueError("requested pool and snapshot must match exactly")
        return replay(history, bar=bar, as_of_ms=cutoff, initial=initial, params=params,
                      fee_rate=fee_rate, slippage_bps=slippage_bps, max_positions=max_positions,
                      top_pct=top_pct, cooldown_bars=cooldown_bars, breadth_min=breadth_min,
                      min_hold_bars=min_hold_bars, weights=weights, strict_regime=strict_regime,
                      max_atr=max_atr, leverage=leverage, maintenance_margin=maintenance_margin,
                      scalp=scalp, scalp_take=scalp_take, scalp_stop=scalp_stop, min_edge=min_edge,
                      allow_short=allow_short, funding_rate_per_bar=funding_rate_per_bar)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {"ok": False, "reason": str(exc), "pool": pool}


def optimize(pool: list[str], bar: str = "1h", bars: int = 1000,
             initial: float = 100000., grid: dict | None = None,
             objective: str = "calmar", leverage: float = 1.,
             max_positions: int = 6, top_pct: float = .20,
             fee_rate: float = .001, slippage_bps: float = 2., *,
             history: dict | None = None, as_of_ms: int | None = None,
             train_end_ms: int | None = None) -> dict:
    """Freeze snapshot, training grid and cutoff. No automatic application."""
    try:
        if history is None or as_of_ms is None or train_end_ms is None:
            raise ValueError("optimizer requires frozen history, as_of_ms and train_end_ms")
        if len(set(pool)) != len(pool) or set(pool) != set(history):
            raise ValueError("requested pool and snapshot must match exactly")
        result = screen(history, bar=bar, as_of_ms=as_of_ms, train_end_ms=train_end_ms,
                        initial=initial, grid=grid or {"stop_loss": [.03,.05,.08],
                        "trailing_gap": [.03,.05], "per_position_pct": [.10,.15]},
                        leverage=leverage, max_positions=max_positions, top_pct=top_pct,
                        fee_rate=fee_rate, slippage_bps=slippage_bps, allow_short=False)
        return dict(result, objective="worst_training_return",
                    n_combos=len(result["training_candidates"]), all=result["training_candidates"][:10])
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {"ok": False, "reason": str(exc)}


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="VPS deterministic offline research")
    parser.add_argument("--history", required=True, help="JSON symbol -> OHLCV rows, t=UTC opening ms")
    parser.add_argument("--bar", default="1h")
    parser.add_argument("--as-of-ms", required=True, type=int)
    parser.add_argument("--train-end-ms", type=int, help="first holdout opening timestamp")
    parser.add_argument("--json", dest="output")
    parser.add_argument("--initial", type=float, default=100000.)
    parser.add_argument("--fee-rate", type=float, default=.001)
    parser.add_argument("--slippage-bps", type=float, default=2.)
    args = parser.parse_args()
    try:
        history = json.loads(Path(args.history).read_text(encoding="utf-8"))
        options = {"history": history, "bar": args.bar, "as_of_ms": args.as_of_ms,
                       "initial": args.initial, "fee_rate": args.fee_rate, "slippage_bps": args.slippage_bps}
        if args.train_end_ms is not None:
            r = optimize(list(history), train_end_ms=args.train_end_ms, **options)
        else:
            r = run_backtest(list(history), **options)
        encoded = json.dumps(r, ensure_ascii=False, indent=2, allow_nan=False)
        if args.output:
            Path(args.output).write_text(encoded + "\n", encoding="utf-8")
        else:
            print(encoded)
        return 0 if r["ok"] else 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"invalid replay input: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
