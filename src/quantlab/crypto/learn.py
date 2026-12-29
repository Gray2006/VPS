# -*- coding: utf-8 -*-
"""加密量化学习层:决策记忆 + 参数迭代 + 预测归因。全部独立于 A 股。

三件套(和 A 股 selflearn / predict_learn 同思想,表与口径独立):
  1) DecisionLog —— 每下一次单记一条:当时价格、信号强度、参数快照、市场状态。
     事后回填这笔赚没赚。没有记忆的「学习」是假的。
  2) ParamTuner  —— 按历史表现调 仓位比例 / 止损 / 止盈。有滞回、一次只调一个、
     写版本表可追溯。样本少时门槛更高,防「3 笔全对」被当成高胜率。
  3) PredictLog  —— 每轮给每币一个方向判断,到期判对错,并把错误归因到因子。

为什么不放 ML:加密 24×7 但单币一天只有 24 根小时线,一个池子几十条样本,
任何模型都会过拟合。这里用的是可解释的反馈环。
"""
from __future__ import annotations

import json
import math
import time

from .store import store

# 参数可调范围(夹逼,防学习把参数调成 0 或无穷)
BOUNDS = {
    "per_position_pct": (0.05, 0.50),
    "stop_loss": (0.015, 0.20),
    "take_profit": (0.03, 0.60),
    "atr_mult": (1.5, 5.0),          # ATR 止损倍数
    "trailing_activate": (0.01, 0.15),  # 盈利多少后启动追踪
    "trailing_gap": (0.01, 0.10),    # 从峰值回落多少平仓
}

# 单笔风险预算(占权益),波动率自适应仓位用:仓位 = risk_per_trade / atr_pct
DEFAULT_PARAMS = {"per_position_pct": 0.15, "stop_loss": 0.05,
                  "take_profit": 0.15, "threshold": 0.15,
                  "atr_mult": 2.5, "trailing_activate": 0.05,
                  "trailing_gap": 0.04, "risk_per_trade": 0.01,
                  "dca_step": 0.03, "dca_max": 0, "dca_factor": 1.5}

DROP_AFTER_TRIES = 5
HALF_LIFE = 20          # 决策样本的时间衰减:第 20 条之后权重减半


# ---------------------------------------------------------------- 统计工具
def _wilson_lb(hits: int, n: int, z: float = 1.96) -> float:
    """Wilson 下界:小样本全对也不会给出 1.0 的胜率。"""
    if n <= 0:
        return 0.0
    p = hits / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - r) / d)


def _clip(name: str, v: float) -> float:
    lo, hi = BOUNDS.get(name, (0.0, 1.0))
    return max(lo, min(hi, float(v)))


# ---------------------------------------------------------------- 决策记忆
class DecisionLog:
    def __init__(self, account: str = "crypto", strategy: str = ""):
        self.st = store()
        self.account = account
        self.strategy = strategy

    def record(self, symbol: str, action: str, qty: float, price: float,
               strength: float = 0.0, market: str = "",
               params: dict | None = None, note: str = "") -> int:
        now = time.time()
        self.st.conn.execute(
            "INSERT INTO cq_decisions(ts,account,strategy,symbol,action,qty,price,"
            "strength,market,params,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now, self.account, self.strategy, symbol.upper(), action, float(qty),
             float(price), float(strength), market,
             json.dumps(params or {}, ensure_ascii=False), note))
        self.st.conn.commit()
        return int(self.st.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def pending(self, limit: int = 200) -> list[dict]:
        rows = self.st.conn.execute(
            "SELECT * FROM cq_decisions WHERE account=? AND outcome IS NULL "
            "AND dropped=0 ORDER BY ts LIMIT ?", (self.account, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def backfill(self, prices: dict[str, float], min_age: float = 3600.0,
                 limit: int = 300) -> dict:
        """到期回填:按当前价相对记录价的收益。

        prices 里没有的币算「取不到价」,tries+1;试够次数就标 dropped,
        否则已清仓的币会永远占着 pending 最老的位置,堵死后面所有回填。
        """
        todo = self.pending(limit)
        now = time.time()
        done, miss = 0, 0
        for d in todo:
            if now - float(d["ts"]) < min_age:
                continue
            sym = str(d["symbol"])
            px = prices.get(sym) or prices.get(sym.upper())
            if not px:
                tries = int(d.get("tries") or 0) + 1
                drop = 1 if tries >= DROP_AFTER_TRIES else 0
                self.st.conn.execute(
                    "UPDATE cq_decisions SET tries=?, dropped=? WHERE id=?",
                    (tries, drop, int(d["id"])))
                miss += 1
                continue
            base = float(d["price"] or 0)
            if base <= 0:
                self.st.conn.execute("UPDATE cq_decisions SET dropped=1 WHERE id=?",
                                     (int(d["id"]),))
                miss += 1
                continue
            ret = float(px) / base - 1
            if str(d["action"]) == "sell":
                ret = -ret          # 卖出后跌了才算对
            self.st.conn.execute(
                "UPDATE cq_decisions SET outcome=?, outcome_at=? WHERE id=?",
                (ret, now, int(d["id"])))
            done += 1
        self.st.conn.commit()
        return {"reviewed": done, "missing": miss, "pending": len(todo)}

    def stats(self, window: int = 200) -> dict:
        rows = self.st.conn.execute(
            "SELECT outcome, ts FROM cq_decisions WHERE account=? AND outcome IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?", (self.account, int(window))).fetchall()
        n = len(rows)
        if not n:
            return {"n": 0, "win": 0.0, "win_lb": 0.0, "mean": 0.0, "mean_net": 0.0}
        # 时间衰减:越新的样本权重越高
        tot = wsum = 0.0
        hits = 0.0
        for i, r in enumerate(rows):
            w = 0.5 ** (i / HALF_LIFE)
            ret = float(r["outcome"] or 0)
            tot += ret * w
            wsum += w
            if ret > 0:
                hits += w
        mean = tot / wsum if wsum else 0.0
        win = hits / wsum if wsum else 0.0
        return {"n": n, "win": win,
                "win_lb": _wilson_lb(sum(1 for r in rows if float(r["outcome"] or 0) > 0), n),
                "mean": mean, "mean_net": mean - 0.002}   # 扣双边手续费粗估

    def recent(self, limit: int = 50) -> list[dict]:
        rows = self.st.conn.execute(
            "SELECT * FROM cq_decisions WHERE account=? ORDER BY ts DESC LIMIT ?",
            (self.account, int(limit))).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- 参数迭代
class ParamTuner:
    def __init__(self, account: str = "crypto", strategy: str = ""):
        self.st = store()
        self.account = account
        self.strategy = strategy

    def current(self) -> dict:
        params = dict(DEFAULT_PARAMS)
        row = self.st.conn.execute(
            "SELECT params FROM cq_versions WHERE account=? AND strategy=? "
            "ORDER BY id DESC LIMIT 1", (self.account, self.strategy)).fetchone()
        if row:
            try:
                params.update(json.loads(row["params"] or "{}"))
            except Exception:
                pass
        return params

    def _prior_shrink(self, params: dict, n: int) -> dict | None:
        """本地样本不足时,用群体先验把参数往群体均值拉。

        配置 `crypto_quant.prior_shrink` 关掉就不碰(默认开)。
        """
        try:
            from .. import feedback
            from ..config import cfg
            if not bool((cfg().get("crypto_quant") or {}).get("prior_shrink", True)):
                return None
            got = feedback.shrink_params("crypto", self.strategy, params, n)
        except Exception:  # noqa: BLE001
            return None
        if not got:
            return None
        out = dict(params)
        out.update(got)
        for k in ("per_position_pct", "stop_loss"):
            if k in got:
                out[k] = round(_clip(k, float(out[k])), 4)
        return out

    def _decide(self, params: dict, stats: dict) -> tuple[dict, str, float]:
        """纯计算:返回 (新参数, 理由, 评分)。不落库,预览也用它。"""
        out = dict(params)
        n = int(stats.get("n") or 0)
        if n < 12:
            shr = self._prior_shrink(params, n)
            if shr:
                return shr, f"本地样本 {n} 条(<12),按群体先验收缩", float("-inf")
            return out, f"样本 {n} 条(<12),参数不动", float("-inf")
        win_lb = float(stats.get("win_lb") or 0)
        mean_net = float(stats.get("mean_net") or 0)
        changed, reason = "", ""
        # 一次只调一个:先看胜率,再看仓位
        if win_lb < 0.30 and mean_net < 0:
            out["per_position_pct"] = round(_clip("per_position_pct",
                                                  params["per_position_pct"] * 0.8), 4)
            changed = "per_position_pct"
            reason = f"胜率下界 {win_lb:.2f}<0.30 且净收益为负,降仓"
        elif win_lb > 0.45 and mean_net > 0:
            out["per_position_pct"] = round(_clip("per_position_pct",
                                                  params["per_position_pct"] * 1.1), 4)
            changed = "per_position_pct"
            reason = f"胜率下界 {win_lb:.2f}>0.45 且净收益为正,加仓"
        elif win_lb >= 0.30 and win_lb <= 0.45 and mean_net < 0:
            out["stop_loss"] = round(_clip("stop_loss", params["stop_loss"] * 0.9), 4)
            changed = "stop_loss"
            reason = f"胜率一般({win_lb:.2f})但净收益为负,收紧止损"
        if not changed or abs(out[changed] - params[changed]) < 1e-4:
            return out, f"变化不足 1e-4,参数不动(胜率下界 {win_lb:.2f})", \
                float(stats.get("mean") or 0)
        score = win_lb * (1 + max(-0.5, min(0.5, mean_net * 10)))
        return out, reason, score

    def preview(self, stats: dict | None = None) -> dict:
        params = self.current()
        stats = stats or DecisionLog(self.account, self.strategy).stats()
        new, reason, score = self._decide(params, stats)
        return {"old": params, "new": new, "reason": reason,
                "score": score, "stats": stats}

    def tune(self, stats: dict | None = None) -> dict:
        params = self.current()
        stats = stats or DecisionLog(self.account, self.strategy).stats()
        new, reason, score = self._decide(params, stats)
        if new == params:
            return {"changed": False, "params": params, "reason": reason,
                    "stats": stats}
        with self.st.conn as c:
            c.execute("INSERT INTO cq_versions(ts,account,strategy,params,reason,score,n) "
                      "VALUES(?,?,?,?,?,?,?)",
                      (time.time(), self.account, self.strategy,
                       json.dumps(new, ensure_ascii=False), reason,
                       None if score == float("-inf") else score,
                       int(stats.get("n") or 0)))
        return {"changed": True, "params": new, "reason": reason, "stats": stats}

    def versions(self, limit: int = 20) -> list[dict]:
        rows = self.st.conn.execute(
            "SELECT * FROM cq_versions WHERE account=? AND strategy=? "
            "ORDER BY id DESC LIMIT ?", (self.account, self.strategy, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def commit(self, params: dict, reason: str = "", score: float | None = None,
               n: int = 0) -> None:
        """外部(如本地自动迭代)直接把一组参数写成一个新版本, 引擎下一轮读它。"""
        with self.st.conn as c:
            c.execute("INSERT INTO cq_versions(ts,account,strategy,params,reason,score,n) "
                      "VALUES(?,?,?,?,?,?,?)",
                      (time.time(), self.account, self.strategy,
                       json.dumps(params, ensure_ascii=False), reason, score, int(n)))


# ---------------------------------------------------------------- 预测记忆
class PredictLog:
    def __init__(self, account: str = "crypto"):
        self.st = store()
        self.account = account

    def record(self, symbol: str, prob: dict, verdict: str, strength: float,
               factors: list[dict], ref_price: float, horizon: int,
               bar_ts: float, day_key: str | None = None) -> int:
        fs = sorted(factors, key=lambda x: -abs(float(x.get("contrib") or 0)))[:6]
        with self.st.conn as c:
            cur = c.execute(
                "INSERT INTO cq_predictions(ts,bar_ts,account,symbol,horizon,prob_up,"
                "prob_flat,prob_down,verdict,strength,factors,ref_price) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), float(bar_ts), self.account, symbol.upper(), int(horizon),
                 float(prob.get("up") or 0), float(prob.get("flat") or 0),
                 float(prob.get("down") or 0), verdict, float(strength),
                 json.dumps([{"key": f.get("key"), "name": f.get("name"),
                              "contrib": round(float(f.get("contrib") or 0), 4)}
                             for f in fs], ensure_ascii=False),
                 float(ref_price)))
            return int(cur.lastrowid or 0)

    def due(self, limit: int = 200) -> list[dict]:
        """到期未回填:bar_ts + horizon 根 K 线已过。按 bar 数算不按自然日。"""
        rows = self.st.conn.execute(
            "SELECT * FROM cq_predictions WHERE account=? AND correct IS NULL "
            "ORDER BY bar_ts LIMIT ?", (self.account, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def review(self, pid: int, actual_ret: float, threshold: float) -> dict:
        if actual_ret > threshold:
            adir = "up"
        elif actual_ret < -threshold:
            adir = "down"
        else:
            adir = "flat"
        row = self.st.conn.execute(
            "SELECT prob_up,prob_flat,prob_down FROM cq_predictions WHERE id=?",
            (int(pid),)).fetchone()
        if not row:
            return {"ok": False, "why": "没这条"}
        m = max((float(row["prob_up"] or 0), "up"),
                (float(row["prob_flat"] or 0), "flat"),
                (float(row["prob_down"] or 0), "down"))
        pdir = m[1]
        correct = 1 if pdir == adir else 0
        with self.st.conn as c:
            c.execute("UPDATE cq_predictions SET actual_ret=?, actual_dir=?, correct=?, "
                      "reviewed_at=? WHERE id=?",
                      (float(actual_ret), adir, correct, time.time(), int(pid)))
        return {"ok": True, "pred": pdir, "actual": adir, "correct": bool(correct)}

    def stats(self, window: int = 300) -> dict:
        rows = self.st.conn.execute(
            "SELECT correct, actual_dir, verdict FROM cq_predictions "
            "WHERE account=? AND correct IS NOT NULL ORDER BY ts DESC LIMIT ?",
            (self.account, int(window))).fetchall()
        n = len(rows)
        if not n:
            return {"n": 0, "acc": 0.0, "by_dir": {}, "by_verdict": {}}
        hit = sum(1 for r in rows if int(r["correct"]) == 1)
        by_dir: dict[str, list[int]] = {}
        by_verdict: dict[str, list[int]] = {}
        for r in rows:
            by_dir.setdefault(str(r["actual_dir"] or ""), []).append(int(r["correct"]))
            by_verdict.setdefault(str(r["verdict"] or ""), []).append(int(r["correct"]))
        return {"n": n, "acc": hit / n,
                "by_dir": {k: {"n": len(v), "acc": sum(v) / len(v)} for k, v in by_dir.items()},
                "by_verdict": {k: {"n": len(v), "acc": sum(v) / len(v)}
                               for k, v in by_verdict.items()}}

    def factor_report(self, window: int = 400) -> list[dict]:
        rows = self.st.conn.execute(
            "SELECT factors, correct FROM cq_predictions "
            "WHERE account=? AND correct IS NOT NULL ORDER BY ts DESC LIMIT ?",
            (self.account, int(window))).fetchall()
        agg: dict[str, dict] = {}
        for r in rows:
            try:
                fs = json.loads(r["factors"] or "[]")
            except Exception:
                continue
            ok = int(r["correct"]) == 1
            for f in fs:
                key = str(f.get("key") or "")
                if not key:
                    continue
                a = agg.setdefault(key, {"key": key, "name": f.get("name") or key,
                                         "hit": 0, "miss": 0})
                if ok:
                    a["hit"] += 1
                else:
                    a["miss"] += 1
        out = []
        for a in agg.values():
            n = a["hit"] + a["miss"]
            if n < 5:
                continue
            out.append({"key": a["key"], "name": a["name"], "n": n,
                        "hit": a["hit"], "miss": a["miss"], "acc": a["hit"] / n})
        out.sort(key=lambda x: x["acc"])
        return out

    def factor_edge_report(self, window: int = 400) -> list[dict]:
        """按「因子贡献方向 vs 实际涨跌」统计每个因子的边际。

        比 factor_report 精确:同一笔预测里有 6 个因子,不能因为整体猜对就把
        6 个都算对。这里只看这个因子自己指的方向对不对 ——
        contrib>0 应该涨、contrib<0 应该跌,判反了记 miss。
        """
        rows = self.st.conn.execute(
            "SELECT factors, actual_dir FROM cq_predictions "
            "WHERE account=? AND correct IS NOT NULL AND actual_dir IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?", (self.account, int(window))).fetchall()
        agg: dict[str, dict] = {}
        for r in rows:
            try:
                fs = json.loads(r["factors"] or "[]")
            except Exception:
                continue
            d = str(r["actual_dir"] or "")
            if d not in ("up", "down"):
                continue
            up = d == "up"
            for f in fs:
                key = str(f.get("key") or "")
                try:
                    contrib = float(f.get("contrib") or 0)
                except (TypeError, ValueError):
                    continue
                if key == "" or abs(contrib) < 1e-6:
                    continue          # 没表态的因子不掺和
                a = agg.setdefault(key, {"key": key, "name": f.get("name") or key,
                                         "hit": 0, "miss": 0})
                if (contrib > 0) == up:
                    a["hit"] += 1
                else:
                    a["miss"] += 1
        out = []
        for a in agg.values():
            n = a["hit"] + a["miss"]
            if n < 8:
                continue
            out.append({"key": a["key"], "name": a["name"], "n": n,
                        "hit": a["hit"], "miss": a["miss"], "edge": a["hit"] / n})
        out.sort(key=lambda x: x["edge"])
        return out

    def recent(self, limit: int = 40) -> list[dict]:
        rows = self.st.conn.execute(
            "SELECT * FROM cq_predictions WHERE account=? ORDER BY ts DESC LIMIT ?",
            (self.account, int(limit))).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- 因子权重自迭代
class FactorTuner:
    """因子权重自迭代:策略自己的「哪个因子在说谎」检查。

    参数 tuner 调的是仓位/止损这种外围参数,因子权重才是策略的骨头。
    这里用实盘预测的因子归因(factor_edge_report)给每个因子算边际:
      边际 < 45% → 降权,> 55% → 升权,一次最多动 12%,权重夹在 2%~45%
    改动留痕在 KV 的 wver:{account},能追溯是哪批数据改的。

    为什么不用回测来调权重:回测调出来的权重是拟合历史,实盘表现才是真账。
    """

    def __init__(self, account: str = "crypto"):
        self.st = store()
        self.account = account

    @property
    def _key(self) -> str:
        return f"weights:{self.account}"

    def current(self) -> dict:
        from .strategy import DEFAULT_WEIGHTS
        base = dict(DEFAULT_WEIGHTS)
        # 因子池以云端模型包为准;拿不到时用全量默认
        try:
            from .. import model as M
            mw = M.weights("crypto", "multifactor")
            if mw:
                base = {k: float(mw[k]) for k in mw if k in DEFAULT_WEIGHTS} or base
        except Exception:  # noqa: BLE001
            pass
        saved = self.st.get(self._key) or {}
        for k, v in saved.items():
            if k in base:
                try:
                    base[k] = float(v)
                except (TypeError, ValueError):
                    pass
        tot = sum(base.values()) or 1.0
        return {k: v / tot for k, v in base.items()}

    def apply(self, weights: dict, reason: str = "") -> dict:
        """外部(如本地自动迭代)直接写入一组因子权重。

        传进来的可以是不归一化的原始权重(比如 {"lowvol": 1.0} 表示只留低波),
        这里补齐缺失的因子为 0 后再归一化, 避免和 DEFAULT_WEIGHTS 混成一团。
        """
        from .strategy import DEFAULT_WEIGHTS
        full = {k: 0.0 for k in DEFAULT_WEIGHTS}
        for k, v in (weights or {}).items():
            if k in full:
                full[k] = max(0.0, float(v))
        tot = sum(full.values())
        if tot <= 0:
            full = dict(DEFAULT_WEIGHTS)
            tot = sum(full.values()) or 1.0
        norm = {k: round(v / tot, 4) for k, v in full.items()}
        try:
            self.st.set(self._key, norm)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.st.set(f"wver:{self.account}",
                        {"ts": time.time(), "reason": reason, "weights": norm})
        except Exception:  # noqa: BLE001
            pass
        return norm

    def tune(self, report: list[dict], min_n: int = 20, step: float = 0.08,
             lo: float = 0.02, hi: float = 0.45) -> dict:
        """保守调权:样本不够不动、偏离不够大不动、一次最多动 8%。

        IC 体检(tools/crypto_factor_ic.py)显示这些因子的预测力都在 0.02~0.05
        量级,统计上很弱。在这种信噪比下调权,大部分时候是在拟合噪声 ——
        所以门槛设得比参数 tuner 更严,宁可不动。
        """
        w = self.current()
        moves: list[str] = []
        for r in report or []:
            k = str(r.get("key") or "")
            if k not in w:
                continue
            if int(r.get("n") or 0) < min_n:
                continue
            edge = r.get("edge")
            edge = 0.5 if edge is None else float(edge)
            if edge < 0.40:
                w[k] *= (1 - step)
                moves.append(f"{r.get('name') or k} 边际 {edge:.0%} 降权")
            elif edge > 0.60:
                w[k] *= (1 + step)
                moves.append(f"{r.get('name') or k} 边际 {edge:.0%} 升权")
        if not moves:
            return {"changed": False, "weights": w, "reason": "因子边际正常,不动"}
        w = {k: max(lo, min(hi, float(v))) for k, v in w.items()}
        tot = sum(w.values()) or 1.0
        w = {k: v / tot for k, v in w.items()}
        note = ";".join(moves)[:220]
        self.st.set(self._key, {k: round(v, 4) for k, v in w.items()})
        hist = self.st.get(f"wver:{self.account}") or []
        if not isinstance(hist, list):
            hist = []
        hist.append({"ts": time.time(),
                     "weights": {k: round(v, 4) for k, v in w.items()},
                     "reason": note})
        self.st.set(f"wver:{self.account}", hist[-30:])
        return {"changed": True, "weights": w, "reason": note}

    def versions(self, limit: int = 6) -> list[dict]:
        hist = self.st.get(f"wver:{self.account}") or []
        return hist[-int(limit):] if isinstance(hist, list) else []


# ---------------------------------------------------------------- 日报
def daily_report(account: str = "crypto", strategy: str = "") -> str:
    dlog = DecisionLog(account, strategy)
    plog = PredictLog(account)
    tuner = ParamTuner(account, strategy)
    ds = dlog.stats()
    ps = plog.stats()
    pv = tuner.preview(ds)
    lines = [f"# 加密量化学习日报 {time.strftime('%Y-%m-%d %H:%M')}", "",
             f"## 执行记忆({account})",
             f"- 样本 {ds.get('n', 0)} 条,胜率 {ds.get('win', 0):.1%},"
             f"下界 {ds.get('win_lb', 0):.1%}",
             f"- 平均收益 {ds.get('mean', 0):+.2%}(扣费 {ds.get('mean_net', 0):+.2%})",
             "", "## 参数建议",
             f"- {pv['reason']}",
             f"- 仓位 {pv['new']['per_position_pct']:.0%} · 止损 {pv['new']['stop_loss']:.1%}"
             f" · 止盈 {pv['new']['take_profit']:.1%}", "",
             "## 预测准确率",
             f"- 样本 {ps.get('n', 0)},准确率 {ps.get('acc', 0):.1%}"]
    for d, v in (ps.get("by_dir") or {}).items():
        lines.append(f"  - 实际{d}:{v['acc']:.1%}({v['n']} 条)")
    fr = plog.factor_report()[:5]
    if fr:
        lines += ["", "## 因子误导率(低=在骗人)"]
        for f in fr:
            lines.append(f"- {f['name']}:{f['acc']:.1%}({f['n']} 条)")
    return "\n".join(lines)


def summary(account: str = "crypto") -> dict:
    return {"decisions": DecisionLog(account).stats(),
            "predictions": PredictLog(account).stats(),
            "params": ParamTuner(account).current()}
