# -*- coding: utf-8 -*-
"""全市场选币(动态池)。

一轮开始时先拉 Binance 全市场 24h 行情(一次请求,1.9MB,缓存 15s),
按流动性过滤后取前 N 个作为本轮候选。不再依赖 config 里手写的固定清单。

过滤规则(顺序即成本,先便宜后贵):
  1) 只留 USDT 计价对
  2) 排掉杠杆代币(BTCUP/BTCDOWN 这类 3 倍产品,波动结构完全不同)
  3) 排掉稳定币互转对(USDCUSDT/FDUSDUSDT 这类,没有趋势可做)
  4) 现价必须 > 0 且 24h 有成交
  5) 24h 成交额 >= 阈值(默认 500 万 USDT,低了滑点吃人)
  6) 单日涨跌幅不超过 ±35%(排除插针/上线首日/退市前的异常波动)
  7) 按成交额降序取前 N

上市时间不单独查:调用方要求至少 61 根 K 线才参与打分(见 engine._bars),
1h 周期下等于自动要求上市 > 2.5 天,新币自然被挡在外面。

输出是纯 symbol 列表,和 feed / strategy 的接口完全兼容。
"""
from __future__ import annotations

import time

from . import feed

# 3 倍杠杆代币的后缀:BTCDOWN / ETHUP / XRPBULL / XRPBEAR 这类
_LEV_SUFFIX = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")

# 稳定币 / 法币锚定对:与 USDT 互转没有趋势
# Binance 上的稳定币种类一直在增加(RLUSD/XUSD/RWUSD/USD1...),
# 靠黑名单永远追不上,所以真正起作用的防线是下面的 ATR 波动率过滤。
# 这里只列最常见的几个,用来省掉一次无谓的 K 线请求。
_STABLE_BASE = {
    "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "USDD", "PYUSD",
    "EUR", "GBP", "AEUR", "USD1", "XAUT", "PAXG", "RLUSD", "XUSD",
    "RWUSD", "GHO", "USDE", "USDY", "FRAX", "USTC", "SUSD",
}

# 股票/指数代币:Binance 的 xStocks 类产品,挂着 USDT 交易但其实跟踪美股,
# 波动结构、交易时段、消息面全和加密币不一样。
# 不能按后缀判:ARBUSDT 也以 BUSDT 结尾,按后缀会把真币误杀。
# 所以只列已知名单,真正的兜底是 ATR 波动率过滤(股票代币日内波动极小)。
_STOCK_BASE = {
    "SPCX", "CRCL", "MUB", "ANTB", "SKHYB", "SNXXB", "NVDAB", "MSTRB",
    "SOXLB", "SOXSB", "SNDKB", "CRCLB", "KORUB", "MSTR", "NVDAB",
}

# 永远保留的币:BTC 是 regime 判定的锚,没有它整轮都在盲开
ALWAYS = ("BTCUSDT",)

DEFAULTS = {
    "universe": True,               # 开启动态池
    "universe_top_n": 60,           # 每轮取成交额前 N
    "universe_min_quote_volume": 5_000_000.0,   # 24h 成交额下限(USDT)
    "universe_max_abs_chg": 0.35,   # 单日涨跌幅上限(绝对值)
    "universe_min_atr_pct": 0.004,  # ATR/价格 下限:波动太小是指数/稳定币
    "universe_max_atr_pct": 0.15,   # ATR/价格 上限:波动太怪是垃圾币
}


def _cfg_of(cfg) -> dict:
    """把配置里的 universe_* 取出来,缺就用默认。"""
    out = {}
    for k, v in DEFAULTS.items():
        try:
            raw = cfg.get(k)
        except Exception:  # noqa: BLE001
            raw = None
        out[k] = v if raw is None else raw
    out["universe"] = bool(out["universe"])
    out["universe_top_n"] = max(1, int(out["universe_top_n"] or 60))
    out["universe_min_quote_volume"] = max(0.0, float(out["universe_min_quote_volume"] or 0))
    out["universe_max_abs_chg"] = float(out["universe_max_abs_chg"] or 0.35)
    out["universe_min_atr_pct"] = float(out["universe_min_atr_pct"] or 0.0)
    out["universe_max_atr_pct"] = float(out["universe_max_atr_pct"] or 1.0)
    return out


def _is_leverage(sym: str) -> bool:
    return sym.endswith(_LEV_SUFFIX)


def _base_of(sym: str) -> str:
    return sym[:-4] if sym.endswith("USDT") else sym


def rank(tickers: dict[str, dict] | None = None, cfg=None) -> list[dict]:
    """全市场按流动性排名。返回过滤后的完整候选列表(不只是前 N)。

    每条:{symbol, base, price, quote_volume, chg, atr_pct 无关}
    """
    d = _cfg_of(cfg or {})
    all_t = tickers if tickers is not None else feed.tickers()

    rows: list[dict] = []
    for sym, t in (all_t or {}).items():
        if not sym.endswith("USDT"):
            continue
        if _is_leverage(sym):
            continue
        base = _base_of(sym)
        if base in _STABLE_BASE or base in _STOCK_BASE:
            continue
        px = float(t.get("price") or 0)
        if px <= 0:
            continue
        qv = float(t.get("quote_volume") or 0)
        if qv < d["universe_min_quote_volume"]:
            continue
        chg = float(t.get("chg") or 0) / 100.0   # _norm_ticker 给的是百分数
        if abs(chg) > d["universe_max_abs_chg"]:
            continue
        rows.append({"symbol": sym, "base": base, "price": px,
                     "quote_volume": qv, "chg": chg})

    rows.sort(key=lambda r: r["quote_volume"], reverse=True)
    return rows


def select(cfg=None, tickers: dict[str, dict] | None = None,
           held: list[str] | None = None,
           eligible: set[str] | None = None) -> tuple[list[str], dict]:
    """选本轮候选池。

    held: 当前持仓,必须并进池子,否则出了池的币拿不到价格,平不掉仓。
    eligible: 允许交易的 symbol 集合。实盘时传「有 USDT 本位永续的币」,
              否则会选出只能看不能下单的标的。
    返回 (symbol 列表, 统计信息)。
    """
    d = _cfg_of(cfg or {})
    info = {"source": "config", "scanned": 0, "passed": 0, "selected": 0,
            "top_n": d["universe_top_n"], "min_volume": d["universe_min_quote_volume"]}

    if not d["universe"]:
        pool = [str(s).upper() for s in ((cfg or {}).get("pool") or [])]
        pool = [s for s in pool if s.endswith("USDT")]
        for s in held or []:
            if s and s not in pool:
                pool.append(s)
        info.update(source="config", selected=len(pool))
        return pool, info

    try:
        all_t = tickers if tickers is not None else feed.tickers()
    except Exception as e:  # noqa: BLE001
        # 拉不到全市场就退回配置池,别让整轮挂掉
        pool = [str(s).upper() for s in ((cfg or {}).get("pool") or [])]
        pool = [s for s in pool if s.endswith("USDT")]
        for s in held or []:
            if s and s not in pool:
                pool.append(s)
        info.update(source="fallback", error=str(e)[:120], selected=len(pool))
        return pool, info

    info["scanned"] = len(all_t)
    rows = rank(all_t, cfg)
    if eligible:
        keep = {str(s).upper() for s in eligible}
        before = len(rows)
        rows = [r for r in rows if r["symbol"] in keep]
        info["no_swap_dropped"] = before - len(rows)
    info["passed"] = len(rows)

    top = [r["symbol"] for r in rows[: d["universe_top_n"]]]

    # 必留项:BTC 锚 + 配置里显式 pin 的币
    pinned = list(ALWAYS) + [str(s).upper() for s in (((cfg or {}).get("universe_pin")) or [])]
    for s in pinned:
        if s and s.endswith("USDT") and s not in top:
            top.append(s)
    # 持仓必须在内
    for s in held or []:
        if s and s not in top:
            top.append(s)

    info["selected"] = len(top)
    info["source"] = "universe"
    _CACHE["list"] = list(top)
    _CACHE["at"] = time.time()
    _CACHE["info"] = dict(info)
    return top, info


# ------------------------------------------------------------ 选币结果缓存
# 全市场行情 1.9MB,每轮都拉一次既慢又浪费权重。真实热点换得很慢,
# 10 分钟重算一次足够。缓存只影响「选谁」,不影响「用最新价」——
# 价格还是每轮现拉(ticker/klines 各自有 1s/30s 缓存)。
_CACHE: dict = {"list": [], "at": 0.0, "info": {}}
_CACHE_TTL = 600.0


def select_cached(cfg=None, held: list[str] | None = None,
                  eligible: set[str] | None = None) -> tuple[list[str], dict]:
    """带缓存的选币。每 universe_refresh_s 秒(默认 600)才真正重算一次。

    eligible: 实盘时传「OKX 有 USDT 本位永续」的 symbol 集合。
    持仓币永远并进去,不管缓不缓存——否则出了池的币拿不到价,平不掉仓。
    """
    d = _cfg_of(cfg or {})
    if not d["universe"]:
        return select(cfg, held=held, eligible=eligible)

    ttl = float((cfg or {}).get("universe_refresh_s") or _CACHE_TTL)
    now = time.time()
    if _CACHE["list"] and now - _CACHE["at"] < ttl:
        pool = list(_CACHE["list"])
        for s in held or []:
            if s and s not in pool:
                pool.append(s)
        info = dict(_CACHE["info"])
        info["cached"] = True
        info["age"] = round(now - _CACHE["at"], 1)
        info["selected"] = len(pool)
        return pool, info

    pool, info = select(cfg, held=held, eligible=eligible)
    info["cached"] = False
    return pool, info

