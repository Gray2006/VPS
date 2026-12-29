# -*- coding: utf-8 -*-
"""加密横截面多因子策略:池内相对强弱,不猜单币方向。

和 A 股的 CrossSectionalStrategy 同思路但独立实现:
  * 因子先做**池内横截面 rank**(0~1),再按权重相加 —— 不同量纲直接相加会被
    大数值因子主导,这是 A 股那边踩过的坑
  * 输出 score ∈ [-1,1],正数偏多、负数偏空;同时给概率和因子贡献,供学习层归因
  * 主周期 K 线(默认 1h),与撮合周期解耦:撮合按秒级价格,策略按小时级信号

因子:
  mom20   20 根动量           —— 追趋势
  mom60   60 根动量           —— 中期趋势
  rev5    5 根反转(取负)      —— 短线超买回调
  lowvol  20 根波动率(取负)   —— 低波溢价
  trend   EMA20 / EMA60 差    —— 均线结构
  volz    成交量 20 期 z 分数 —— 放量确认(辅助)
"""
from __future__ import annotations

import math

DEFAULT_WEIGHTS = {"mom20": 0.10, "mom60": 0.05, "rev5": 0.30,
                   "lowvol": 0.32, "trend": 0.10, "volz": 0.13}

FACTOR_NAMES = {"mom20": "20期动量", "mom60": "60期动量", "rev5": "5期反转",
                "lowvol": "20期低波", "trend": "均线结构", "volz": "量能确认"}


def _ema(vals: list[float], n: int) -> float:
    if not vals:
        return 0.0
    k = 2.0 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def _std(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    m = sum(vals) / n
    return math.sqrt(sum((v - m) ** 2 for v in vals) / (n - 1))


def atr_pct(bars: list[dict], n: int = 14) -> float:
    """ATR 占现价的比例,用于止损宽度。"""
    if len(bars) < n + 1:
        return 0.0
    trs = []
    for i in range(len(bars) - n, len(bars)):
        h, l = float(bars[i]["h"]), float(bars[i]["l"])
        pc = float(bars[i - 1]["c"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs) / len(trs)
    last = float(bars[-1]["c"])
    return atr / last if last > 0 else 0.0


def factor_values(bars: list[dict]) -> dict:
    """单币原始因子值。数据不够就返回空。"""
    c = [float(b["c"]) for b in bars]
    v = [float(b["v"]) for b in bars]
    if len(c) < 61 or c[-1] <= 0:
        return {}
    out = {
        "mom20": c[-1] / c[-21] - 1 if c[-21] > 0 else 0.0,
        "mom60": c[-1] / c[-61] - 1 if c[-61] > 0 else 0.0,
        "rev5": -(c[-1] / c[-6] - 1) if c[-6] > 0 else 0.0,
    }
    rets = [(c[i] / c[i - 1] - 1) for i in range(len(c) - 20, len(c)) if c[i - 1] > 0]
    out["lowvol"] = -_std(rets)
    ema20, ema60 = _ema(c[-40:], 20), _ema(c[-80:], 60)
    out["trend"] = ema20 / ema60 - 1 if ema60 > 0 else 0.0
    v20 = v[-20:]
    m = sum(v20) / len(v20)
    s = _std(v20)
    out["volz"] = (v[-1] - m) / s if s > 0 else 0.0
    return out


def btc_regime(btc_bars: list[dict], strict: bool = False) -> dict:
    """大盘状态。山寨跟着 BTC 走,BTC 破位时再强的币也不该开新仓。

    判定只看一条硬线:现价是否在 EMA60 之上。
    早先版本要求「破位 + 均线空头 + 60 根跌 8%」三条同时成立,
    结果单边阴跌里三条永远凑不齐,一路开多一路亏 —— 回测 37 天 -22% 就是这么来的。
    改成单条件后,趋势市里少开仓,但不在下跌通道里做多。
    mom60 只作为强度信息带出去,不参与判定。

    strict=True 时再加一条:60 根动量必须为正。等于只在 BTC 明确上涨时才做多,
    熊市里基本空仓 —— 回测里这一档的收益最稳。
    """
    c = [float(b["c"]) for b in btc_bars]
    if len(c) < 61 or c[-1] <= 0:
        return {"ok": True, "risk_off": False, "reason": "数据不足", "mom60": 0.0}
    ema20, ema60 = _ema(c[-40:], 20), _ema(c[-80:], 60)
    above = c[-1] > ema60
    structure = ema20 > ema60
    mom60 = c[-1] / c[-61] - 1 if c[-61] > 0 else 0.0
    risk_off = (not above) or (strict and mom60 <= 0)
    return {"ok": not risk_off, "risk_off": risk_off,
            "above_ema60": bool(above), "ema20_above_60": bool(structure),
            "mom60": round(mom60, 4),
            "reason": ("BTC 在 EMA60 下方,暂停开多" if not above else
                       ("BTC 60 根动量为负,暂停开多" if risk_off else
                        "BTC 站上 EMA60,允许开多"))}


def breadth(scores: list[dict]) -> float:
    """市场宽度:池内 score 为正的比例。全池转弱时不开新仓。"""
    if not scores:
        return 0.5
    pos = sum(1 for s in scores if s.get("score", 0) > 0)
    return pos / len(scores)


def _ranks(values: dict[str, float]) -> dict[str, float]:
    """横截面 rank 到 0~1。样本少就直接按相对大小排。"""
    keys = list(values)
    n = len(keys)
    if n == 0:
        return {}
    if n == 1:
        return {keys[0]: 0.5}
    ordered = sorted(keys, key=lambda k: values[k])
    return {k: i / (n - 1) for i, k in enumerate(ordered)}


class CryptoStrategy:
    def __init__(self, weights: dict | None = None, threshold: float | None = None,
                 top_pct: float = 0.20):
        w = dict(DEFAULT_WEIGHTS)
        # 权重来自云端模型包;拿不到时用保守默认(少一路动量)
        try:
            from .. import model as M
            mw = M.weights("crypto", "multifactor")
            if mw:
                w = {k: float(mw[k]) for k in mw if k in DEFAULT_WEIGHTS} or w
        except Exception:  # noqa: BLE001
            pass
        if weights:
            for k, val in weights.items():
                if k in w:
                    try:
                        w[k] = float(val)
                    except (TypeError, ValueError):
                        pass
        tot = sum(w.values()) or 1.0
        self.weights = {k: val / tot for k, val in w.items()}
        if threshold is None:
            threshold = 0.15
            try:
                from .. import model as M
                threshold = float(M.params("crypto", "multifactor").get("threshold") or 0.15)
            except Exception:  # noqa: BLE001
                pass
        self.threshold = float(threshold)
        self.top_pct = float(top_pct)

    def set_weights(self, weights: dict | None) -> None:
        """学习层调完权重后热更新,不用重建策略对象。

        以当前权重为基底 —— 当前权重可能来自云端模型包(因子池更小),
        不能拿 DEFAULT_WEIGHTS 重置,否则会把模型包裁掉的因子加回来。
        """
        w = dict(self.weights) or dict(DEFAULT_WEIGHTS)
        for k, v in (weights or {}).items():
            if k in w:
                try:
                    w[k] = float(v)
                except (TypeError, ValueError):
                    pass
        tot = sum(w.values()) or 1.0
        self.weights = {k: v / tot for k, v in w.items()}

    # ------------------------------------------------------------ 主入口
    def analyze(self, bars_map: dict[str, list[dict]]) -> list[dict]:
        """对一池币打分。返回按 score 降序的列表。

        bars_map: {symbol: 升序 K 线}
        """
        raw: dict[str, dict] = {}
        for sym, bars in bars_map.items():
            fv = factor_values(bars)
            if fv:
                raw[sym] = fv
        if not raw:
            return []
        # 每个因子单独做横截面 rank
        ranked: dict[str, dict] = {sym: {} for sym in raw}
        for key in DEFAULT_WEIGHTS:
            col = {sym: fv[key] for sym, fv in raw.items()}
            rk = _ranks(col)
            for sym in raw:
                ranked[sym][key] = rk.get(sym, 0.5)

        out = []
        for sym, fv in raw.items():
            score = sum(ranked[sym][k] * self.weights[k] for k in self.weights)
            score = score * 2 - 1                       # 0~1 → -1~1
            contrib = {k: round((ranked[sym][k] - 0.5) * 2 * self.weights[k], 4)
                       for k in self.weights}
            bar = bars_map[sym][-1]
            price = float(bar["c"])
            out.append({
                "symbol": sym,
                "score": round(score, 4),
                "strength": round(abs(score), 4),
                "price": price,
                "atr_pct": round(atr_pct(bars_map[sym]), 5),
                "factors": [{"key": k, "name": FACTOR_NAMES[k],
                             "contrib": contrib[k], "value": round(fv[k], 5)}
                            for k in self.weights],
                "raw": fv,
            })
        out.sort(key=lambda x: -x["score"])
        return out

    def prob(self, score: float) -> dict:
        """score → 涨/平/跌概率。平的概率随 |score| 变小而变大。"""
        s = max(-1.0, min(1.0, float(score)))
        up = 0.5 + 0.38 * s
        down = 0.5 - 0.38 * s
        flat = max(0.04, 1.0 - up - down)
        tot = up + down + flat
        return {"up": up / tot, "flat": flat / tot, "down": down / tot}

    def verdict(self, score: float) -> str:
        if score >= self.threshold:
            return "偏多"
        if score <= -self.threshold:
            return "偏空"
        return "中性"

    def targets(self, scores: list[dict], min_buy: float = 0.10,
                min_sell: float = 0.10) -> tuple[list[dict], list[dict]]:
        """横截面取强弱两端,不是绝对阈值。

        池子只有 6~10 个币时,score 的绝对值本来就压在 ±0.3 以内(因子都是
        池内 rank),用 0.55 这种绝对线会永远买不进。所以按池内分位取:
        买入 = 前 top_pct 且 score>min_buy;卖出 = 后 top_pct 且 score<-min_sell。

        min_buy/min_sell 是回测调出来的经验值:原来用 ±0.05 时信号几乎每根
        K 线都在翻,持仓平均只活 2~3 根,手续费和滑点把利润全磨掉了。
        抬到 ±0.10 后换手明显下降,同样的行情少亏一截。
        """
        if not scores:
            return [], []
        n = len(scores)
        k = max(1, int(round(n * self.top_pct)))
        ordered = sorted(scores, key=lambda x: -x["score"])
        buy = [s for s in ordered[:k] if s["score"] > min_buy]
        sell = [s for s in sorted(scores, key=lambda x: x["score"])[:k]
                if s["score"] < -min_sell]
        return buy, sell
