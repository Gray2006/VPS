# -*- coding: utf-8 -*-
"""加密实盘 ↔ 模拟盘反哺。

加密这边和 A 股不一样:实盘是**只读**的(不下单),模拟盘跑在本地纸面撮合。
所以「反哺」不是互相调参,而是量出纸面和真钱的差:

  1) 拉真实成交(OKX /api/v5/trade/fills,最近 100 条)
  2) 和本地模拟决策配对(同币、同方向、时间窗内)
  3) 量出三样:成交率 / 滑点 / 延迟
  4) 把测出来的滑点写回 cq_kv,模拟盘下一轮就按真实滑点算

第 4 步才是关键:纸面成交假设 2bps 滑点,真实可能是 8bps ——
差的那 6bps 会直接变成模拟盘虚高的收益,一天几十笔就放大了。

真账户没配(kv 里没有 okx 凭据)时全部返回空,不报错。
"""
from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

from .store import store

KV_SLIPPAGE = "crypto.flywheel.slippage_bps"
KV_REPORT = "crypto.flywheel.last"
MATCH_WINDOW = 900          # 成交和决策的时间窗(秒),太宽会错配到别的单
FILLS_LIMIT = 100


# ---------------------------------------------------------------- kv
def kv_get(key: str, default=None):
    try:
        r = store().conn.execute("SELECT value FROM cq_kv WHERE key=?",
                                 (key,)).fetchone()
        return json.loads(r["value"]) if r and r["value"] else default
    except Exception:  # noqa: BLE001
        return default


def kv_set(key: str, value) -> None:
    if key == KV_SLIPPAGE:
        _slip_cache["at"] = 0.0
        _slip_cache["v"] = None
    try:
        with store().conn as conn:
            conn.execute(
                "INSERT INTO cq_kv(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                "updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), time.time()))
    except Exception:  # noqa: BLE001
        pass


_slip_cache: dict = {"at": 0.0, "v": None}


def measured_slippage() -> float | None:
    """模拟盘该用的滑点(bps)。没测过就 None,调用方回退默认值。

    engine._cfg() 每根 K 线都会问一次,所以缓存 5 分钟;写 kv 时清缓存。
    """
    now = time.time()
    if now - float(_slip_cache.get("at") or 0) < 300:
        return _slip_cache.get("v")
    v = kv_get(KV_SLIPPAGE)
    out = None
    try:
        f = float(v)
        out = f if 0 < f < 200 else None
    except (TypeError, ValueError):
        out = None
    _slip_cache["at"], _slip_cache["v"] = now, out
    return out


# ---------------------------------------------------------------- 取数
def fetch_real_fills(limit: int = FILLS_LIMIT) -> tuple[list[dict], str]:
    """真实成交。拿不到就返回空列表 + 原因(没配密钥 / 网络 / 权限)。"""
    try:
        from ..broker.okx import OKXGateway
    except Exception as e:  # noqa: BLE001
        return [], f"OKX 网关不可用:{e}"
    try:
        gw = OKXGateway()
        ok, msg = gw.connect()
        if not ok:
            return [], f"OKX 未连接:{str(msg)[:80]}"
        raw = gw.client.private_request(
            "GET", "/api/v5/trade/fills",
            params={"instType": "SPOT", "limit": str(limit)})
    except Exception as e:  # noqa: BLE001
        return [], f"拉真实成交失败:{str(e)[:100]}"
    # private_request 直接返回 data 列表;老版本/别的封装可能返回整个响应体
    if isinstance(raw, list):
        data = raw
    elif isinstance(raw, dict):
        data = raw.get("data")
    else:
        data = None
    if not isinstance(data, list):
        return [], "真实成交返回格式不对"
    out = []
    for f in data:
        try:
            out.append({
                "symbol": str(f.get("instId") or ""),
                "side": str(f.get("side") or "").lower(),
                "price": float(f.get("fillPx") or 0),
                "qty": float(f.get("fillSz") or 0),
                "fee": float(f.get("fee") or 0),
                "ts": float(f.get("ts") or 0) / 1000.0,
            })
        except (TypeError, ValueError):
            continue
    return [x for x in out if x["price"] > 0 and x["symbol"]], ""


def sim_decisions(days: int = 30) -> list[dict]:
    since = time.time() - max(1, int(days)) * 86400
    try:
        rows = store().conn.execute(
            "SELECT symbol,action,qty,price,ts FROM cq_decisions "
            "WHERE ts>=? ORDER BY ts", (since,)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        try:
            out.append({"symbol": str(r["symbol"]), "side": str(r["action"]).lower(),
                        "price": float(r["price"] or 0), "qty": float(r["qty"] or 0),
                        "ts": float(r["ts"] or 0)})
        except (TypeError, ValueError):
            continue
    return [x for x in out if x["price"] > 0]


# ---------------------------------------------------------------- 比对
def _slip_bps(side: str, dec_px: float, fill_px: float) -> float:
    """正数 = 比决策价更差(买贵了/卖便宜了)。"""
    if dec_px <= 0:
        return 0.0
    raw = (fill_px - dec_px) / dec_px
    return (raw if side == "buy" else -raw) * 10000.0


def compare(fills: list[dict], decisions: list[dict],
            window: int = MATCH_WINDOW) -> dict:
    """把成交和决策配对,量成交率 / 滑点 / 延迟。纯函数,好测。"""
    used: set[int] = set()
    slips: list[float] = []
    delays: list[float] = []
    by_symbol: dict[str, int] = {}
    for f in fills:
        best, best_dt = None, None
        for i, d in enumerate(decisions):
            if i in used:
                continue
            if d["symbol"] != f["symbol"] or d["side"] != f["side"]:
                continue
            dt = f["ts"] - d["ts"]
            if dt < -60 or dt > window:
                continue
            if best is None or abs(dt) < abs(best_dt):
                best, best_dt = i, dt
        if best is None:
            continue
        used.add(best)
        d = decisions[best]
        slips.append(_slip_bps(f["side"], d["price"], f["price"]))
        delays.append(max(0.0, best_dt))
        by_symbol[f["symbol"]] = by_symbol.get(f["symbol"], 0) + 1

    def _stat(xs: list[float]) -> dict:
        if not xs:
            return {"n": 0, "mean": None, "median": None, "p90": None}
        s = sorted(xs)
        p90 = s[min(len(s) - 1, int(len(s) * 0.9))]
        return {"n": len(xs),
                "mean": round(statistics.fmean(xs), 2),
                "median": round(statistics.median(xs), 2),
                "p90": round(p90, 2)}

    matched = len(slips)
    return {
        "fills": len(fills),
        "decisions": len(decisions),
        "matched": matched,
        # 成交率分母用决策:模拟下了单,真钱那边有没有对应成交
        "fill_rate": round(matched / len(decisions), 3) if decisions else None,
        "slippage_bps": _stat(slips),
        "delay_sec": _stat(delays),
        "by_symbol": dict(sorted(by_symbol.items(),
                                 key=lambda kv: -kv[1])[:10]),
    }


def report(days: int = 30, limit: int = FILLS_LIMIT) -> dict:
    """跑一遍并落 kv。真实账户不可用时也返回结构,只是 why 里写原因。"""
    fills, why = fetch_real_fills(limit)
    decs = sim_decisions(days)
    rep = {
        "ts": time.time(),
        "days": int(days),
        "why": why,
        "comparison": compare(fills, decs),
        "applied_slippage_bps": measured_slippage(),
    }
    if rep["comparison"]["matched"] >= 5:
        m = rep["comparison"]["slippage_bps"]["median"]
        if m is not None and 0 < float(m) < 200:
            kv_set(KV_SLIPPAGE, round(float(m), 2))
            rep["applied_slippage_bps"] = round(float(m), 2)
    kv_set(KV_REPORT, {k: v for k, v in rep.items() if k != "ts"})
    rep["text"] = render(rep)
    return rep


def render(rep: dict) -> str:
    c = rep.get("comparison") or {}
    lines = [f"加密实盘/模拟盘反哺 · 最近 {rep.get('days')} 天"]
    if rep.get("why"):
        lines.append(f"真实成交不可用:{rep['why']}")
        lines.append("（模拟盘继续用配置里的滑点，等配好 OKX 只读密钥再测）")
        return "\n".join(lines)
    lines.append(f"真实成交 {c.get('fills', 0)} 条 / 模拟决策 {c.get('decisions', 0)} 条"
                 f" → 配上 {c.get('matched', 0)} 条"
                 f"（成交率 {c.get('fill_rate')}）")
    sl = c.get("slippage_bps") or {}
    if sl.get("n"):
        lines.append(f"滑点 bps：均值 {sl['mean']} / 中位 {sl['median']} / "
                     f"p90 {sl['p90']}（正数=比决策价更差）")
    dl = c.get("delay_sec") or {}
    if dl.get("n"):
        lines.append(f"决策到成交延迟：中位 {dl['median']}s / p90 {dl['p90']}s")
    if rep.get("applied_slippage_bps"):
        lines.append(f"模拟盘下一轮按 {rep['applied_slippage_bps']} bps 计滑点")
    else:
        lines.append("样本不足 5 条，暂不调整模拟盘滑点")
    return "\n".join(lines)


def save_report(days: int = 30) -> dict:
    rep = report(days)
    try:
        root = Path(__file__).resolve().parents[2]
        d = root / "reports"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"crypto-flywheel-{time.strftime('%Y-%m-%d')}.md"
        p.write_text(rep["text"], encoding="utf-8")
        rep["path"] = str(p)
    except Exception:  # noqa: BLE001
        rep["path"] = ""
    return rep
