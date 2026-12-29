# -*- coding: utf-8 -*-
"""行情客户端:Binance 公共数据镜像(data-api.binance.vision)直连。

为什么用这个域名:
  * 实测本机直连 api.binance.com / fapi / bybit / okx 全部超时或被 403,
    只有 data-api.binance.vision 稳定可达(500~1000ms),而且它就是 Binance
    官方公开数据接口的镜像,klines / ticker / exchangeInfo 与主站同一套口径
  * 只读行情,不需要 API key,也不需要代理

速度策略:
  * 单币 24h ticker 缓存 1 秒 —— 撮合每轮只读内存,不重复打网络
  * 全市场 ticker 缓存 15 秒(1.9MB,别频繁拉)
  * K 线按 (symbol, interval, limit) 缓存 30 秒;批量拉池子时同一轮只发一次
  * 限速:Binance 权重 1200/分钟,这里按保守 600/分钟 滑动窗口自己刹
"""
from __future__ import annotations

import threading
import time
from collections import deque

import requests

BASE = "https://data-api.binance.vision"
UA = "GrayQuant-crypto/1.0"

_INTERVALS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
              "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
              "8h": 28800, "12h": 43200, "1d": 86400}

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": UA, "Accept": "application/json"})
# 关键:这台机器的 Windows 系统代理指向 127.0.0.1:12334,而该代理出口不通。
# requests 默认 trust_env=True 会读注册表代理,结果一次 tickers 要走 48 秒
# (curl 不读注册表所以没事)。行情是直连域名,必须关掉环境代理。
_SESSION.trust_env = False
_PROXY: str = ""


def set_base(url: str) -> None:
    """换行情源地址(改 config.json 的 crypto_quant.base_url 时调用)。"""
    global BASE
    if url:
        BASE = str(url).rstrip("/")


def set_proxy(url: str) -> None:
    """显式代理;空字符串表示直连。不读系统代理。"""
    global _PROXY
    _PROXY = str(url or "").strip()
    _SESSION.proxies = {"http": _PROXY, "https": _PROXY} if _PROXY else {}

# 限速:最近 60 秒内的请求权重
_WEIGHTS: deque[tuple[float, int]] = deque()
_LOCK = threading.Lock()
_MAX_WEIGHT = 600.0


class FeedError(RuntimeError):
    pass


def _throttle(weight: int) -> None:
    """权重窗口满了就睡到最早那条滑出去。"""
    with _LOCK:
        now = time.time()
        while _WEIGHTS and now - _WEIGHTS[0][0] > 60:
            _WEIGHTS.popleft()
        used = sum(w for _t, w in _WEIGHTS)
        if used + weight > _MAX_WEIGHT and _WEIGHTS:
            wait = 60 - (now - _WEIGHTS[0][0]) + 0.05
            if wait > 0:
                time.sleep(min(wait, 5.0))


def _mark(weight: int) -> None:
    with _LOCK:
        _WEIGHTS.append((time.time(), weight))


def _get(path: str, params: dict | None = None, weight: int = 1,
         timeout: float = 10.0, retries: int = 2, base: str | None = None) -> object:
    """GET 带权重限流与重试。

    retries 默认 1:两次都失败说明链路真有问题,重第三次只是把整轮拖长。
    超时同理——超时通常是拥塞而非抖动,原样重试往往还是超时。
    """
    url = (base or BASE) + path
    last: Exception | None = None
    for attempt in range(retries + 1):
        _throttle(weight)
        try:
            r = _SESSION.get(url, params=params, timeout=timeout)
            _mark(weight)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429 or 500 <= r.status_code < 600:
                last = FeedError(f"HTTP {r.status_code}")
                time.sleep(0.6 * (attempt + 1))
                continue
            # 451/403 是地区限制,重试没用
            raise FeedError(f"HTTP {r.status_code}: {r.text[:160]}")
        except requests.RequestException as e:
            _mark(weight)
            last = e
            time.sleep(0.4 * (attempt + 1))
    raise FeedError(f"行情请求失败 {path}: {last}")


# ---------------------------------------------------------------- 交易对规格
_SPEC_CACHE: dict[str, dict] = {}
_SPEC_AT = 0.0
_SPEC_TTL = 3600.0


def exchange_info(base: str | None = None, force: bool = False) -> dict[str, dict]:
    """symbol → {tick, step, min_qty, min_notional}。缓存 1 小时。"""
    global _SPEC_AT
    now = time.time()
    if not force and _SPEC_CACHE and now - _SPEC_AT < _SPEC_TTL:
        return _SPEC_CACHE
    data = _get("/api/v3/exchangeInfo", weight=10, base=base)
    out: dict[str, dict] = {}
    for s in (data or {}).get("symbols", []):
        if s.get("status") != "TRADING":
            continue
        spec = {"tick": 0.0, "step": 0.0, "min_qty": 0.0, "min_notional": 0.0}
        for f in s.get("filters", []):
            ft = f.get("filterType")
            if ft == "PRICE_FILTER":
                spec["tick"] = float(f.get("tickSize") or 0)
            elif ft == "LOT_SIZE":
                spec["step"] = float(f.get("stepSize") or 0)
                spec["min_qty"] = float(f.get("minQty") or 0)
            elif ft in ("NOTIONAL", "MIN_NOTIONAL"):
                spec["min_notional"] = float(f.get("minNotional") or 0)
        out[s["symbol"]] = spec
    if out:
        _SPEC_CACHE.clear()
        _SPEC_CACHE.update(out)
        _SPEC_AT = now
    return _SPEC_CACHE


def floor_step(value: float, step: float) -> float:
    """按步长向下取整。浮点误差用 round 兜一层。"""
    if not step or step <= 0:
        return value
    n = int(round(value / step, 8))
    return round(n * step, 12)


def valid_qty(symbol: str, qty: float) -> float:
    spec = exchange_info().get(symbol) or {}
    step = float(spec.get("step") or 0)
    return floor_step(max(0.0, qty), step) if step else max(0.0, qty)


def valid_price(symbol: str, price: float) -> float:
    spec = exchange_info().get(symbol) or {}
    tick = float(spec.get("tick") or 0)
    if not tick or tick <= 0:
        return round(float(price), 8)
    return round(round(float(price) / tick) * tick, 12)


# ---------------------------------------------------------------- K 线
_KL_CACHE: dict[tuple, tuple[float, list[dict]]] = {}
_KL_TTL = 30.0


def klines(symbol: str, interval: str = "1h", limit: int = 200,
           base: str | None = None, force: bool = False,
           end_time: int | None = None) -> list[dict]:
    """升序 K 线:[{t,o,h,l,c,v,q}]。t 是毫秒开时间。

    end_time: 只要 end_time(毫秒) 之前的 K 线。回测翻页拉历史用,
    分页请求不进缓存(缓存 key 只有 symbol/interval/limit)。
    """
    symbol = symbol.upper()
    if interval not in _INTERVALS:
        raise FeedError(f"不支持的周期 {interval}")
    limit = max(2, min(int(limit), 1000))
    key = (symbol, interval, limit)
    now = time.time()
    # 长周期(4h 以上)一根 K 线要挂几小时,30 秒缓存纯属浪费请求;
    # 短周期保持 30 秒,信号要及时。
    ttl = _KL_TTL if _INTERVALS.get(interval, 3600) <= 3600 else 180.0
    hit = _KL_CACHE.get(key)
    if end_time is None and not force and hit and now - hit[0] < ttl:
        return hit[1]
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if end_time:
        params["endTime"] = int(end_time)
    rows = _get("/api/v3/klines", params,
                weight=2 if limit <= 500 else 5, base=base)
    out = []
    for r in rows or []:
        try:
            out.append({"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
                        "l": float(r[3]), "c": float(r[4]), "v": float(r[5]),
                        "q": float(r[7]) if len(r) > 7 else 0.0})
        except (TypeError, ValueError, IndexError):
            continue
    # 只缓存「到当前 bar 为止」的完整数据;最后一根未收盘也算,撮合用得上
    if end_time is None:
        _KL_CACHE[key] = (now, out)
    return out


def closes(symbol: str, interval: str = "1h", limit: int = 200) -> list[float]:
    return [b["c"] for b in klines(symbol, interval, limit)]


# ---------------------------------------------------------------- Ticker
_TK_CACHE: dict[str, tuple[float, dict]] = {}
_TK_TTL = 1.0


def ticker(symbol: str, base: str | None = None, force: bool = False) -> dict:
    """单币 24h 行情。缓存 1 秒。"""
    symbol = symbol.upper()
    now = time.time()
    hit = _TK_CACHE.get(symbol)
    if not force and hit and now - hit[0] < _TK_TTL:
        return hit[1]
    d = _get("/api/v3/ticker/24hr", {"symbol": symbol}, weight=2, base=base)
    out = _norm_ticker(d) if isinstance(d, dict) else {}
    if out:
        _TK_CACHE[symbol] = (now, out)
    return out


def _norm_ticker(d: dict) -> dict:
    try:
        last = float(d.get("lastPrice") or 0)
        prev = float(d.get("openPrice") or 0)
        bid = float(d.get("bidPrice") or 0)
        ask = float(d.get("askPrice") or 0)
        return {
            "symbol": str(d.get("symbol") or ""),
            "price": last,
            "chg": (last / prev - 1) * 100 if prev > 0 else 0.0,
            "bid": bid or last,
            "ask": ask or last,
            "high": float(d.get("highPrice") or 0),
            "low": float(d.get("lowPrice") or 0),
            "volume": float(d.get("volume") or 0),
            "quote_volume": float(d.get("quoteVolume") or 0),
            "ts": time.time(),
        }
    except (TypeError, ValueError):
        return {}


_ALL_CACHE: tuple[float, dict[str, dict]] = (0.0, {})
_ALL_TTL = 15.0
_ALL_LOCK = threading.Lock()


def tickers(base: str | None = None, force: bool = False) -> dict[str, dict]:
    """全市场 24h(USDT 计价对)。1.9MB,缓存 15 秒,并发只让一个去拉。"""
    global _ALL_CACHE
    now = time.time()
    if not force and _ALL_CACHE[1] and now - _ALL_CACHE[0] < _ALL_TTL:
        return _ALL_CACHE[1]
    with _ALL_LOCK:
        now = time.time()
        if not force and _ALL_CACHE[1] and now - _ALL_CACHE[0] < _ALL_TTL:
            return _ALL_CACHE[1]
        rows = _get("/api/v3/ticker/24hr", weight=80, base=base)
        out: dict[str, dict] = {}
        for d in rows or []:
            sym = str(d.get("symbol") or "")
            if not sym.endswith("USDT"):
                continue
            t = _norm_ticker(d)
            if t.get("price"):
                out[sym] = t
        if out:
            _ALL_CACHE = (time.time(), out)
        return out


def price(symbol: str, base: str | None = None) -> float:
    d = _get("/api/v3/ticker/price", {"symbol": symbol.upper()}, weight=1, base=base)
    try:
        return float((d or {}).get("price") or 0)
    except (TypeError, ValueError):
        return 0.0


def clear_cache() -> None:
    with _LOCK:
        _KL_CACHE.clear()
        _TK_CACHE.clear()
        _WEIGHTS.clear()
    global _ALL_CACHE
    _ALL_CACHE = (0.0, {})


def interval_seconds(interval: str) -> int:
    return _INTERVALS.get(interval, 3600)
