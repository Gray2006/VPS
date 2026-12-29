# -*- coding: utf-8 -*-
"""回测:用同一套策略和同一套成本,在历史 K 线上重放一遍。

市面软件(Freqtrade / 3Commas)把回测当标配,原因是**没有回测的调参就是瞎调**。
这里刻意和实盘共用 CryptoStrategy / 止损规则 / 手续费口径,不另写一份逻辑,
否则回测好看、实盘打脸。

约定:
  * 逐根 K 线推进,用**收盘价**成交(不给未来函数:第 i 根只用 [0..i] 的数据)
  * 成交价加滑点,再扣 taker 手续费,和 sim.py 一致
  * 止损/追踪/止盈在每根 K 线用收盘价判断(不看盘中最高最低,偏保守)
  * 结果直接喂 metrics.summarize,和实盘同一套口径
"""
from __future__ import annotations

from . import feed, metrics
from .learn import DEFAULT_PARAMS
from .strategy import CryptoStrategy, atr_pct, breadth, btc_regime


class _Book:
    """回测用的极简账本:现金 + 多空持仓,不落库。

    与 sim.py 同一套口径:每仓占用 margin,权益 = 现金 + Σ(保证金 + 浮动盈亏)。
    多头 pnl = (现价-成本)×数量,空头 pnl = (成本-现价)×数量。
    leverage=1 时 margin 就是全额,与纯现货一致。
    """

    def __init__(self, initial: float, fee_rate: float, slippage_bps: float,
                 leverage: float = 1.0, maintenance_margin: float = 0.005):
        self.cash = float(initial)
        self.initial = float(initial)
        self.fee_rate = float(fee_rate)
        self.slip = float(slippage_bps) / 10000.0
        self.leverage = max(1.0, float(leverage or 1.0))
        self.mm = max(0.0, float(maintenance_margin or 0.005))
        self.pos: dict[str, dict] = {}   # sym -> {qty, cost, dir, margin, peak, adds}
        self.trades: list[dict] = []
        self.equity_curve: list[dict] = []
        self.total_fee = 0.0
        self.liquidations = 0

    def _open(self, sym: str, direction: int, px: float, budget: float,
              ts: float, note: str) -> bool:
        """budget 是名义金额(含杠杆),实际只占用 1/leverage 的保证金。"""
        fill = px * (1 + self.slip) if direction > 0 else px * (1 - self.slip)
        qty = budget / fill
        notional = qty * fill
        fee = notional * self.fee_rate
        margin = notional / self.leverage
        if qty <= 0 or margin + fee > self.cash + 1e-9:
            return False
        self.cash -= margin + fee
        self.total_fee += fee
        p = self.pos.get(sym)
        if p and p["dir"] == direction:
            tot = p["cost"] * p["qty"] + fill * qty
            p["qty"] += qty
            p["cost"] = tot / p["qty"]
            p["margin"] += margin
            p["peak"] = (max(p["peak"], fill) if direction > 0
                         else min(p["peak"], fill))
        else:
            self.pos[sym] = {"qty": qty, "cost": fill, "dir": direction,
                             "margin": margin, "peak": fill, "adds": 0}
        self.trades.append({"ts": ts, "symbol": sym,
                            "side": "buy" if direction > 0 else "sell",
                            "qty": qty, "price": fill, "note": note})
        return True

    def _close(self, sym: str, px: float, ts: float, note: str) -> bool:
        p = self.pos.get(sym)
        if not p or p["qty"] <= 0:
            return False
        fill = px * (1 - self.slip) if p["dir"] > 0 else px * (1 + self.slip)
        pnl = p["dir"] * (fill - p["cost"]) * p["qty"]
        fee = p["qty"] * fill * self.fee_rate
        self.cash += p["margin"] + pnl - fee
        self.total_fee += fee
        self.trades.append({"ts": ts, "symbol": sym,
                            "side": "sell" if p["dir"] > 0 else "buy",
                            "qty": p["qty"], "price": fill,
                            "pnl_pct": pnl / max(1e-12, p["margin"]),
                            "note": note})
        del self.pos[sym]
        return True

    def buy(self, sym: str, px: float, budget: float, ts: float, note: str = "") -> bool:
        p = self.pos.get(sym)
        if p and p["dir"] < 0:
            return self._close(sym, px, ts, note or "平空")
        return self._open(sym, 1, px, budget, ts, note)

    def sell(self, sym: str, px: float, ts: float, note: str = "",
             budget: float = 0.0) -> bool:
        p = self.pos.get(sym)
        if p and p["dir"] > 0:
            return self._close(sym, px, ts, note or "平多")
        if budget <= 0:
            return False
        return self._open(sym, -1, px, budget, ts, note)

    def unrealized(self, sym: str, prices: dict) -> float:
        p = self.pos[sym]
        return p["dir"] * (prices.get(sym, p["cost"]) - p["cost"]) * p["qty"]

    def total_margin(self) -> float:
        return sum(p["margin"] for p in self.pos.values())

    def mark(self, prices: dict) -> float:
        eq = self.cash
        for s, p in self.pos.items():
            eq += p["margin"] + self.unrealized(s, prices)
        return eq

    def margin_ratio(self, prices: dict) -> float:
        used = self.total_margin()
        if used <= 0:
            return 1.0
        return self.mark(prices) / used

    def check_liquidation(self, prices: dict, ts: float) -> None:
        """维持保证金不足就整仓强平,穿仓部分直接记为亏损(不补保证金)。"""
        if self.leverage <= 1.0 or not self.pos:
            return
        if self.margin_ratio(prices) > self.mm:
            return
        self.liquidations += 1
        for s in list(self.pos):
            px = prices.get(s) or self.pos[s]["cost"]
            self._close(s, px, ts, "爆仓强平")


def load_history(pool: list[str], bar: str, bars: int = 1000) -> dict[str, list[dict]]:
    """拉历史。Binance 单次上限 1000 根,不够就往前翻页。"""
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
                 allow_short: bool = True) -> dict:
    p = dict(DEFAULT_PARAMS)
    if params:
        p.update({k: v for k, v in params.items() if k in p or k in
                  ("threshold", "risk_per_trade")})
    hist = load_history(pool, bar, bars)
    if len(hist) < 2:
        return {"ok": False, "reason": "历史数据不足", "pool": pool}

    # 对齐时间轴:取所有币都有数据的最晚起点
    min_len = min(len(v) for v in hist.values())
    if min_len < 120:
        return {"ok": False, "reason": f"历史太短({min_len} 根)", "pool": pool}
    syms = list(hist)
    aligned = {s: hist[s][-min_len:] for s in syms}
    # 用时间戳对齐(各币上市时间不同,按 t 取交集)
    ts_sets = [{int(b["t"]) for b in aligned[s]} for s in syms]
    common = sorted(set.intersection(*ts_sets))
    if len(common) < 120:
        return {"ok": False, "reason": f"时间轴交集太短({len(common)} 根)", "pool": pool}
    idx = {s: {int(b["t"]): i for i, b in enumerate(aligned[s])} for s in syms}
    chosen = common[-min(len(common), bars):]

    strat = CryptoStrategy(weights=weights,
                           threshold=float(p.get("threshold") or 0.15),
                           top_pct=float(top_pct))
    book = _Book(initial, fee_rate, slippage_bps, leverage, maintenance_margin)
    round_trip = 2 * float(fee_rate) + 2 * float(slippage_bps) / 10000.0
    lev = max(1.0, float(leverage or 1.0))
    self_lev = lev
    stop_loss = float(p.get("stop_loss") or 0.05)
    take_profit = float(p.get("take_profit") or 0.15)
    atr_mult = float(p.get("atr_mult") or 2.5)
    act = float(p.get("trailing_activate") or 0.05)
    gap = float(p.get("trailing_gap") or 0.04)
    base_pct = float(p.get("per_position_pct") or 0.20)
    risk_per = float(p.get("risk_per_trade") or 0.01)
    dca_step = float(p.get("dca_step") or 0.03)
    dca_max = int(p.get("dca_max") or 0)
    dca_factor = float(p.get("dca_factor") or 1.5)
    cooldown = max(0, int(cooldown_bars))
    last_buy: dict[str, int] = {}
    open_at: dict[str, int] = {}

    warmup = 61
    for step, t in enumerate(chosen):
        if step < warmup:
            continue
        bars_map = {s: aligned[s][:idx[s][t] + 1] for s in syms}
        prices = {s: float(aligned[s][idx[s][t]]["c"]) for s in syms}
        ts = float(t) / 1000.0
        # 更新峰值(多头记最高,空头记最低)
        for s, pos in book.pos.items():
            px = prices.get(s)
            if not px:
                continue
            if pos["dir"] > 0 and px > pos["peak"]:
                pos["peak"] = px
            elif pos["dir"] < 0 and px < pos["peak"]:
                pos["peak"] = px
        # DCA 加仓:每跌一个台阶补一笔,摊低持仓成本(3Commas 式)
        # 只在还没打到止损时加,层数满了就不再加
        if dca_max > 0:
            eq_now = book.mark(prices)
            for s in list(book.pos):
                pos = book.pos[s]
                px = prices.get(s)
                if not px or pos["cost"] <= 0:
                    continue
                n_add = int(pos.get("adds") or 0)
                if n_add >= dca_max:
                    continue
                ret = pos["dir"] * (px / pos["cost"] - 1)
                if ret <= -dca_step * (n_add + 1):
                    budget = min(eq_now * base_pct * (dca_factor ** n_add),
                                 book.cash * 0.95)
                    if budget >= 10 and book.buy(s, px, budget, ts,
                                                 f"DCA 第{n_add + 1}层"):
                        pos["adds"] = n_add + 1
        # 离场(按方向算收益)
        for s in list(book.pos):
            pos = book.pos[s]
            px = prices.get(s)
            if not px or pos["cost"] <= 0:
                continue
            d = pos["dir"]
            ret = d * (px / pos["cost"] - 1)
            atr = atr_pct(bars_map[s])
            note = ""
            net_ret = d * (px * (1 - fee_rate) / pos["cost"] - 1)
            if scalp and net_ret >= scalp_take:
                note = f"滚仓止盈 净{net_ret:+.2%}"
            elif scalp and net_ret <= -scalp_stop:
                note = f"滚仓止损 净{net_ret:+.2%}"
            elif ret <= -stop_loss:
                note = f"止损 {ret:+.2%}"
            elif atr > 0 and ret <= -atr_mult * atr:
                note = f"ATR止损 {ret:+.2%}"
            elif d > 0 and pos["peak"] / pos["cost"] - 1 >= act \
                    and px <= pos["peak"] * (1 - gap):
                note = f"追踪止盈 回落{(px / pos['peak'] - 1):+.2%}"
            elif d < 0 and 1 - pos["peak"] / pos["cost"] >= act \
                    and px >= pos["peak"] * (1 + gap):
                note = f"追踪止盈 反弹{(px / pos['peak'] - 1):+.2%}"
            elif ret >= take_profit:
                note = f"止盈 {ret:+.2%}"
            if note:
                book._close(s, px, ts, note)
        # 杠杆仓:维持保证金不足就强平
        book.check_liquidation(prices, ts)
        # 信号
        scores = strat.analyze(bars_map)
        buy, sell = strat.targets(scores)
        regime = btc_regime(bars_map.get("BTCUSDT") or [], strict=strict_regime)
        br = breadth(scores)
        equity = book.mark(prices)
        short_ok = allow_short and float(regime.get("mom60") or 0) < -0.05

        def _size(sc: dict) -> float:
            atr = float(sc.get("atr_pct") or 0.0)
            if max_atr > 0 and atr > max_atr:
                return 0.0
            # 手续费闸:半根 ATR 的预期波动还不够付一进一出,别开
            if atr > 0 and atr * 0.5 < round_trip + min_edge:
                return 0.0
            vol_pct = (risk_per / atr) if atr > 0.001 else base_pct
            return min(equity * min(base_pct, vol_pct) * lev,
                       book.cash * lev * 0.95)

        # 卖出信号:持多平多,空仓且盘面弱就开空
        for sc in sell:
            s = sc["symbol"]
            held = book.pos.get(s)
            if held and held["dir"] > 0:
                held_ok = (step - open_at.get(s, -10**9)) >= min_hold_bars
                if held_ok:
                    book._close(s, prices[s], ts, "信号转空")
            elif not held and short_ok and len(book.pos) < max_positions \
                    and step - last_buy.get(s, -10**9) >= cooldown:
                notional = _size(sc)
                if notional >= 10 and book.sell(s, prices[s], ts,
                                                f"信号开空 {sc['score']:+.2f}",
                                                budget=notional):
                    last_buy[s] = step
                    open_at[s] = step
        # 买入信号:持空平空,空仓就开多
        allow = regime["ok"] and br >= breadth_min and len(book.pos) < max_positions
        for sc in buy:
            s = sc["symbol"]
            held = book.pos.get(s)
            if held and held["dir"] < 0:
                held_ok = (step - open_at.get(s, -10**9)) >= min_hold_bars
                if held_ok:
                    book._close(s, prices[s], ts, "信号转多")
                continue
            if not allow or held or len(book.pos) >= max_positions:
                continue
            if step - last_buy.get(s, -10**9) < cooldown:
                continue
            notional = _size(sc)
            if notional < 10:
                continue
            if book.buy(s, prices[s], notional, ts, f"信号买入 {sc['score']:+.2f}"):
                last_buy[s] = step
                open_at[s] = step
        book.equity_curve.append({"ts": ts, "equity": book.mark(prices),
                                  "cash": book.cash})

    closes = [{"outcome": tr["pnl_pct"]} for tr in book.trades if "pnl_pct" in tr]
    summary = metrics.summarize(book.equity_curve, closes, book.total_fee)
    return {
        "ok": True,
        "pool": pool, "bar": bar, "bars": len(chosen),
        "start": chosen[0], "end": chosen[-1],
        "params": {k: p[k] for k in ("per_position_pct", "stop_loss", "take_profit",
                                     "atr_mult", "trailing_activate", "trailing_gap",
                                     "risk_per_trade")},
        "summary": summary,
        "equity": book.equity_curve,
        "trades": book.trades,
        "n_trades": len(book.trades),
        "final_equity": (book.equity_curve[-1]["equity"] if book.equity_curve
                         else book.cash),
        "open_positions": len(book.pos),
        "leverage": self_lev,
        "liquidations": book.liquidations,
    }


def optimize(pool: list[str], bar: str = "1h", bars: int = 1000,
             initial: float = 100000.0, grid: dict | None = None,
             objective: str = "calmar", leverage: float = 1.0,
             max_positions: int = 6, top_pct: float = 0.20,
             fee_rate: float = 0.001, slippage_bps: float = 2.0) -> dict:
    """小步网格搜索。市面叫 Hyperopt,这里只扫几个关键参数的粗网格,
    避免过拟合:每个参数最多 3 档,总组合 ≤ 27。
    目标函数默认 calmar(年化/最大回撤),比单看收益稳。
    """
    grid = grid or {"stop_loss": [0.03, 0.05, 0.08],
                    "trailing_gap": [0.03, 0.05],
                    "per_position_pct": [0.10, 0.15]}
    keys = list(grid)
    combos = [{}]
    for k in keys:
        combos = [dict(c, **{k: v}) for c in combos for v in grid[k]]
    results = []
    for c in combos:
        r = run_backtest(pool, bar, bars, initial, params=c,
                         fee_rate=fee_rate, slippage_bps=slippage_bps,
                         max_positions=max_positions, top_pct=top_pct,
                         leverage=leverage)
        if not r.get("ok"):
            continue
        s = r["summary"]
        results.append({"params": c, "objective": s.get(objective, 0.0),
                        "total_return": s.get("total_return", 0.0),
                        "max_dd": s.get("max_dd", 0.0),
                        "sharpe": s.get("sharpe", 0.0),
                        "n_trades": s.get("n_trades", 0),
                        "liquidations": r.get("liquidations", 0)})
    results.sort(key=lambda x: -x["objective"])
    return {"objective": objective, "n_combos": len(results),
            "best": results[0] if results else None, "all": results[:10]}
