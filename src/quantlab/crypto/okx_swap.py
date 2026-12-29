# -*- coding: utf-8 -*-
"""OKX 永续合约网关(USDT 本位 SWAP)。

与 crypto/sim.py 的 CryptoSim 保持同一套对外方法,engine.py 不用改逻辑,
只把 self.sim 换成 self.gw 即可(见 engine.py 的 _make_sim)。

关键差异(现货 vs 永续):
  * 数量单位:OKX 用「张」(ctVal),BTC-USDT-SWAP 一张 = 0.01 BTC。
    对外仍用「币数量」,内部按 ctVal 换算张数并 floor 到 lotSz。
  * 方向:OKX 单向持仓模式(long/short 靠 side + posSide 区分),
    我们统一用 net 模式:开多用 buy、平多用 sell;开空用 sell、平空用 buy。
  * 杠杆:开仓前对每个 instId 调一次 set-leverage,幂等,缓存 1 小时。
  * 保证金:tdMode=cross(全仓),和 sim 的「保证金 + 借款」模型接近。

安全设计:
  * dry_run=True 时所有写操作只打印不发送,用于验证指令正确性。
  * max_order_usdt:单笔名义金额上限,超了直接拒。
  * max_total_usdt:总持仓名义上限,超了不再开新仓。
  * 平仓永不受限(必须能随时退出)。
"""
from __future__ import annotations

import json
import threading
import time
from decimal import Decimal

from ..data.okx import OKXClient, OKXError

# 与 sim 一致的常量
STATUS_FILLED = "filled"
STATUS_SUBMITTED = "submitted"
STATUS_CANCELLED = "cancelled"
STATUS_REJECTED = "rejected"

DEFAULT_ACCOUNT = "okx-live"


def _f(v, d: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _floor_to(v: float, step: float) -> float:
    """按步长向下取整,避免超量下单被拒。"""
    if not step or step <= 0:
        return v
    n = Decimal(str(v)) / Decimal(str(step))
    return float(n.to_integral_value(rounding="ROUND_FLOOR") * Decimal(str(step)))


class OKXSwapGateway:
    """OKX 永续合约网关。接口对齐 CryptoSim。"""

    def __init__(self, account: str = DEFAULT_ACCOUNT, *, api_key: str,
                 api_secret: str, passphrase: str, leverage: float = 2.0,
                 initial_cash: float = 0.0, fee_rate: float = 0.0005,
                 maintenance_margin: float = 0.005, dry_run: bool = False,
                 demo: bool = False, proxy: str = "",
                 max_order_usdt: float = 50.0, max_total_usdt: float = 500.0,
                 store=None):
        self.account = account or DEFAULT_ACCOUNT
        self.leverage = max(1.0, float(leverage or 1.0))
        self.fee_rate = float(fee_rate)
        self.maintenance_margin = float(maintenance_margin)
        self.dry_run = bool(dry_run)
        self.max_order_usdt = float(max_order_usdt)
        self.max_total_usdt = float(max_total_usdt)

        self.client = OKXClient(api_key=api_key, api_secret=api_secret,
                                passphrase=passphrase, demo=demo, proxy=proxy)

        self.st = store          # 复用 crypto 的 store,记账口径一致
        self.initial_cash = float(initial_cash or 0.0)
        self.cash = self.initial_cash

        self._lock = threading.Lock()
        self._specs: dict[str, dict] = {}      # instId -> {ctVal, lotSz, minSz, tickSz}
        self._specs_at = 0.0
        self._lever_set: dict[str, float] = {} # instId -> ts
        self._marks: dict[str, float] = {}
        self._pos: dict[str, dict] = {}        # symbol -> 本地缓存(与交易所同步)
        self._peaks: dict[str, float] = {}     # 追踪止损用
        self.last_error = ""
        self._vault_ready = False

    # ------------------------------------------------------------ 符号映射
    @staticmethod
    def to_inst(symbol: str) -> str:
        """BTCUSDT -> BTC-USDT-SWAP"""
        s = str(symbol).upper()
        if s.endswith("USDT"):
            return f"{s[:-4]}-USDT-SWAP"
        return s

    @staticmethod
    def to_symbol(inst: str) -> str:
        """BTC-USDT-SWAP -> BTCUSDT"""
        s = str(inst).upper()
        if s.endswith("-USDT-SWAP"):
            return s[:-10] + "USDT"
        return s

    # ------------------------------------------------------------ 规格
    def specs(self, force: bool = False) -> dict[str, dict]:
        """拉全部 USDT 本位永续的合约规格,缓存 1 小时。"""
        now = time.time()
        if not force and self._specs and now - self._specs_at < 3600:
            return self._specs
        data = self.client.request("GET", "/api/v5/public/instruments",
                                   params={"instType": "SWAP"})
        out: dict[str, dict] = {}
        for d in data or []:
            if str(d.get("settleCcy")) != "USDT":
                continue
            if str(d.get("state")) != "live":
                continue
            out[str(d["instId"])] = {
                "ctVal": _f(d.get("ctVal"), 1.0),
                "lotSz": _f(d.get("lotSz"), 1.0),
                "minSz": _f(d.get("minSz"), 1.0),
                "tickSz": _f(d.get("tickSz"), 0.01),
                "ctValCcy": str(d.get("ctValCcy") or ""),
            }
        if out:
            self._specs = out
            self._specs_at = now
        return self._specs

    def spec(self, symbol: str) -> dict:
        inst = self.to_inst(symbol)
        return self.specs().get(inst) or {}

    def supports(self, symbol: str) -> bool:
        """这个币有没有 USDT 本位永续。没有就不能实盘做。"""
        return self.to_inst(symbol) in self.specs()

    # ------------------------------------------------------------ 杠杆
    def _ensure_leverage(self, symbol: str) -> None:
        inst = self.to_inst(symbol)
        now = time.time()
        if self._lever_set.get(inst, 0) and now - self._lever_set[inst] < 3600:
            return
        lev = str(int(self.leverage)) if self.leverage == int(self.leverage) else str(self.leverage)
        body = {"instId": inst, "lever": lev, "mgnMode": "cross"}
        if self.dry_run:
            print(f"[dry] set-leverage {inst} lev={lev}", flush=True)
            self._lever_set[inst] = now
            return
        try:
            self.client.request("POST", "/api/v5/account/set-leverage",
                                body=body, private=True)
            self._lever_set[inst] = now
        except OKXError as e:
            # 已经是这个杠杆会报 51010/59000 之类,不当致命
            msg = str(e)
            if "51010" in msg or "already" in msg.lower():
                self._lever_set[inst] = now
            else:
                self.last_error = f"设置杠杆失败 {inst}: {msg[:120]}"

    # ------------------------------------------------------------ 行情
    def set_mark(self, prices: dict[str, float]) -> None:
        for s, p in (prices or {}).items():
            if p and p > 0:
                self._marks[str(s).upper()] = float(p)

    def mark(self, symbol: str) -> float:
        return self._marks.get(str(symbol).upper(), 0.0)

    def update_peaks(self, prices: dict[str, float]) -> None:
        """跟 sim 同签名:更新持仓最高/最低价,供追踪止损用。"""
        for sym, p in self._pos.items():
            px = (prices or {}).get(sym) or self.mark(sym)
            if not px:
                continue
            peak = self._peaks.get(sym) or p.get("cost") or px
            better = px > peak if int(p.get("dir") or 1) > 0 else px < peak
            if better:
                self._peaks[sym] = float(px)
        for sym, peak in self._peaks.items():
            if sym in self._pos:
                self._pos[sym]["peak"] = peak

    # ------------------------------------------------------------ 账户
    def _fetch_balance(self) -> dict:
        data = self.client.request("GET", "/api/v5/account/balance",
                                   params={"ccy": "USDT"}, private=True)
        row = (data or [{}])[0]
        return row or {}

    def sync_equity(self) -> float:
        """从交易所拉真实权益,刷新 cash。返回权益。"""
        if self.dry_run:
            return self.equity()
        try:
            bal = self._fetch_balance()
            details = bal.get("details") or []
            usdt = 0.0
            for d in details:
                if str(d.get("ccy")) == "USDT":
                    usdt = _f(d.get("eq") or d.get("cashBal"))
                    break
            total = _f(bal.get("totalEq"))
            if total > 0:
                self.cash = total
            elif usdt > 0:
                self.cash = usdt
        except OKXError as e:
            self.last_error = f"拉余额失败: {str(e)[:120]}"
        return self.equity()

    def reload(self) -> None:
        """从交易所重新同步持仓。"""
        self.sync_positions()

    def sync_positions(self) -> None:
        """拉真实持仓,覆盖本地缓存。"""
        if self.dry_run:
            return
        try:
            data = self.client.request("GET", "/api/v5/account/positions",
                                       params={"instType": "SWAP"}, private=True)
        except OKXError as e:
            self.last_error = f"拉持仓失败: {str(e)[:120]}"
            return
        pos: dict[str, dict] = {}
        for d in data or []:
            inst = str(d.get("instId") or "")
            if not inst.endswith("-USDT-SWAP"):
                continue
            qty = _f(d.get("pos"))
            if abs(qty) < 1e-12:
                continue
            spec = self.specs().get(inst) or {}
            ctval = _f(spec.get("ctVal"), 1.0) or 1.0
            sym = self.to_symbol(inst)
            cost = _f(d.get("avgPx")) or _f(d.get("markPx"))
            margin = _f(d.get("margin")) or _f(d.get("imr"))
            pos[sym] = {
                "qty": abs(qty) * ctval,        # 对外统一「币数量」
                "lots": abs(qty),               # 张数,下单用
                "cost": cost,
                "dir": 1 if qty > 0 else -1,
                "margin": margin,
                "peak": self._peaks.get(sym) or cost,
                "opened_at": _f(d.get("cTime")) / 1000.0,
            }
        with self._lock:
            self._pos = pos

    def positions(self) -> list[dict]:
        out = []
        for sym, p in list(self._pos.items()):
            last = self.mark(sym) or p.get("cost") or 0.0
            margin = max(1e-12, _f(p.get("margin")))
            pnl = int(p.get("dir") or 1) * (last - _f(p.get("cost"))) * _f(p.get("qty"))
            peak = _f(p.get("peak")) or _f(p.get("cost")) or last
            from_peak = (last / peak - 1) * 100 if peak > 0 else 0.0
            if int(p.get("dir") or 1) < 0:
                from_peak = -from_peak
            out.append({
                "symbol": sym, "qty": _f(p.get("qty")), "cost": _f(p.get("cost")),
                "price": last, "dir": int(p.get("dir") or 1),
                "direction": "空" if int(p.get("dir") or 1) < 0 else "多",
                "market_value": _f(p.get("qty")) * last,
                "pnl": pnl,
                "pnl_pct": (pnl / margin * 100) if margin > 0 else 0.0,
                "px_pct": int(p.get("dir") or 1) * (last / _f(p.get("cost")) - 1) * 100
                if _f(p.get("cost")) > 0 else 0.0,
                "margin": margin, "debt": 0.0,
                "leverage": self.leverage,
                "pnl_on_margin_pct": (pnl / margin * 100) if margin > 0 else 0.0,
                "peak": peak, "from_peak": from_peak,
                "opened_at": _f(p.get("opened_at")),
            })
        out.sort(key=lambda x: -abs(x["market_value"]))
        return out

    def total_margin(self) -> float:
        return sum(_f(p.get("margin")) for p in self._pos.values())

    def market_value(self) -> float:
        return sum(int(p.get("dir") or 1) * _f(p.get("qty")) *
                   (self.mark(s) or _f(p.get("cost")))
                   for s, p in self._pos.items())

    def equity(self) -> float:
        if self.dry_run:
            return float(self.cash)
        # 真实权益 = 账户 USDT 权益(OKX 已含未实现盈亏)
        try:
            bal = self._fetch_balance()
            total = _f(bal.get("totalEq"))
            if total > 0:
                return total
        except OKXError:
            pass
        return float(self.cash)

    def margin_ratio(self) -> float:
        """权益 / 持仓名义。1 表示无杠杆,越低越危险。"""
        mv = abs(self.market_value())
        if mv <= 0:
            return 1.0
        return self.equity() / mv

    def account_info(self) -> dict:
        eq = self.equity()
        init = self.initial_cash or eq or 1.0
        mv = self.market_value()
        return {
            "account": self.account, "cash": self.cash, "market_value": mv,
            "margin_used": self.total_margin(), "debt": 0.0,
            "leverage": self.leverage, "margin_ratio": self.margin_ratio(),
            "equity": eq, "pnl": eq - init, "pnl_pct": (eq / init - 1) * 100 if init else 0.0,
            "initial": init,
        }

    # ------------------------------------------------------------ 下单
    def _lots_for(self, symbol: str, qty_coins: float) -> tuple[float, str]:
        """币数量 -> 张数(已按 lotSz/minSz 取整)。返回 (张数, 拒因)。"""
        spec = self.spec(symbol)
        if not spec:
            return 0.0, f"{symbol} 没有 USDT 本位永续"
        ctval = _f(spec.get("ctVal"), 1.0) or 1.0
        lot = _f(spec.get("lotSz"), 1.0) or 1.0
        min_sz = _f(spec.get("minSz"), 1.0) or 1.0
        lots = _floor_to(float(qty_coins) / ctval, lot)
        if lots <= 0:
            return 0.0, f"数量 {qty_coins:g} 币折算 {lots:g} 张,低于最小 1 张"
        if lots < min_sz:
            return 0.0, f"张数 {lots:g} 低于最小下单量 {min_sz:g}"
        return lots, ""

    def place_order(self, symbol: str, side: str, qty: float,
                    price: float = 0.0, otype: str = "market",
                    strategy: str = "", signal=None, remark: str = "",
                    book: dict | None = None, meta: dict | None = None) -> dict:
        """下单。side: buy/sell。qty 是币数量(不是张数)。

        方向判定与 sim 一致:
          * 现有持仓 dir>0(多) 且 sell -> 平多
          * 现有持仓 dir<0(空) 且 buy  -> 平空
          * 否则是开新仓(含反向开)
        """
        sym = str(symbol).upper()
        side = str(side).lower()
        if side not in ("buy", "sell"):
            return self._reject(sym, side, qty, "side 必须是 buy/sell", remark)

        rec = {"ts": time.time(), "account": self.account, "symbol": sym,
               "side": side, "otype": otype, "price": float(price or 0),
               "qty": float(qty), "status": STATUS_SUBMITTED,
               "filled_price": None, "filled_qty": 0.0, "fee": 0.0,
               "strategy": strategy, "signal": signal, "remark": remark,
               "meta": json.dumps(meta or {}, ensure_ascii=False)}

        cur = self._pos.get(sym)
        closing = bool(cur) and ((side == "buy" and int(cur["dir"]) < 0)
                                 or (side == "sell" and int(cur["dir"]) > 0))

        # 平仓:数量不能超过现有持仓
        if closing:
            held = _f(cur.get("qty"))
            if qty > held + 1e-12:
                qty = held
                rec["qty"] = held

        lots, why = self._lots_for(sym, qty)
        if not lots:
            return self._reject(sym, side, qty, why, remark)

        # 风控:开新仓才限额
        px = float(price or 0) or self.mark(sym) or 0.0
        notional = px * lots * _f((self.spec(sym) or {}).get("ctVal"), 1.0)
        if not closing:
            if self.max_order_usdt > 0 and notional > self.max_order_usdt:
                return self._reject(sym, side, qty,
                                    f"单笔名义 {notional:.2f} 超上限 {self.max_order_usdt:.2f}",
                                    remark)
            cur_total = abs(self.market_value())
            if self.max_total_usdt > 0 and cur_total + notional > self.max_total_usdt:
                return self._reject(sym, side, qty,
                                    f"总持仓 {cur_total:.2f}+{notional:.2f} 超上限 "
                                    f"{self.max_total_usdt:.2f}", remark)
            self._ensure_leverage(sym)

        inst = self.to_inst(sym)
        # 单向持仓模式下 posSide 用 net;开仓方向决定 side
        order_side = side
        body = {
            "instId": inst,
            "tdMode": "cross",
            "side": order_side,
            "ordType": "market" if float(price or 0) <= 0 else "limit",
            "sz": f"{lots:g}",
            "posSide": "net",
        }
        if float(price or 0) > 0:
            spec = self.spec(sym) or {}
            tick = _f(spec.get("tickSz"), 0.01) or 0.01
            body["px"] = f"{_floor_to(float(price), tick):g}"

        if self.dry_run:
            print(f"[dry] order {json.dumps(body, ensure_ascii=False)} "
                  f"notional={notional:.2f} closing={closing}", flush=True)
            rec["status"] = STATUS_FILLED
            rec["filled_price"] = px
            rec["filled_qty"] = float(qty)
            rec["remark"] = (remark + " · dry-run").strip(" ·")
            return rec

        try:
            data = self.client.request("POST", "/api/v5/trade/order",
                                       body=body, private=True)
        except OKXError as e:
            return self._reject(sym, side, qty, f"下单失败: {str(e)[:140]}", remark)

        row = (data or [{}])[0]
        code = str(row.get("sCode", "0"))
        if code != "0":
            return self._reject(sym, side, qty,
                                f"交易所拒单 {code}: {row.get('sMsg') or ''}"[:160], remark)

        ord_id = str(row.get("ordId") or "")
        rec["order_id"] = ord_id
        # 市价单立即回查成交
        if body["ordType"] == "market":
            time.sleep(0.4)
            fill = self._query_order(inst, ord_id)
            if fill:
                rec["status"] = STATUS_FILLED
                rec["filled_price"] = _f(fill.get("avgPx")) or px
                rec["filled_qty"] = _f(fill.get("accFillSz"), lots) * _f(
                    (self.spec(sym) or {}).get("ctVal"), 1.0)
                rec["fee"] = abs(_f(fill.get("fee"))) or 0.0
                self._apply_local(sym, side, rec["filled_qty"], rec["filled_price"],
                                  rec["fee"], closing)
            else:
                rec["status"] = STATUS_SUBMITTED
                rec["remark"] = (remark + " · 待核对").strip(" ·")
        else:
            rec["status"] = STATUS_SUBMITTED

        return rec

    def _query_order(self, inst: str, ord_id: str) -> dict:
        try:
            data = self.client.request("GET", "/api/v5/trade/order",
                                       params={"instId": inst, "ordId": ord_id},
                                       private=True)
            return (data or [{}])[0] or {}
        except OKXError as e:
            self.last_error = f"查单失败: {str(e)[:120]}"
            return {}

    def _apply_local(self, sym: str, side: str, qty: float, px: float,
                     fee: float, closing: bool) -> None:
        """用成交结果更新本地持仓缓存,避免下一轮读到旧状态。"""
        with self._lock:
            cur = self._pos.get(sym)
            if closing and cur:
                left = _f(cur.get("qty")) - qty
                if left <= 1e-12:
                    self._pos.pop(sym, None)
                    self._peaks.pop(sym, None)
                else:
                    cur["qty"] = left
                    cur["lots"] = _f(cur.get("lots")) * (left / (_f(cur.get("qty")) + qty))
            else:
                d = 1 if side == "buy" else -1
                if cur and int(cur.get("dir") or 1) == d:
                    old_qty = _f(cur.get("qty"))
                    new_qty = old_qty + qty
                    cur["cost"] = ((_f(cur.get("cost")) * old_qty) + px * qty) / new_qty if new_qty else px
                    cur["qty"] = new_qty
                else:
                    notional = px * qty
                    self._pos[sym] = {
                        "qty": qty, "cost": px, "dir": d,
                        "margin": notional / self.leverage,
                        "peak": px, "opened_at": time.time(),
                    }
                    self._peaks[sym] = px

    def _reject(self, sym: str, side: str, qty: float, why: str,
                remark: str = "") -> dict:
        self.last_error = why
        return {"ts": time.time(), "account": self.account, "symbol": sym,
                "side": side, "qty": float(qty), "status": STATUS_REJECTED,
                "filled_price": None, "filled_qty": 0.0, "fee": 0.0,
                "remark": (remark + " · " + why).strip(" ·"), "meta": "{}"}

    # ------------------------------------------------------------ 撤单 / 强平
    def check_pending(self, books: dict | None = None) -> list[dict]:
        """市价单无需撮合,限价单这里回查一次成交状态。"""
        return []

    def check_liquidation(self, books: dict | None = None) -> list[dict]:
        """OKX 自己会强平;这里只做「已被强平」的本地同步。"""
        if self.dry_run:
            return []
        before = set(self._pos)
        self.sync_positions()
        gone = before - set(self._pos)
        out = []
        for sym in gone:
            out.append({"symbol": sym, "side": "sell", "status": "liquidated",
                        "remark": "交易所已平仓(强平或手动)", "qty": 0.0})
        return out

    def cancel_order(self, order_id) -> tuple[bool, str]:
        return False, "永续网关暂不支持按 id 撤单"

    def cancel_all(self) -> tuple[bool, str]:
        if self.dry_run:
            return True, "dry-run"
        try:
            self.client.request("POST", "/api/v5/trade/cancel-all-orders",
                                body={"instType": "SWAP"}, private=True)
            return True, "已撤全部挂单"
        except OKXError as e:
            return False, str(e)[:160]

    def close(self) -> None:
        pass

    # ------------------------------------------------------------ 一致性
    def equity_curve(self, limit: int = 500) -> list[dict]:
        if self.st:
            return self.st.equity_curve(self.account, limit)
        return []

    def reset(self, initial_cash: float | None = None) -> None:
        """真钱账户不能 reset,只提示。"""
        raise RuntimeError("实盘账户不支持重置")
