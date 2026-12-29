"""本地自动迭代: 走前测试调参, 不需要 LLM 参与。

和 ``learn.ParamTuner`` 的区别:
  ParamTuner 是"在线"调参, 靠每笔成交的反馈微调;
  这里是"离线"调参, 在完整历史上做多段走前测试, 挑最稳的一组参数。

为什么用日线: 1h 的 ATR 只有 0.6%, 半根波动还不够付 0.2% 往返手续费,
止损和动态仓位都会被压死。日线 ATR 约 5%, 参数才算得动。
"""
from __future__ import annotations

import itertools
import json
import os
import statistics
import time

from . import backtest as bt
from . import feed

BARS = 800          # 总长度(日线)
SEGS = 4            # 切几段做走前测试
MIN_GAIN = 0.02     # 新参数至少比旧的再好 2 个百分点才换
GRID_BARS = (400, 600, 800)   # 用来交叉验证的窗口长度

GRID = {
    "weights": {
        "lowvol": {"lowvol": 1.0},
        "mom60": {"mom60": 1.0},
        "trend": {"trend": 1.0},
        "multifactor": None,
    },
    "max_positions": [2, 3],
    "stop_loss": [0.04, 0.05],
    "take_profit": [0.10, 0.15],
}

# 调参只在安全范围内动, 防止跑飞
BOUNDS = {
    "stop_loss": (0.03, 0.08),
    "take_profit": (0.06, 0.20),
    "max_positions": (1, 4),
}


def _data_dir() -> str:
    try:
        from .. import config as C
        return os.path.dirname(getattr(C, "CONFIG_PATH", "") or "config.json")
    except Exception:  # noqa: BLE001
        return "."


def _path(name: str) -> str:
    d = _data_dir()
    p = os.path.join(d, "data", name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def params_path() -> str:
    return _path("crypto_autotune.json")


def history_path() -> str:
    return _path("crypto_autotune_log.jsonl")


def current_params() -> dict:
    try:
        return json.load(open(params_path(), encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"weights": None, "max_positions": 3, "stop_loss": 0.04,
                "take_profit": 0.12, "updated": None, "score": None}


def history(limit: int = 20) -> list[dict]:
    try:
        rows = [json.loads(x) for x in open(history_path(), encoding="utf-8") if x.strip()]
        return rows[-limit:]
    except Exception:  # noqa: BLE001
        return []


def fetch(sym: str, need: int, bar: str = "1d") -> list[dict]:
    got, end = [], None
    while len(got) < need:
        n = min(1000, need - len(got))
        try:
            k = feed.klines(sym, bar, n, end_time=end)
        except Exception:  # noqa: BLE001
            break
        if not k:
            break
        got = k + got
        end = int(k[0]["t"]) - 1
        if len(k) < n:
            break
    return got[-need:] if len(got) >= need else []


def load_cache(pool: list[str] | None = None, bar: str = "1d") -> dict[str, list[dict]]:
    if not pool:
        pool = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
    cache = {}
    for s in pool:
        v = fetch(s, BARS, bar)
        if v:
            cache[s] = v
    if not cache:
        return {}
    unit = {"1d": 86400, "4h": 14400, "1h": 3600, "15m": 900, "5m": 300}.get(bar, 86400)
    last = max(v[-1]["t"] for v in cache.values())
    fresh = last - 3 * unit * 1000
    for s in [s for s, v in cache.items() if v[-1]["t"] < fresh]:
        del cache[s]
    return cache


def evaluate(cache: dict, seg_len: int, weights, pos: int, sl: float, tp: float,
             bar: str = "1d", segs: int = SEGS) -> list[float]:
    """每段独立起算, 返回各段收益率。"""
    total = len(next(iter(cache.values())))
    orig = feed.klines
    rets = []
    try:
        for i in range(segs):
            hi = total - i * seg_len
            lo = max(0, hi - seg_len)
            if lo >= hi:
                break
            sliced = {s: v[lo:hi] for s, v in cache.items()}
            feed.klines = (lambda sl_: (lambda sym, bar_, limit=1000, **kw: sl_.get(sym, [])))(sliced)
            r = bt.run_backtest(list(sliced), bar=bar, bars=seg_len, initial=1000.0,
                                weights=weights, max_positions=pos, top_pct=0.2,
                                params={"stop_loss": sl, "take_profit": tp, "atr_mult": 0})
            if not r.get("ok"):
                return []
            rets.append(r["final_equity"] / 1000.0 - 1)
    finally:
        feed.klines = orig
    return rets


def score(rets: list[float]) -> float:
    """保守打分: 6 成看最差那段, 4 成看中位数。最差段决定爆仓风险。"""
    if not rets:
        return -9.9
    return 0.6 * min(rets) + 0.4 * statistics.median(rets)


def apply_to_engine(result: dict, account: str = "crypto") -> dict:
    """把调参结果写进引擎真正读的地方: 因子权重 -> FactorTuner, 外围参数 -> ParamTuner。

    写完引擎下一轮 run_once 就会用新参数, 不用重启。
    """
    out = {"weights": None, "params": None}
    if not result.get("ok") or not result.get("adopted"):
        return out
    b = result["best"]
    try:
        from .learn import FactorTuner
        out["weights"] = FactorTuner(account).apply(
            b.get("weights") or {"lowvol": 1.0},
            reason=f"autotune {result.get('ts')} score {b['score']:+.2%}")
    except Exception as e:  # noqa: BLE001
        out["weights_error"] = str(e)[:120]
    try:
        from .learn import ParamTuner
        t = ParamTuner(account, "multifactor")
        cur = t.current()
        new = dict(cur)
        new.update({
            "stop_loss": float(b["stop_loss"]),
            "take_profit": float(b["take_profit"]),
        })
        t.commit(new, reason=f"autotune {b['weights_name']} score {b['score']:+.2%}",
                 score=b["score"], n=int(result.get("tried") or 0))
        out["params"] = {k: new[k] for k in ("stop_loss", "take_profit")}
    except Exception as e:  # noqa: BLE001
        out["params_error"] = str(e)[:120]
    # max_positions 引擎是从 config 读的, 不走 ParamTuner, 得单独写
    try:
        from ..config import cfg
        c = cfg()
        c.set("crypto_quant.max_positions", int(b["max_positions"]))
        c.save()
        out["max_positions"] = int(b["max_positions"])
    except Exception as e:  # noqa: BLE001
        out["max_positions_error"] = str(e)[:120]
    return out


def run(pool: list[str] | None = None, bar: str = "1d", force: bool = False,
        dry: bool = False, on_progress=None, apply: bool = True) -> dict:
    cache = load_cache(pool, bar)
    if not cache:
        return {"ok": False, "reason": "拉不到历史数据"}
    seg_len = BARS // SEGS
    cur = current_params()
    cur_score = score(evaluate(cache, seg_len, cur.get("weights"),
                               int(cur.get("max_positions") or 3),
                               float(cur.get("stop_loss") or 0.04),
                               float(cur.get("take_profit") or 0.12), bar))

    best = None
    tried = 0
    combos = list(itertools.product(GRID["weights"].items(), GRID["max_positions"],
                                    GRID["stop_loss"], GRID["take_profit"]))
    for (wname, w), pos, sl, tp in combos:
        if not (BOUNDS["stop_loss"][0] <= sl <= BOUNDS["stop_loss"][1]):
            continue
        if not (BOUNDS["take_profit"][0] <= tp <= BOUNDS["take_profit"][1]):
            continue
        if not (BOUNDS["max_positions"][0] <= pos <= BOUNDS["max_positions"][1]):
            continue
        rets = evaluate(cache, seg_len, w, pos, sl, tp, bar)
        tried += 1
        if on_progress:
            try:
                on_progress(tried, len(combos))
            except Exception:  # noqa: BLE001
                pass
        if not rets:
            continue
        sc = score(rets)
        if best is None or sc > best["score"]:
            best = {"weights_name": wname, "weights": w, "max_positions": pos,
                    "stop_loss": sl, "take_profit": tp, "score": sc, "rets": rets,
                    "pos_segs": sum(1 for x in rets if x > 0)}
    if not best:
        return {"ok": False, "reason": "所有组合都失败", "tried": tried}

    adopted = bool(force or (best["score"] > cur_score + MIN_GAIN
                             and best["pos_segs"] >= SEGS - 1))
    result = {
        "ok": True, "tried": tried, "adopted": adopted,
        "current": {"params": cur, "score": round(cur_score, 4)},
        "best": {"weights_name": best["weights_name"], "max_positions": best["max_positions"],
                 "stop_loss": best["stop_loss"], "take_profit": best["take_profit"],
                 "score": round(best["score"], 4), "pos_segs": best["pos_segs"],
                 "segs": [round(x, 4) for x in best["rets"]]},
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if adopted and not dry:
        out = {k: best[k] for k in ("weights", "max_positions", "stop_loss", "take_profit")}
        out.update({"updated": result["ts"], "score": round(best["score"], 4),
                    "prev_score": round(cur_score, 4), "weights_name": best["weights_name"],
                    "pool_size": len(cache), "bar": bar})
        json.dump(out, open(params_path(), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        if apply:
            result["applied"] = apply_to_engine(result)
    if not dry:
        with open(history_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
    return result


def _cli() -> int:
    """命令行入口。

      python -m quantlab.crypto.autotune              跑一轮(采纳)
      python -m quantlab.crypto.autotune --dry        只看不写
      python -m quantlab.crypto.autotune --loop 86400 常驻, 每 24 小时跑一轮
    """
    import argparse
    ap = argparse.ArgumentParser(description="本地自动调参")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--bar", default="1d")
    ap.add_argument("--loop", type=int, default=0, help="秒, 0 表示只跑一次")
    a = ap.parse_args()
    try:
        from ..config import cfg
        c = cfg().get("crypto_quant") or {}
        pool = list(c.get("pool") or [])
    except Exception:  # noqa: BLE001
        pool = []
    while True:
        r = run(pool or None, a.bar, force=a.force, dry=a.dry)
        if r.get("ok"):
            b = r["best"]
            print(f"[{r['ts']}] 试 {r['tried']} 组, "
                  f"{'采纳' if r['adopted'] else '未采纳'} "
                  f"{b['weights_name']} 仓{b['max_positions']} "
                  f"止损{b['stop_loss']:.0%} 止盈{b['take_profit']:.0%} "
                  f"分数{b['score']:+.2%} ({b['pos_segs']}/{len(b['segs'])} 段为正)",
                  flush=True)
        else:
            print(f"失败: {r.get('reason')}", flush=True)
        if a.loop <= 0:
            return 0 if r.get("ok") else 1
        time.sleep(max(600, a.loop))


if __name__ == "__main__":
    raise SystemExit(_cli())
