# -*- coding: utf-8 -*-
"""一轮加密量化:拉行情 → 打分 → 撮合 → 调仓 → 记账 → 学一轮。

设计原则:
  * 只有一个入口 run_once(),调度器、界面「立即跑一轮」、脚本都走它,
    行为一致,不会出现「手动点一下和自动跑的结果对不上」
  * 幂等:同一根 K 线的预测只记一次;挂单撮合不重复扣钱
  * 所有数字落 crypto.db,进程重启后接着算,不需要内存状态
"""
from __future__ import annotations

import time

from ..config import cfg
from . import feed, metrics, universe
from .learn import DecisionLog, FactorTuner, ParamTuner, PredictLog
from .risk import RiskGate
from .sim import CryptoSim
from .store import store
from .strategy import CryptoStrategy, atr_pct, breadth, btc_regime

DEFAULT_POOL = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]


def _cfg() -> dict:
    c = cfg()
    d = dict(c.get("crypto_quant") or {})
    d.setdefault("pool", DEFAULT_POOL)
    d.setdefault("bar", "4h")
    d.setdefault("initial_cash", 100000.0)
    d.setdefault("fee_rate", 0.001)
    # 滑点:配置里写了就用配置的;没写才看实测(实盘成交反哺回来的),
    # 最后才退回 2bps。纸面永远比真钱乐观,这条链别写死。
    if "slippage_bps" not in d:
        try:
            from . import flywheel as _fw
            d["slippage_bps"] = _fw.measured_slippage() or 2.0
        except Exception:  # noqa: BLE001
            d["slippage_bps"] = 2.0
    d.setdefault("per_position_pct", 0.15)
    d.setdefault("stop_loss", 0.05)
    d.setdefault("take_profit", 0.15)
    d.setdefault("threshold", 0.55)
    d.setdefault("max_positions", 6)
    d.setdefault("learn", True)
    d.setdefault("account", "crypto")
    d.setdefault("mode", "trend")
    d.setdefault("strict_regime", True)          # trend | grid
    d.setdefault("cooldown_bars", 18)       # 同币开仓冷却:几根 K 线内不重复开
    d.setdefault("cooldown_seconds", 0)     # >0 时按秒冷却,秒级模式下用它
    d.setdefault("channel", "sim")         # sim / okx-demo / okx-real,回流时标记
    d.setdefault("leverage", 1.0)          # 1 = 现货全款;>1 是保证金杠杆
    d.setdefault("maintenance_margin", 0.005)  # 维持保证金率,跌破即强平
    d.setdefault("scalp", False)           # 滚仓模式:到净利就平,不等信号
    d.setdefault("scalp_take", 0.004)      # 滚仓目标:扣双边费用后的净收益
    d.setdefault("scalp_stop", 0.006)      # 滚仓止损(净)
    d.setdefault("min_edge", 0.0)          # 开仓要求的最小预期净利,不够别开
    d.setdefault("allow_short", True)      # 允许做空(盘面弱时开空,强势里不做)
    d.setdefault("risk", {})               # 风控闸覆盖项
    return d


class CryptoEngine:
    def __init__(self, account: str = "crypto"):
        self.cfg = _cfg()
        self.account = account or self.cfg.get("account") or "crypto"
        self.st = store()
        # 行情源与代理:config 优先,默认直连(本机系统代理出口不通,见 feed.py)
        if self.cfg.get("base_url"):
            feed.set_base(str(self.cfg["base_url"]))
        feed.set_proxy(str(self.cfg.get("proxy") or ""))
        self.tuner = ParamTuner(self.account, "multifactor")
        self.params = self.tuner.current()
        # 还没有调参版本时,以 config 里的设置为准(否则改 config 不生效)
        raw = cfg().get("crypto_quant") or {}
        try:
            if not self.tuner.versions(1):
                for k in ("per_position_pct", "stop_loss", "take_profit", "atr_mult",
                          "trailing_activate", "trailing_gap", "risk_per_trade",
                          "threshold"):
                    if self.cfg.get(k) is not None:
                        self.params[k] = float(self.cfg[k])
                # 冷启动:用户没显式写过仓位/止损时,用群体先验起步。
                # 有本地版本后不再用 —— 别人的数据只能帮开头,不能一直盖自己的账。
                try:
                    from ..feedback import bootstrap_params
                    for k, v in (bootstrap_params("crypto", "multifactor") or {}).items():
                        if k not in raw:
                            self.params[k] = float(v)
                except Exception:
                    pass
        except Exception:
            pass
        self.sim = self._make_gateway()
        self.ftuner = FactorTuner(self.account)
        self.strategy = CryptoStrategy(weights=self.ftuner.current(),
                                       threshold=float(self.params.get("threshold") or 0.55))
        self.dlog = DecisionLog(self.account, "multifactor")
        self.plog = PredictLog(self.account)
        self.risk = RiskGate(self.account, self.cfg.get("risk") or {})
        self._round = int(self.st.get(f"round:{self.account}", 0) or 0)
        self._seen_reset = self.st.get(f"reset_at:{self.account}")

    # ------------------------------------------------------------ 数据回流
    @property
    def channel(self) -> str:
        return str(self.cfg.get("channel") or "sim")

    def _make_gateway(self):
        """按 channel 造下单通道。

        sim      → CryptoSim(本地撮合,默认)
        okx-live → OKX 永续合约真钱
        okx-demo → OKX 永续合约模拟盘(真接口,假资金)

        实盘的一切参数都从 config 的 broker.okx 段读,密钥从环境变量或
        USER_DIR/okx.key 读(见 security/okx_creds.py),不落代码。
        """
        ch = str(self.cfg.get("channel") or "sim").lower().strip()
        if ch not in ("okx-live", "okx-demo"):
            return CryptoSim(self.account,
                             initial_cash=float(self.cfg.get("initial_cash") or 100000),
                             fee_rate=float(self.cfg.get("fee_rate") or 0.001),
                             slippage_bps=float(self.cfg.get("slippage_bps") or 2.0),
                             leverage=float(self.cfg.get("leverage") or 1.0),
                             maintenance_margin=float(
                                 self.cfg.get("maintenance_margin") or 0.005))

        # ---- 实盘/模拟盘:读密钥
        try:
            from ..security import okx_creds as _oc
            c = _oc.load_creds()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"读取 OKX 密钥失败: {e}") from e
        if not (c.get("api_key") and c.get("api_secret") and c.get("passphrase")):
            raise RuntimeError(
                "缺少 OKX 密钥。请在服务器上设置环境变量 "
                "OKX_API_KEY / OKX_API_SECRET / OKX_PASSPHRASE "
                "(写进 /root/quant/gray/.env 并由 systemd 加载)")

        from .okx_swap import OKXSwapGateway
        broker = (self.cfg.get("broker") or {}) if isinstance(self.cfg, dict) else {}
        o = (broker.get("okx") or {}) if isinstance(broker, dict) else {}
        demo = ch == "okx-demo" or bool(o.get("demo"))
        gw = OKXSwapGateway(
            self.account,
            api_key=str(c["api_key"]), api_secret=str(c["api_secret"]),
            passphrase=str(c["passphrase"]),
            leverage=float(self.cfg.get("leverage") or 1.0),
            initial_cash=float(self.cfg.get("initial_cash") or 0.0),
            fee_rate=float(self.cfg.get("fee_rate") or 0.0005),
            maintenance_margin=float(self.cfg.get("maintenance_margin") or 0.005),
            dry_run=bool(self.cfg.get("dry_run")),
            demo=demo,
            proxy=str(self.cfg.get("proxy") or ""),
            max_order_usdt=float(self.cfg.get("max_order_usdt") or 50.0),
            max_total_usdt=float(self.cfg.get("max_total_usdt") or 500.0),
            store=self.st,
        )
        try:
            gw.sync_positions()
            gw.sync_equity()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 实盘首次同步失败: {e}", flush=True)
        return gw

    def _equity(self) -> float:
        try:
            return float(self.sim.account_info().get("equity") or 0.0)
        except Exception:
            return 0.0

    def _report_decision(self, did: int, sym: str, side: str, qty: float,
                         price: float, strength: float, params: dict,
                         reason: str) -> None:
        """脱敏上报一条决策:只发比例和参数,不发金额。

        event_id 用库里的决策 id —— 回填时 outcome 事件靠它配对。
        失败静默:回流不能影响交易。
        """
        try:
            from ..feedback import _ratio, push
            eq = self._equity()
            push("decision", "crypto",
                 {"symbol": sym, "side": side,
                  "strength": round(float(strength or 0), 4),
                  "notional_ratio": _ratio(float(qty) * float(price), eq),
                  "params": {k: round(float(v), 4) for k, v in (params or {}).items()
                             if isinstance(v, (int, float))},
                  "reason": str(reason or "")[:60]},
                 event_id=f"cq-dec-{did}", strategy="multifactor",
                 channel=self.channel)
        except Exception:
            pass

    def _report_new_outcomes(self, since_ts: float) -> None:
        """这一轮回填到的决策,逐条上报结果。"""
        try:
            from ..feedback import push
            rows = self.st.conn.execute(
                "SELECT id, action, outcome FROM cq_decisions "
                "WHERE account=? AND outcome IS NOT NULL AND outcome_at>=?",
                (self.account, float(since_ts))).fetchall()
            for r in rows:
                push("outcome", "crypto",
                     {"ret": round(float(r["outcome"]), 6), "side": r["action"]},
                     event_id=f"cq-out-{r['id']}", ref=f"cq-dec-{r['id']}",
                     strategy="multifactor", channel=self.channel)
        except Exception:
            pass

    def _report_tune(self, tuned: dict) -> None:
        try:
            from ..feedback import push
            push("tune", "crypto",
                 {"params": {k: round(float(v), 4) for k, v in (tuned.get("params") or {}).items()
                             if isinstance(v, (int, float))},
                  "reason": str(tuned.get("reason") or "")[:120],
                  "n": int((tuned.get("stats") or {}).get("n") or 0),
                  "score": tuned.get("score")},
                 event_id=f"cq-tune-{self.account}-{int(time.time() // 60)}",
                 strategy="multifactor", channel=self.channel)
        except Exception:
            pass

    def _report_prediction(self, pid: int, s: dict, prob: dict, horizon: int) -> None:
        """预测归档上报:哪个因子在哪个方向上说了话,事后对不对。"""
        try:
            from ..feedback import push
            push("prediction", "crypto",
                 {"symbol": s.get("symbol"),
                  "verdict": self.strategy.verdict(s["score"]),
                  "prob_up": round(float(prob.get("up") or 0), 4),
                  "prob_down": round(float(prob.get("down") or 0), 4),
                  "strength": round(float(s.get("strength") or 0), 4),
                  "horizon_bars": int(horizon),
                  "factors": [{"fid": f.get("key"), "name": f.get("name"),
                               "contrib": round(float(f.get("contrib") or 0), 4)}
                              for f in (s.get("factors") or [])[:6]]},
                 event_id=f"cq-prd-{pid}", strategy="multifactor",
                 channel=self.channel)
        except Exception:
            pass

    def _report_prediction_outcome(self, pid: int, ret: float, rv: dict) -> None:
        if not (rv or {}).get("ok"):
            return
        try:
            from ..feedback import push
            push("prediction_outcome", "crypto",
                 {"ret": round(float(ret), 6), "actual": rv.get("actual"),
                  "correct": bool(rv.get("correct"))},
                 event_id=f"cq-prdo-{pid}", ref=f"cq-prd-{pid}",
                 strategy="multifactor", channel=self.channel)
        except Exception:
            pass

    # ------------------------------------------------------------ 行情
    def _eligible(self) -> set[str] | None:
        """实盘时返回「OKX 有 USDT 本位永续」的币集合;模拟盘返回 None(不限制)。"""
        gw = self.sim
        if not hasattr(gw, "supports"):
            return None
        try:
            specs = gw.specs()
        except Exception:  # noqa: BLE001
            return None
        out = set()
        for inst in specs:
            if inst.endswith("-USDT-SWAP"):
                out.add(inst[:-10] + "USDT")
        return out or None

    def _pool(self) -> list[str]:
        """本轮候选币。universe=True 时按全市场流动性动态选,否则读配置的固定池。"""
        held = [p["symbol"] for p in self.sim.positions()]
        try:
            pool, self._uni_info = universe.select_cached(
                self.cfg, held=held, eligible=self._eligible())
        except Exception as e:  # noqa: BLE001
            self._uni_info = {"source": "error", "error": str(e)[:120]}
            pool = [str(s).upper() for s in (self.cfg.get("pool") or DEFAULT_POOL)]
            pool = [s for s in pool if s.endswith("USDT")]
            for s in held:
                if s not in pool:
                    pool.append(s)
        return pool

    def _bars(self, pool: list[str]) -> dict[str, list[dict]]:
        """拉 K 线 + ATR 波动率过滤。池子大了就并发。

        feed.klines 自带 30 秒缓存,并发量控制在 6 以内,
        配上 feed 里的权重限流(600/分钟),60 个币约 8-12 秒。

        这里顺带做掉最后一道选币过滤:ATR/价格 太小说明是稳定币或股票代币
        (Binance 的 RLUSD / NVDAB 这类挂着 USDT 但其实不动),太大说明是垃圾币。
        按结构判,不靠名字黑名单,新上线的品种也能自动挡住。
        """
        bar = str(self.cfg.get("bar") or "1h")
        out: dict[str, list[dict]] = {}
        if not pool:
            return out

        uni = getattr(self, "_uni_info", None) or {}
        from .universe import DEFAULTS as _UD
        min_atr = float(self.cfg.get("universe_min_atr_pct") or _UD["universe_min_atr_pct"])
        max_atr = float(self.cfg.get("universe_max_atr_pct") or _UD["universe_max_atr_pct"])
        dropped = 0

        def one(sym: str):
            try:
                b = feed.klines(sym, bar, 200)
                return sym, b if (b and len(b) >= 61) else None
            except Exception:  # noqa: BLE001
                return sym, None

        def take(sym: str, b) -> None:
            nonlocal dropped
            if not b:
                return
            # BTC 是 regime 锚,哪怕波动小也必须留
            if sym == "BTCUSDT":
                out[sym] = b
                return
            ap = atr_pct(b)
            if ap and (ap < min_atr or ap > max_atr):
                dropped += 1
                return
            out[sym] = b

        # 小池子串行更快(省线程开销),大池子并发
        if len(pool) <= 8:
            for sym in pool:
                s, b = one(sym)
                take(s, b)
        else:
            from concurrent.futures import ThreadPoolExecutor
            workers = min(6, max(2, len(pool) // 10))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for s, b in ex.map(one, pool):
                    take(s, b)

        if dropped and isinstance(uni, dict):
            uni["atr_dropped"] = dropped
            uni["after_atr"] = len(out)
        return out

    def _books(self, pool: list[str]) -> tuple[dict[str, dict], list[str]]:
        """行情快照。秒级模式(interval_s<15)并发拉单币 ticker(缓存 1s),
        否则一次拉全市场(1.9MB,缓存 15s)。

        为什么分两条路:全市场接口 15 秒才更新一次,秒级模式下等于价格卡住;
        单币接口 1 秒一刷,13 个币并发拉一轮约 1 秒,权重 26/轮,5 秒一轮
        也才 312/分钟,在 600 的保守限速内。
        """
        errs: list[str] = []
        fast = float(self.cfg.get("interval_s") or 60) < 15
        if fast:
            from concurrent.futures import ThreadPoolExecutor

            def one(sym: str):
                try:
                    return sym, feed.ticker(sym)
                except Exception:
                    return sym, {}

            out: dict[str, dict] = {}
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(pool)))) as ex:
                for sym, b in ex.map(one, pool):
                    if b:
                        out[sym] = b
            return out, errs

        books: dict[str, dict] = {}
        try:
            all_t = feed.tickers()
            for sym in pool:
                if sym in all_t:
                    books[sym] = all_t[sym]
        except Exception as e:  # noqa: BLE001
            errs.append(f"全市场行情失败:{e}"[:200])
        for sym in pool:
            if sym not in books:
                try:
                    books[sym] = feed.ticker(sym)
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{sym} 行情失败:{e}"[:160])
        return books, errs

    # ------------------------------------------------------------ 主流程
    def run_once(self, force: bool = False) -> dict:
        t0 = time.time()
        # 界面/另一进程重置过账户:内存里的现金和持仓要先对齐
        rt = self.st.get(f"reset_at:{self.account}")
        if rt and rt != self._seen_reset:
            self._seen_reset = rt
            try:
                self.sim.reload()
                self.params = self.tuner.current()
            except Exception:
                pass
        pool = self._pool()
        result = {"ts": time.time(), "account": self.account, "pool": pool,
                  "universe": getattr(self, "_uni_info", {}),
                  "orders": [], "errors": [], "signals": [], "learned": {},
                  "skipped": False}

        # 1) 行情一次拉齐(秒级模式并发单币,否则全市场缓存)
        books, berrs = self._books(pool)
        result["errors"] += berrs
        prices = {s: float(b.get("price") or 0) for s, b in books.items() if b.get("price")}
        if prices:
            self.sim.set_mark(prices)
            self.sim.update_peaks(prices)     # 追踪止损要持仓最高价

        # 2) 挂单撮合
        try:
            filled = self.sim.check_pending(books)
            if filled:
                result["orders"] += filled
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"挂单撮合失败:{e}"[:160])

        # 2.5) 强平:杠杆仓维持保证金不足就全平,先于任何开仓判断
        try:
            liq = self.sim.check_liquidation(books)
            if liq:
                result["orders"] += liq
                result["liquidated"] = True
                result["errors"].append(
                    f"强制平仓 {len(liq)} 笔:维持保证金率 "
                    f"{self.sim.margin_ratio():.2%} 低于 {self.sim.maintenance_margin:.2%}")
                self.risk.on_closed(-1.0)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"强平检查失败:{e}"[:160])

        # 3) 打分
        bars = self._bars(pool)
        if not bars:
            result["errors"].append("没有可用的 K 线,跳过本轮")
            result["skipped"] = True
            result["elapsed"] = round(time.time() - t0, 2)
            return result
        scores = self.strategy.analyze(bars)
        result["signals"] = [{"symbol": s["symbol"], "score": s["score"],
                              "strength": s["strength"], "price": s["price"],
                              "atr_pct": s["atr_pct"]} for s in scores]

        # 4) 离场:硬止损 → ATR 止损 → 追踪止盈 → 固定止盈(先到先走)
        #    顺序是按「保护本金优先」排的,追踪放在固定止盈前面,
        #    否则冲到 +15% 就直接平了,吃不到后面的趋势
        pos_map = {p["symbol"]: p for p in self.sim.positions()}
        bar_sec = feed.interval_seconds(str(self.cfg.get("bar") or "1h"))
        for sym, p in list(pos_map.items()):
            px = prices.get(sym) or p.get("price") or 0
            if not px:
                continue
            cost = float(p.get("cost") or 0)
            if cost <= 0:
                continue
            d = int(p.get("dir") or 1)
            ret = d * (px / cost - 1)
            peak = float(p.get("peak") or 0) or px
            atr = 0.0
            if sym in bars:
                try:
                    from .strategy import atr_pct as _atr
                    atr = _atr(bars[sym])
                except Exception:
                    atr = 0.0
            reason = ""
            sl = float(self.params.get("stop_loss") or 0.05)
            atr_mult = float(self.params.get("atr_mult") or 2.5)
            tp = float(self.params.get("take_profit") or 0.15)
            act = float(self.params.get("trailing_activate") or 0.05)
            gap = float(self.params.get("trailing_gap") or 0.04)
            # 滚仓模式:目标很小,必须用「扣掉平仓费」的净收益判断,
            # 否则看着赚 0.4% 实际被双边手续费吃成负的
            fee_rate = float(self.cfg.get("fee_rate") or 0.001)
            net_ret = d * (px * (1 - fee_rate) / cost - 1)
            if self.cfg.get("scalp"):
                take = float(self.params.get("scalp_take")
                             or self.cfg.get("scalp_take") or 0.004)
                stop = float(self.params.get("scalp_stop")
                             or self.cfg.get("scalp_stop") or 0.006)
                if net_ret >= take:
                    reason = f"滚仓止盈 净{net_ret:+.2%}"
                elif net_ret <= -stop:
                    reason = f"滚仓止损 净{net_ret:+.2%}"
            if not reason and ret <= -sl:
                reason = f"止损 {ret:+.2%}"
            elif not reason and atr > 0 and ret <= -atr_mult * atr:
                reason = f"ATR止损 {ret:+.2%}({atr_mult:.1f}×ATR)"
            elif not reason and d > 0 and peak / cost - 1 >= act \
                    and px <= peak * (1 - gap):
                reason = f"追踪止盈 峰值{peak:.6g} 回落{(px / peak - 1):+.2%}"
            elif not reason and d < 0 and 1 - peak / cost >= act \
                    and px >= peak * (1 + gap):
                reason = f"追踪止盈 谷底{peak:.6g} 反弹{(px / peak - 1):+.2%}"
            elif not reason and ret >= tp:
                reason = f"止盈 {ret:+.2%}"
            if reason:
                qty = feed.valid_qty(sym, float(p["qty"]))
                if qty > 0:
                    side = "sell" if d > 0 else "buy"   # 平多卖,平空买
                    try:
                        o = self.sim.place_order(sym, side, qty, px, "market",
                                                 strategy="multifactor",
                                                 signal=None, remark=reason,
                                                 book=books.get(sym))
                        result["orders"].append(o)
                        if o.get("status") == "filled":
                            fill = float(o["filled_price"])
                            did = self.dlog.record(sym, side, qty, fill,
                                                   strength=abs(ret), market=reason,
                                                   params=self.params, note=reason)
                            self._report_decision(did, sym, side, qty, fill,
                                                  abs(ret), self.params, reason)
                            self.risk.on_closed(ret)
                    except Exception as e:  # noqa: BLE001
                        result["errors"].append(f"{sym} {reason} 平仓失败:{e}"[:160])

        # 5) 信号调仓:先过风控闸 + 大盘过滤,再决定买谁
        acct = self.sim.account_info()
        equity = float(acct.get("equity") or 0)
        self.risk.on_equity(equity)
        gate = self.risk.can_open(equity)
        regime = btc_regime(bars.get("BTCUSDT") or [],
                           strict=bool(self.cfg.get("strict_regime")))
        br = breadth(scores)
        result["regime"] = regime
        result["breadth"] = round(br, 3)
        result["gate"] = {"ok": gate["ok"], "scale": gate["scale"],
                          "reason": gate["reason"]}

        pct = float(self.params.get("per_position_pct") or 0.20)
        risk_per = float(self.params.get("risk_per_trade") or 0.01)
        max_pos = int(self.cfg.get("max_positions") or 6)
        # 秒级模式用 cooldown_seconds;没配就退回按 K 线根数
        cd_sec = float(self.cfg.get("cooldown_seconds") or 0)
        cooldown_sec = cd_sec if cd_sec > 0 else float(self.cfg.get("cooldown_bars") or 3) * bar_sec
        lev = max(1.0, float(self.cfg.get("leverage") or 1.0))
        fee_rate = float(self.cfg.get("fee_rate") or 0.001)
        slip = float(self.cfg.get("slippage_bps") or 2.0) / 10000.0
        round_trip = 2 * fee_rate + 2 * slip      # 一进一出要付的成本
        min_edge = float(self.cfg.get("min_edge") or 0.0)
        buy, sell = self.strategy.targets(scores)
        allow_short = bool(self.cfg.get("allow_short", True))
        # 只在 BTC 明确下跌(60 根跌超 5%)时做空。回测:放宽到「盘面弱就空」
        # 反而把收益从 +9.5% 拉到 +5.1%(被反弹轧空),收紧后 +13.8%/sharpe 1.24
        short_ok = allow_short and float(regime.get("mom60") or 0) < -0.05
        room = max(0, max_pos - len(self.sim._pos))

        def _cooled(sym: str) -> bool:
            row = self.st.conn.execute(
                "SELECT MAX(ts) FROM cq_decisions WHERE account=? AND symbol=? "
                "AND action IN ('buy','sell')", (self.account, sym)).fetchone()
            return bool(row and row[0] and time.time() - float(row[0]) < cooldown_sec)

        def _open(sym: str, side: str, sc: dict, tag: str):
            """开仓:手续费闸 → 波动率自适应仓位 → 名义 = 保证金 × 杠杆。"""
            atr = float(sc.get("atr_pct") or 0.0)
            # 半根 ATR 的预期波动还不够付一进一出,这种机会开了就是给交易所打工
            if atr > 0 and atr * 0.5 < round_trip + min_edge:
                return None
            vol_pct = (risk_per / atr) if atr > 0.001 else pct
            target_pct = min(pct, vol_pct) * float(gate["scale"])
            # 信号强度系数: 和实盘动态框架一致, 分数越强给越多
            sc_abs = abs(float(sc.get("score") or 0))
            if sc_abs >= 0.90:
                conv = 1.0
            elif sc_abs >= 0.75:
                conv = 0.9
            elif sc_abs >= 0.50:
                conv = 0.7
            else:
                conv = 0.5
            target_pct *= conv
            # 杠杆按 ATR 反算: 止损(15% 保证金)对应的价格空间 >= 1.5 倍 ATR
            if atr > 0.001:
                lev_eff = max(1.0, min(10.0, 0.15 / (1.5 * atr)))
            else:
                lev_eff = float(lev)
            notional = min(equity * target_pct * lev_eff,
                           self.sim.cash * lev_eff * 0.95)
            px = float(sc["price"])
            if notional < 10 or px <= 0:
                return None
            qty = feed.valid_qty(sym, notional / px)
            if qty <= 0:
                return None
            return self.sim.place_order(sym, side, qty, px, "market",
                                        strategy="multifactor", signal=sc["score"],
                                        remark=f"{tag} {sc['score']:+.2f}",
                                        book=books.get(sym))

        # 卖出信号:持多就平,空仓且盘面弱就开空
        for s in sell:
            sym = s["symbol"]
            p = self.sim._pos.get(sym)
            if p and int(p.get("dir") or 1) > 0:
                qty = feed.valid_qty(sym, float(p["qty"]))
                if qty <= 0:
                    continue
                try:
                    o = self.sim.place_order(sym, "sell", qty, s["price"], "market",
                                             strategy="multifactor", signal=s["score"],
                                             remark=f"信号转空 {s['score']:+.2f}",
                                             book=books.get(sym))
                    result["orders"].append(o)
                    if o.get("status") == "filled" and float(p["cost"]) > 0:
                        fill = float(o["filled_price"])
                        did = self.dlog.record(sym, "sell", qty, fill,
                                               strength=s["strength"],
                                               market=f"score={s['score']}",
                                               params=self.params, note="信号卖出")
                        self._report_decision(did, sym, "sell", qty, fill,
                                              s["strength"], self.params, "信号卖出")
                        self.risk.on_closed(fill / float(p["cost"]) - 1)
                except Exception as e:  # noqa: BLE001
                    result["errors"].append(f"{sym} 卖出失败:{e}"[:160])
            elif not p and short_ok and room > 0 and not _cooled(sym):
                try:
                    o = _open(sym, "sell", s, "开空")
                    if o and o.get("status") == "filled":
                        room -= 1
                        self.risk.on_open()
                        did = self.dlog.record(sym, "sell", float(o["filled_qty"]),
                                               float(o["filled_price"]),
                                               strength=s["strength"],
                                               market=f"score={s['score']}",
                                               params=self.params, note="信号开空")
                        self._report_decision(did, sym, "sell", float(o["filled_qty"]),
                                              float(o["filled_price"]), s["strength"],
                                              self.params, "信号开空")
                        result["orders"].append(o)
                except Exception as e:  # noqa: BLE001
                    result["errors"].append(f"{sym} 开空失败:{e}"[:160])

        # 买入信号:持空就平,空仓就开多
        allow = gate["ok"] and regime["ok"] and br >= 0.30 and room > 0
        if not allow and buy:
            result["skip_reason"] = (gate["reason"] or regime["reason"]
                                     or f"市场宽度 {br:.0%} 偏弱")
        for s in buy:
            sym = s["symbol"]
            p = self.sim._pos.get(sym)
            if p and int(p.get("dir") or 1) < 0:
                qty = feed.valid_qty(sym, float(p["qty"]))
                if qty <= 0:
                    continue
                try:
                    o = self.sim.place_order(sym, "buy", qty, s["price"], "market",
                                             strategy="multifactor", signal=s["score"],
                                             remark=f"信号转多 {s['score']:+.2f}",
                                             book=books.get(sym))
                    result["orders"].append(o)
                    if o.get("status") == "filled" and float(p["cost"]) > 0:
                        fill = float(o["filled_price"])
                        did = self.dlog.record(sym, "buy", qty, fill,
                                               strength=s["strength"],
                                               market=f"score={s['score']}",
                                               params=self.params, note="平空")
                        self._report_decision(did, sym, "buy", qty, fill,
                                              s["strength"], self.params, "平空")
                        self.risk.on_closed(1 - fill / float(p["cost"]))
                except Exception as e:  # noqa: BLE001
                    result["errors"].append(f"{sym} 平空失败:{e}"[:160])
                continue
            if not allow or p or room <= 0 or _cooled(sym):
                continue
            try:
                o = _open(sym, "buy", s, "信号买入")
                if o and o.get("status") == "filled":
                    room -= 1
                    self.risk.on_open()
                    did = self.dlog.record(sym, "buy", float(o["filled_qty"]),
                                           float(o["filled_price"]),
                                           strength=s["strength"],
                                           market=f"score={s['score']}",
                                           params=self.params, note="信号买入")
                    self._report_decision(did, sym, "buy", float(o["filled_qty"]),
                                          float(o["filled_price"]), s["strength"],
                                          self.params, "信号买入")
                    result["orders"].append(o)
            except Exception as e:  # noqa: BLE001
                result["errors"].append(f"{sym} 买入失败:{e}"[:160])

        # 6) 预测留档:同一 bar_ts 只记一次
        horizon = max(2, int(24 * 3600 / bar_sec))
        for s in scores:
            bt = float(bars[s["symbol"]][-1]["t"]) / 1000.0
            exists = self.st.conn.execute(
                "SELECT 1 FROM cq_predictions WHERE account=? AND symbol=? AND bar_ts=? LIMIT 1",
                (self.account, s["symbol"], bt)).fetchone()
            if exists:
                continue
            prob = self.strategy.prob(s["score"])
            try:
                pid = self.plog.record(s["symbol"], prob, self.strategy.verdict(s["score"]),
                                       s["strength"], s["factors"], s["price"], horizon, bt)
                self._report_prediction(pid, s, prob, horizon)
            except Exception:
                pass

        # 7) 回填:决策收益 + 预测对错
        t_backfill = time.time()
        try:
            result["learned"]["decisions"] = self.dlog.backfill(prices)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"决策回填失败:{e}"[:160])
        try:
            self._report_new_outcomes(t_backfill)
        except Exception:
            pass
        try:
            result["learned"]["predictions"] = self._review_predictions(prices, bar_sec)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"预测回填失败:{e}"[:160])

        # 8) 每 6 轮学一次参数(加密一天 24 轮,别每轮都动)
        self._round += 1
        self.st.set(f"round:{self.account}", self._round)
        if bool(self.cfg.get("learn", True)) and self._round % 6 == 0:
            try:
                tuned = self.tuner.tune()
                result["learned"]["tune"] = {"changed": tuned.get("changed"),
                                             "reason": tuned.get("reason")}
                if tuned.get("changed"):
                    self.params = tuned["params"]
                    self.strategy.threshold = float(self.params.get("threshold") or 0.55)
                    self._report_tune(tuned)
            except Exception as e:  # noqa: BLE001
                result["errors"].append(f"调参失败:{e}"[:160])
            # 因子权重:每 18 轮(约 3 天)看一次,样本够了才动
            if self._round % 18 == 0:
                try:
                    rep = self.plog.factor_edge_report()
                    fw = self.ftuner.tune(rep)
                    result["learned"]["factors"] = {"changed": fw.get("changed"),
                                                     "reason": fw.get("reason")}
                    if fw.get("changed"):
                        self.strategy.set_weights(fw["weights"])
                except Exception as e:  # noqa: BLE001
                    result["errors"].append(f"因子调权失败:{e}"[:160])

        self.sim.sync_equity()
        result["account"] = self.sim.account_info()
        result["positions"] = self.sim.positions()
        result["elapsed"] = round(time.time() - t0, 2)
        self.st.set(f"last_run:{self.account}",
                    {"ts": time.time(), "elapsed": result["elapsed"],
                     "orders": len(result["orders"]), "errors": result["errors"][:3]})
        # 界面只读这一份,零阻塞(不碰网络、不锁撮合)
        try:
            self.st.set(f"snapshot:{self.account}", self.snapshot(result["signals"]))
        except Exception:
            pass
        return result

    # ------------------------------------------------------------ 预测回填
    def _review_predictions(self, prices: dict[str, float], bar_sec: int) -> dict:
        now = time.time()
        done = 0
        for p in self.plog.due(300):
            due_at = float(p["bar_ts"] or 0) + int(p["horizon"] or 0) * bar_sec
            if now < due_at:
                continue
            sym = str(p["symbol"])
            px = prices.get(sym)
            if not px:
                try:
                    px = feed.price(sym)
                except Exception:
                    continue
            ref = float(p["ref_price"] or 0)
            if ref <= 0:
                continue
            ret = float(px) / ref - 1
            thr = 0.002 + float(p["strength"] or 0) * 0.01
            rv = self.plog.review(int(p["id"]), ret, thr)
            self._report_prediction_outcome(int(p["id"]), ret, rv)
            done += 1
        return {"reviewed": done}

    # ------------------------------------------------------------ 查询
    def snapshot(self, signals: list[dict] | None = None) -> dict:
        """界面一次拿全。"""
        return {
            "ts": time.time(),
            "account": self.sim.account_info(),
            "positions": self.sim.positions(),
            "orders": self.st.orders(self.account, 60),
            "pending": self.st.pending_orders(self.account),
            "equity": self.sim.st.equity_curve(self.account, 500),
            "signals": signals or [],
            "params": self.params,
            "decisions": self.dlog.stats(),
            "predictions": self.plog.stats(),
            "factors": self.plog.factor_report(),
            "versions": self.tuner.versions(6),
            "weights": {k: round(v, 4) for k, v in self.strategy.weights.items()},
            "wversions": self.ftuner.versions(6),
            "last_run": self.st.get(f"last_run:{self.account}"),
            "round": self._round,
            "risk": self.risk.status(self.sim.equity()),
            "liquidated_at": self.st.get(f"liquidated:{self.account}"),
            "metrics": metrics.summarize(
                self.st.equity_curve(self.account, 500),
                self.st.closed_decisions(self.account, 1000),
                self.st.total_fee(self.account)),
            "mode": str(self.cfg.get("mode") or "trend"),
        }
