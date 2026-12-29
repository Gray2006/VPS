#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线最小演示：确定性数据 → 信号 → 撮合 → 指标。

不联网、不需要 API key、不写用户目录。跑一遍约 1 秒。

    python examples/sim_backtest.py

它演示的是**回测和实盘共用同一条代码路径**：
  strategy.CryptoStrategy.analyze()   算分
  sim.CryptoSim.place_order()         撮合（leverage=1 退化成现货口径）
  metrics.summarize()                 出指标

把 sim 换成 OKXSwapGateway，其余代码不用改。
"""
from __future__ import annotations

import math
import os
import random
import sys
import tempfile
from pathlib import Path

# 让 examples/ 直接跑得起来，不必先 pip install -e
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))

# 必须在 import quantlab 之前设 —— config.py 在模块加载时就决定数据目录
os.environ.setdefault("GRAY_HOME", tempfile.mkdtemp(prefix="quant_demo_"))

from quantlab.crypto import metrics  # noqa: E402
from quantlab.crypto.sim import CryptoSim  # noqa: E402
from quantlab.crypto.strategy import CryptoStrategy  # noqa: E402

ACC = "demo"


# ---------------------------------------------------------------- 造数据
def make_bars(symbol: str, n: int = 200) -> list[dict]:
    """生成确定性的合成 K 线（同 symbol 同结果）。"""
    rng = random.Random(sum(ord(ch) for ch in symbol) * 7919)
    drift = {"BTCUSDT": 0.0008, "ETHUSDT": 0.0005,
             "SOLUSDT": 0.0002, "DOGEUSDT": -0.0004}.get(symbol, 0.0)
    vol = {"BTCUSDT": 0.012, "ETHUSDT": 0.016,
           "SOLUSDT": 0.022, "DOGEUSDT": 0.028}.get(symbol, 0.015)

    price = 100.0
    out = []
    for i in range(n):
        price *= math.exp(drift + rng.gauss(0.0, vol))
        price = max(price, 1.0)
        out.append({
            "t": 1_700_000_000_000 + i * 3_600_000,
            "o": price * (1 + rng.gauss(0, vol * 0.2)),
            "h": price * (1 + abs(rng.gauss(0, vol * 0.5))),
            "l": price * (1 - abs(rng.gauss(0, vol * 0.5))),
            "c": price,
            "v": abs(rng.gauss(1_000_000, 200_000)),
        })
    return out


def main() -> int:
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"]
    bars_map = {s: make_bars(s) for s in symbols}

    # ---------------------------------------------------------------- 1
    print("=" * 66)
    print("1. 信号：横截面多因子打分")
    print("=" * 66)
    strat = CryptoStrategy(threshold=0.15)
    scores = strat.analyze(bars_map)
    print("  %-10s %9s %9s %11s  %s"
          % ("symbol", "score", "atr%", "price", "verdict"))
    for s in scores:
        print("  %-10s %+9.4f %8.3f%% %11.2f  %s"
              % (s["symbol"], s["score"], s["atr_pct"] * 100,
                 s["price"], strat.verdict(s["score"])))
    print()
    print("  score 是池内横截面 rank 的加权和，不是绝对涨跌预测")
    print("  4 个品种的池子里，绝对值天然压在 ±0.5 以内")

    # ---------------------------------------------------------------- 2
    print()
    print("=" * 66)
    print("2. 撮合：本地确定性成交（leverage=1，现货口径）")
    print("=" * 66)
    sim = CryptoSim(account=ACC, initial_cash=10_000.0,
                    fee_rate=0.001, slippage_bps=2.0, leverage=1.0)

    test = {s: bars_map[s][-120:] for s in symbols}
    last: dict[str, float] = {}

    for i in range(1, 120):
        for s in symbols:
            last[s] = test[s][i]["c"]
        sim.set_mark(last)

        if i % 20 != 0:
            continue

        window = {s: test[s][:i + 1] for s in symbols}
        snap = strat.analyze(window)
        if not snap:
            continue

        top = snap[0]
        if top["score"] < 0.15:
            continue
        sym = top["symbol"]

        held = [p for p in sim.positions() if p["symbol"] == sym]
        if held:
            continue

        budget = sim.equity() * 0.2
        px = last[sym]
        if budget < 50 or px <= 0:
            continue

        qty = budget / px
        sim.place_order(sym, "buy", qty, price=px, otype="market",
                        strategy="demo-momentum", signal=top["score"],
                        remark="demo")

    sim.set_mark(last)
    # 权益快照按模拟时间落点。
    # 不能用 sim.sync_equity() —— 它内部取 time.time()，而这个 demo 一秒跑完，
    # 所有点都落在同一个 10 分钟桶里，会被 add_equity 覆盖成 1 行。
    # 这里显式给「K 线时间」当 ts，10 分钟一桶，正好覆盖 120 根小时线。
    # 权益快照：按模拟时间逐点落。
    #
    # 这里有个容易踩的坑：place_order 成交时 sim 内部会用 time.time()
    # 落一次快照（真实当前时间，2026），而下面的循环用的是合成 K 线时间（2023）。
    # 两条时间轴混在同一个 equity 表里，metrics._daily 排序后会把
    # 「2026 的成交快照」当成最后一天，收益率就完全错了。
    # 所以先清掉自动快照，只保留我们自己这一条时间轴。
    sim.st.conn.execute("DELETE FROM cq_equity WHERE account=?", (ACC,))
    sim.st.conn.commit()

    # 顺序：先落「开仓前 10000」基准点，再落持仓期，收益率才有正确分母
    base_ts = test[symbols[0]][0]["t"] / 1000.0
    sim.st.add_equity(ACC, base_ts - 7200, 10_000.0, 10_000.0)
    for i in range(0, 120):
        for s in symbols:
            last[s] = test[s][i]["c"]
        sim.set_mark(last)
        sim.st.add_equity(ACC, base_ts + i * 3600, sim.equity(), sim.cash)

    eq_curve = sim.equity_curve()
    orders = sim.st.orders(ACC, limit=200)
    filled = [o for o in orders if o.get("status") == "filled"]

    print("  初始资金  10000.00")
    print("  结束权益  %.2f" % sim.equity())
    print("  成交订单  %d" % len(filled))
    for o in filled[:8]:
        print("    %-10s %-4s qty=%9.6f px=%9.3f fee=%7.3f"
              % (o["symbol"], o["side"], float(o["filled_qty"] or 0),
                 float(o["filled_price"] or 0), float(o.get("fee") or 0)))
    if len(filled) > 8:
        print("    ... 其余 %d 笔" % (len(filled) - 8))

    pos = sim.positions()
    if pos:
        print()
        print("  期末持仓：")
        for p in pos:
            print("    %-10s %s qty=%9.6f 成本=%9.3f 现价=%9.3f 盈亏=%+.2f (%.2f%%)"
                  % (p["symbol"], p["direction"], p["qty"], p["cost"],
                     p["price"], p["pnl"], p["px_pct"]))

    # ---------------------------------------------------------------- 3
    print()
    print("=" * 66)
    print("3. 指标")
    print("=" * 66)
    if len(eq_curve) >= 2:
        print(metrics.fmt_summary(metrics.summarize(eq_curve)))
    else:
        print("  权益点数 %d，不足 2 个，跳过（撮合没有产生快照）"
              % len(eq_curve))

    # ---------------------------------------------------------------- 说明
    print()
    print("=" * 66)
    print("要点")
    print("=" * 66)
    print("  · 上面用的 strategy / sim / metrics 与实盘是同一份代码")
    print("  · 把 CryptoSim 换成 OKXSwapGateway（同 place_order 接口）即接真实交易所")
    print("  · 这个 demo 的收益数字没有意义 —— 数据是合成的")
    print("  · 真实 30 天实盘归因见 docs/performance.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
