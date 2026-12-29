"""Deterministic offline, unit-notional linear research, not a swap execution simulator."""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import time
from dataclasses import dataclass

from . import metrics
from .strategy import DEFAULT_WEIGHTS, CryptoStrategy, atr_pct, breadth, btc_regime, factor_values

INTERVALS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
             "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
             "8h": 28800, "12h": 43200, "1d": 86400}
WARMUP = 61
# Fixed research defaults; intentionally independent of mutable live configuration.
DEFAULT_PARAMS = {"per_position_pct": .15, "stop_loss": .05, "take_profit": .15,
                  "threshold": .15, "atr_mult": 2.5, "trailing_activate": .05,
                  "trailing_gap": .04, "risk_per_trade": .01,
                  "dca_step": .03, "dca_max": 0, "dca_factor": 1.5}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def number(value, name, low=0, high=1e15):
    if isinstance(value, bool):
        raise ValueError(f"{name}: numeric value required")
    x = float(value)
    if not math.isfinite(x) or not low <= x <= high:
        raise ValueError(f"{name}: outside [{low}, {high}]")
    return x


def validate_history(history, bar, as_of_ms):
    if bar not in INTERVALS or type(as_of_ms) is not int:
        raise ValueError("supported bar and explicit integer as_of_ms required")
    width = INTERVALS[bar] * 1000
    if not 2 <= len(history) <= 64:
        raise ValueError("need 2..64 instruments")
    clean = {}
    for symbol, rows in sorted(history.items()):
        if not isinstance(symbol, str) or not symbol or len(rows) > 25000:
            raise ValueError("invalid symbol or history too long")
        data = []
        prev = None
        for row in rows:
            t = row["t"]
            if type(t) is not int or t <= 0 or (prev is not None and t != prev + width):
                raise ValueError(f"{symbol}: duplicate, unordered or missing bar")
            prev = t
            if t + width > as_of_ms:
                raise ValueError(f"{symbol}: unfinished candle")
            r = {"t": t, **{k: number(row[k], k, 1e-12 if k != "v" else 0)
                             for k in ("o", "h", "l", "c", "v")}}
            if r["l"] > min(r["o"], r["c"]) or r["h"] < max(r["o"], r["c"]):
                raise ValueError(f"{symbol}: invalid OHLC")
            data.append(r)
        if len(data) < WARMUP + 2:
            raise ValueError(f"{symbol}: too few bars")
        clean[symbol] = data
    times = [r["t"] for r in next(iter(clean.values()))]
    if any([r["t"] for r in rows] != times for rows in clean.values()):
        raise ValueError("history must share exact contiguous timestamps; no silent symbol drops or alignment")
    return clean


def _ranks(values):
    # Equal factor values receive the mean rank, not arbitrary insertion-order edge.
    n = len(values)
    ordered = sorted(values, key=lambda s: values[s])
    if n == 1:
        return {ordered[0]: .5}
    result = {}
    lo = 0
    while lo < n:
        hi = lo + 1
        while hi < n and values[ordered[hi]] == values[ordered[lo]]:
            hi += 1
        for sym in ordered[lo:hi]:
            result[sym] = (lo + hi - 1) / (2 * (n - 1))
        lo = hi
    return result


def _scores(bars_map, weights):
    raw = {s: factor_values(rows) for s, rows in bars_map.items()}
    ranked = {k: _ranks({s: f[k] for s, f in raw.items()}) for k in weights}
    return sorted([
        {"symbol": s, "score": round(sum((ranked[k][s] * 2 - 1) * w for k, w in weights.items()), 4),
         "atr_pct": atr_pct(rows)}
        for s, rows in bars_map.items()
    ], key=lambda x: (-x["score"], x["symbol"]))


@dataclass(frozen=True)
class Order:
    symbol: str
    direction: int  # zero means close
    budget: float
    signal_ts: int
    reason: str


def replay(history, *, bar="1h", as_of_ms, initial=100000., params=None,
           fee_rate=.001, slippage_bps=2., max_positions=6, top_pct=.2,
           cooldown_bars=18, breadth_min=.30, min_hold_bars=0, weights=None,
           strict_regime=True, max_atr=0., leverage=1., maintenance_margin=.005,
           scalp=False, scalp_take=.004, scalp_stop=.006, min_edge=0.,
           allow_short=True, funding_rate_per_bar=None):
    """Use only the last *closed* bar, schedule fixed notional intents for next open.

    Funding is a declared constant sensitivity model, charged on prior-close signed
    notional at next open before fills; not an exchange funding history. No leverage,
    DCA, intrabar liquidation or scalp execution fidelity is claimed.
    """
    hist = validate_history(history, bar, as_of_ms)
    if leverage != 1 or scalp or (params or {}).get("dca_max", 0):
        raise ValueError("unsupported: leverage, DCA or scalp; no swap liquidation model")
    if allow_short and funding_rate_per_bar is None:
        raise ValueError("short-enabled research requires explicit funding_rate_per_bar (zero is an assumption)")
    funding = number(funding_rate_per_bar or 0, "funding", -.1, .1)
    if not allow_short and funding:
        raise ValueError("nonzero funding requires explicitly short-enabled linear research")
    initial = number(initial, "initial", 10.)
    fee_rate = number(fee_rate, "fee_rate", 0, .1)
    slip = number(slippage_bps, "slippage_bps", 0, 1000) / 10000
    top_pct = number(top_pct, "top_pct", .01, 1)
    breadth_min = number(breadth_min, "breadth_min", 0, 1)
    max_atr = number(max_atr, "max_atr", 0, 10)
    min_edge = number(min_edge, "min_edge", 0, 1)
    if type(max_positions) is not int or not 1 <= max_positions <= 64:
        raise ValueError("max_positions must be integer 1..64")
    if any(type(x) is not int or x < 0 for x in (cooldown_bars, min_hold_bars)):
        raise ValueError("holding and cooldown must be nonnegative integers")
    p = dict(DEFAULT_PARAMS)
    if set(params or {}) - set(p):
        raise ValueError("unknown strategy parameter")
    p.update(params or {})
    for k in p:
        p[k] = number(p[k], k, 0, 10 if k.startswith("atr") or k == "dca_factor" else 1)
    if not 0 < p["per_position_pct"] <= 1 or not 0 < p["risk_per_trade"] <= 1:
        raise ValueError("invalid sizing")
    supplied = DEFAULT_WEIGHTS if weights is None else weights
    if set(supplied) - set(DEFAULT_WEIGHTS):
        raise ValueError("unknown factor")
    w = {k: number(v, k, 0, 1e6) for k, v in sorted(supplied.items())}
    total = sum(w.values())
    if total <= 0:
        raise ValueError("nonzero weights required")
    w = {k: v / total for k, v in w.items()}
    if strict_regime and "BTCUSDT" not in hist:
        raise ValueError("strict regime requires BTCUSDT in snapshot")
    # Use existing target selection but explicitly avoid loading mutable local model state.
    strat = object.__new__(CryptoStrategy)
    strat.weights, strat.threshold, strat.top_pct = w, p["threshold"], top_pct
    symbols = list(hist)
    width = INTERVALS[bar] * 1000
    ts = [r["t"] for r in hist[symbols[0]]]
    cash = initial
    pos = {}
    trades, pending = [], []
    last_open = {}
    by_inst = {s: {"gross_realized": 0., "unrealized": 0., "fees": 0., "slippage": 0.,
                   "funding_paid": 0., "turnover": 0.} for s in symbols}
    equity = [{"ts": (ts[WARMUP] - 1) / 1000, "equity": initial, "cash": initial}]

    def mark(prices):
        return cash + sum(v["margin"] + v["dir"] * (prices[s] - v["fill"]) * v["qty"]
                          for s, v in pos.items())

    for i in range(WARMUP, len(ts)):
        opening = {s: hist[s][i]["o"] for s in symbols}
        closing = {s: hist[s][i]["c"] for s in symbols}
        t = ts[i]
        # Prior position holds across the boundary; funding never uses future close.
        for s, v in pos.items():
            f = funding * v["dir"] * v["qty"] * hist[s][i - 1]["c"]
            cash -= f
            by_inst[s]["funding_paid"] += f
            v["funding"] += f
        for order in pending:
            s = order.symbol
            r = by_inst[s]
            px = opening[s]
            if order.direction == 0:
                v = pos.pop(s, None)
                if v is None:
                    continue
                sign = -v["dir"]
                fill = px * (1 + sign * slip)
                qty = v["qty"]
                gross = v["dir"] * (px - v["reference"]) * qty
                pnl = v["dir"] * (fill - v["fill"]) * qty
                fee = qty * fill * fee_rate
                cash += v["margin"] + pnl - fee
                r["gross_realized"] += gross
                extra = {"pnl_pct": (pnl - v["entry_fee"] - fee - v["funding"]) / v["margin"],
                         "gross_pnl": gross, "net_pnl": pnl - v["entry_fee"] - fee - v["funding"]}
            else:
                if s in pos or len(pos) >= max_positions:
                    continue
                sign = order.direction
                fill = px * (1 + sign * slip)
                qty = order.budget / fill
                fee = order.budget * fee_rate
                if order.budget < 10 or order.budget + fee > cash:
                    continue
                cash -= order.budget + fee
                pos[s] = {"qty": qty, "fill": fill, "reference": px, "margin": order.budget,
                          "dir": sign, "peak": px, "opened": i, "entry_fee": fee, "funding": 0.}
                last_open[s] = i
                extra = {}
            cost = qty * abs(fill - px)
            r["fees"] += fee
            r["slippage"] += cost
            r["turnover"] += qty * fill
            trades.append({"ts": t / 1000, "execution_ts_ms": t,
                           "signal_ts_ms": order.signal_ts, "symbol": s, "module": "multifactor",
                           "module_provenance": "offline_replay_order", "side": "buy" if sign > 0 else "sell",
                           "qty": qty, "price": fill, "reference_price": px, "fee": fee,
                           "slippage": cost, "note": order.reason, **extra})
        eq = mark(closing)
        if not math.isfinite(eq) or eq <= 0:
            raise ValueError("research equity nonpositive; unsupported insolvency")
        equity.append({"ts": (t + width - 1) / 1000, "equity": eq, "cash": cash})
        window = {s: rows[max(0, i - 79):i + 1] for s, rows in hist.items()}
        scores = _scores(window, w)
        buy, sell = strat.targets(scores, min_buy=p["threshold"], min_sell=p["threshold"])
        longs, shorts = {s["symbol"] for s in buy}, {s["symbol"] for s in sell}
        regime = btc_regime(window.get("BTCUSDT", []), strict=strict_regime)
        pending = []
        close_time = t + width - 1
        for s, v in pos.items():
            px = closing[s]
            d = v["dir"]
            v["peak"] = max(v["peak"], px) if d > 0 else min(v["peak"], px)
            ret = d * (px / v["fill"] - 1)
            atr = atr_pct(window[s])
            reason = None
            if ret <= -p["stop_loss"]:
                reason = "stop_loss"
            elif p["atr_mult"] > 0 and atr > 0 and ret <= -p["atr_mult"] * atr:
                reason = "atr_stop"
            elif (d * (v["peak"] / v["fill"] - 1) >= p["trailing_activate"]
                  and d * (px / v["peak"] - 1) <= -p["trailing_gap"]):
                reason = "trailing_exit"
            elif ret >= p["take_profit"]:
                reason = "take_profit"
            elif i - v["opened"] >= min_hold_bars and ((d > 0 and s in shorts) or (d < 0 and s in longs)):
                reason = "signal_exit"
            if reason:
                pending.append(Order(s, 0, 0, close_time, reason))
        # Open intents sized from known close equity/cash. No assumed proceeds from pending closes.
        available_slots = max_positions - len(pos)
        available_cash = max(cash, 0)
        for group, direction, eligible in (
            (sell, -1, allow_short and regime["mom60"] < -.05),
            (buy, 1, regime["ok"] and breadth(scores) >= breadth_min),
        ):
            if not eligible:
                continue
            for sc in group:
                s, atr = sc["symbol"], sc["atr_pct"]
                if s in pos or available_slots <= 0 or i - last_open.get(s, -10**9) < cooldown_bars:
                    continue
                if (max_atr > 0 and atr > max_atr) or atr * .5 < 2 * (fee_rate + slip) + min_edge:
                    continue
                risk_size = p["risk_per_trade"] / atr if atr > .001 else p["per_position_pct"]
                budget = min(eq * min(p["per_position_pct"], risk_size), available_cash / (1 + fee_rate))
                if budget >= 10:
                    pending.append(Order(s, direction, budget, close_time, "signal_entry"))
                    available_cash -= budget * (1 + fee_rate)
                    available_slots -= 1

    for s, v in pos.items():
        by_inst[s]["unrealized"] = v["dir"] * (closing[s] - v["reference"]) * v["qty"]
    for r in by_inst.values():
        r["net"] = r["gross_realized"] + r["unrealized"] - r["fees"] - r["slippage"] - r["funding_paid"]
    aggregate = {k: math.fsum(r[k] for r in by_inst.values()) for k in next(iter(by_inst.values()))}
    aggregate["reconciliation_error"] = equity[-1]["equity"] - initial - aggregate["net"]
    if abs(aggregate["reconciliation_error"]) > max(1e-8, initial * 1e-10):
        raise ValueError("ledger does not reconcile")
    aggregate["fee_per_fill_notional"] = aggregate["fees"] / aggregate["turnover"] if aggregate["turnover"] else None
    aggregate["turnover_over_initial"] = aggregate["turnover"] / initial
    positive = sum(max(r["net"], 0) for r in by_inst.values())
    concentration = {"positive_net_share": {s: max(r["net"], 0) / positive if positive else None
                                             for s, r in by_inst.items()},
                     "leave_one_instrument_out_net": {s: aggregate["net"] - r["net"] for s, r in by_inst.items()},
                     "interpretation": "accounting subtraction, not strategy rerun"}
    closed = [t for t in trades if "net_pnl" in t]
    wins = [tr for tr in closed if tr["net_pnl"] > 0]
    losses = [tr for tr in closed if tr["net_pnl"] < 0]
    gross_win = math.fsum(t["net_pnl"] for t in wins)
    gross_loss = -math.fsum(t["net_pnl"] for t in losses)
    peak, worst, at = initial, 0., ""
    for point in equity:
        peak = max(peak, point["equity"])
        dd = point["equity"] / peak - 1
        if dd < worst:
            worst, at = dd, time.strftime("%Y-%m-%d %H:%M", time.gmtime(point["ts"]))
    # Calendar-day closes, but starting principal is not overwritten by same-day fills.
    daily = metrics._daily(equity)
    vals = [initial, *[v for _, v in daily]]
    rets = [b / a - 1 for a, b in itertools.pairwise(vals)]
    summary = {"total_return": equity[-1]["equity"] / initial - 1,
               "n_days": len(daily), "max_dd": worst, "max_dd_at": at,
               "cagr": None, "calmar": None,
               "sharpe": metrics.sharpe(rets) if len(daily) >= 30 else None,
               "sortino": metrics.sortino(rets) if len(daily) >= 30 else None,
               "fee_ratio": aggregate["fees"] / initial, "total_fee": aggregate["fees"],
               "n_trades": len(closed), "win_rate": len(wins) / len(closed) if closed else 0.,
               "profit_factor": gross_win / gross_loss if gross_loss > 0 else None,
               "avg_win": math.fsum(t["pnl_pct"] for t in wins) / len(wins) if wins else 0.,
               "avg_loss": math.fsum(t["pnl_pct"] for t in losses) / len(losses) if losses else 0.,
               "expectancy": math.fsum(t["pnl_pct"] for t in closed) / len(closed) if closed else 0.,
               "final_equity": equity[-1]["equity"]}
    return {"ok": True, "schema": "vps.offline-replay/1", "pool": symbols, "bar": bar, "bars": len(ts),
            "start": ts[0], "end": ts[-1], "snapshot_sha256": digest(hist),
            "params": p, "weights": w, "summary": summary, "equity": equity, "trades": trades,
            "n_trades": len(trades), "final_equity": equity[-1]["equity"], "open_positions": len(pos),
            "liquidations": 0, "leverage": 1., "unexecuted_final_intents": len(pending),
            "ledger": aggregate, "by_inst": by_inst, "concentration": concentration,
            "assumptions": {"as_of_ms": as_of_ms, "fee_rate": fee_rate, "slippage_bps": slippage_bps,
                            "funding_rate_per_bar": funding, "funding_model": "constant prior-close signed notional",
                            "execution": "next_open", "timestamps": "UTC milliseconds, bar start; close=end-1",
                            "instrument_model": "unit-notional linear reference; not exchange contract",
                            "liquidation_model": "unsupported", "end_policy": "mark, not forced liquidation"},
            "automatic_deployment": False}


def screen(history, *, bar, as_of_ms, grid, train_end_ms, initial=100000., fee_rate=.001,
           slippage_bps=2., **kwargs):
    """Enumerate bounded parameter candidates on training only; evaluate one frozen winner on later bars."""
    hist = validate_history(history, bar, as_of_ms)
    if not grid or set(grid) - set(DEFAULT_PARAMS):
        raise ValueError("nonempty known-parameter grid required")
    keys = sorted(grid)
    if any(not isinstance(grid[k], (tuple, list)) or not grid[k] for k in keys):
        raise ValueError("empty grid dimension")
    combos = math.prod(len(grid[k]) for k in keys)
    if combos > 64:
        raise ValueError("at most 64 candidate combinations")
    times = [r["t"] for r in next(iter(hist.values()))]
    if combos * len(times) * len(hist) > 1_000_000:
        raise ValueError("research work budget exceeded")
    if type(train_end_ms) is not int or train_end_ms not in times:
        raise ValueError("train_end_ms must be first holdout bar opening")
    cut = times.index(train_end_ms)
    if cut < WARMUP + 20 or len(times) - cut < 20:
        raise ValueError("need >=20 evaluated bars in training and holdout")
    train = {s: rows[:cut] for s, rows in hist.items()}
    holdout = {s: rows[cut-WARMUP:] for s, rows in hist.items()}
    opts = dict(bar=bar, initial=initial, fee_rate=fee_rate, slippage_bps=slippage_bps, **kwargs)
    stress_opts = dict(opts, fee_rate=2 * fee_rate, slippage_bps=2 * slippage_bps)
    candidates = []
    for values in itertools.product(*(grid[k] for k in keys)):
        candidate = dict(zip(keys, values, strict=True))
        a = replay(train, as_of_ms=train_end_ms, params=candidate, **opts)
        b = replay(train, as_of_ms=train_end_ms, params=candidate, **stress_opts)
        candidates.append({"params": candidate, "base_return": a["summary"]["total_return"],
                           "stress_return": b["summary"]["total_return"],
                           "max_drawdown": min(a["summary"]["max_dd"], b["summary"]["max_dd"]),
                           "n_fills": min(a["n_trades"], b["n_trades"])})
    ranked = sorted(candidates, key=lambda x: (-min(x["base_return"], x["stress_return"]),
                   -x["max_drawdown"], digest(x["params"])))
    eligible = [x for x in ranked if x["n_fills"] > 0 and min(x["base_return"], x["stress_return"]) >= 0]
    winner = eligible[0] if eligible else None
    final = None
    if winner:
        final = {k: replay(holdout, as_of_ms=as_of_ms, params=winner["params"], **o)
                 for k, o in (("base", opts), ("stress", stress_opts))}
    return {"ok": True, "schema": "vps.training-holdout/1",
            "train_end_ms": train_end_ms, "train_sha256": digest(train),
            "holdout_sha256": digest({s: rows[cut:] for s, rows in hist.items()}),
            "training_candidates": ranked, "best": winner, "holdout": final,
            "selection_scope": "training_only", "holdout_policy": "cash reset; prior bars warmup only; frozen winner",
            "external_preregistration": False, "automatic_deployment": False}
