# -*- coding: utf-8 -*-
"""绩效指标:回测和实盘共用同一套口径。

市面上的量化软件(Freqtrade / 3Commas / Bitsgap)成绩单都看这几项,
这里全部本地算,不依赖第三方:
  收益     total_return / cagr
  风险     max_drawdown / calmar / sharpe / sortino
  交易     win_rate / profit_factor / expectancy / 平均盈亏比
  连续     最大连续盈利 / 连续亏损
  成本     total_fee / fee_ratio(手续费占初始资金)

口径约定(写死,避免两处算出来不一样):
  * 收益序列按「日」聚合:加密 7×24,一年 365 天,不是 252
  * Sharpe/Sortino 年化用 sqrt(365),无风险利率取 0
  * 最大回撤用权益曲线峰值回撤,不用收盘价回撤
  * profit_factor 用已平仓决策的盈亏和(含手续费),没有样本时返回 0
"""
from __future__ import annotations

import math
import time


def _daily(equity: list[dict]) -> list[tuple[str, float]]:
    """[{ts, equity}] → 按 UTC 日取最后一点。"""
    out: dict[str, float] = {}
    for r in equity or []:
        try:
            ts = float(r["ts"])
            eq = float(r["equity"])
        except (KeyError, TypeError, ValueError):
            continue
        key = time.strftime("%Y-%m-%d", time.gmtime(ts))
        out[key] = eq          # 后写覆盖,即当天最后一点
    return sorted(out.items())


def max_drawdown(equity: list[dict]) -> dict:
    if not equity:
        return {"max_dd": 0.0, "peak": 0.0, "at": ""}
    peak = -1e18
    worst = 0.0
    at = ""
    for r in equity:
        try:
            eq = float(r["equity"])
        except (KeyError, TypeError, ValueError):
            continue
        peak = max(peak, eq)
        if peak > 0:
            dd = eq / peak - 1
            if dd < worst:
                worst = dd
                at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(r["ts"])))
    return {"max_dd": worst, "peak": peak, "at": at}


def sharpe(returns: list[float], periods: int = 365) -> float:
    n = len(returns)
    if n < 2:
        return 0.0
    m = sum(returns) / n
    var = sum((r - m) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(var)
    if sd <= 0:
        return 0.0
    return m / sd * math.sqrt(periods)


def sortino(returns: list[float], periods: int = 365) -> float:
    n = len(returns)
    if n < 2:
        return 0.0
    m = sum(returns) / n
    downside = [min(0.0, r) for r in returns]
    dd = math.sqrt(sum(x * x for x in downside) / (n - 1))
    if dd <= 0:
        return 0.0
    return m / dd * math.sqrt(periods)


def summarize(equity: list[dict], closes: list[dict] | None = None,
              total_fee: float | None = None) -> dict:
    """closes: [{outcome, fee}] 已平仓记录,用于交易类指标。
    total_fee: 总手续费;不给就从 closes 累加。"""
    closes = closes or []
    daily = _daily(equity)
    if not daily:
        return {"n_days": 0}
    vals = [v for _k, v in daily]
    first, last = vals[0], vals[-1]
    total_ret = last / first - 1 if first > 0 else 0.0
    n_days = len(vals)
    cagr = (last / first) ** (365.0 / n_days) - 1 if first > 0 and n_days > 1 else 0.0
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, n_days)]
    dd = max_drawdown(equity)
    wins = [float(c.get("outcome") or 0) for c in closes if float(c.get("outcome") or 0) > 0]
    losses = [float(c.get("outcome") or 0) for c in closes if float(c.get("outcome") or 0) < 0]
    n_tr = len(wins) + len(losses)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    # 连续胜负
    streak_w = streak_l = cur_w = cur_l = 0
    for c in closes:
        v = float(c.get("outcome") or 0)
        if v > 0:
            cur_w += 1
            cur_l = 0
        elif v < 0:
            cur_l += 1
            cur_w = 0
        else:
            continue
        streak_w = max(streak_w, cur_w)
        streak_l = max(streak_l, cur_l)
    total_fee = float(total_fee) if total_fee is not None else \
        sum(float(c.get("fee") or 0) for c in closes)
    return {
        "n_days": n_days,
        "total_return": total_ret,
        "cagr": cagr,
        "max_dd": dd["max_dd"],
        "max_dd_at": dd["at"],
        "sharpe": sharpe(rets),
        "sortino": sortino(rets),
        "calmar": (cagr / abs(dd["max_dd"])) if dd["max_dd"] < 0 else 0.0,
        "n_trades": n_tr,
        "win_rate": (len(wins) / n_tr) if n_tr else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else 0.0,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff": (avg_win / abs(avg_loss)) if avg_loss < 0 else 0.0,
        "expectancy": ((len(wins) / n_tr * avg_win + len(losses) / n_tr * avg_loss)
                       if n_tr else 0.0),
        "max_streak_win": streak_w,
        "max_streak_loss": streak_l,
        "total_fee": total_fee,
        "fee_ratio": (total_fee / first) if first > 0 else 0.0,
        "final_equity": last,
    }


def fmt_summary(s: dict) -> str:
    """给界面/日报用的纯文本。"""
    if not s or not s.get("n_days"):
        return "还没有足够数据"
    return "\n".join([
        f"收益   {s['total_return']:+.2%} · 年化 {s['cagr']:+.1%}",
        f"回撤   {s['max_dd']:.2%} · 卡玛 {s['calmar']:.2f}",
        f"夏普   {s['sharpe']:.2f} · 索提诺 {s['sortino']:.2f}",
        f"交易   {s['n_trades']} 笔 · 胜率 {s['win_rate']:.1%} · 盈亏比 {s['payoff']:.2f}",
        f"因子   盈利因子 {s['profit_factor']:.2f} · 期望 {s['expectancy']:+.2%}",
        f"连续   最长连胜 {s['max_streak_win']} · 最长连亏 {s['max_streak_loss']}",
        f"成本   手续费 {s['total_fee']:,.2f} · 占本金 {s['fee_ratio']:.2%}",
    ])
