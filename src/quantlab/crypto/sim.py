# -*- coding: utf-8 -*-
"""本地撮合引擎:零网络往返,订单在内存里立刻成交并落库。

为什么不用交易所模拟盘:
  * 用户要的是「最快」——交易所模拟盘每个请求都是一次公网往返,这里是纯内存
  * 策略学习需要**确定性**:成交价、滑点、手续费全由本地参数决定,换台机器跑
    同样的 K 线得到同样的账,不会因为交易所 demo 环境抖一下就对不上
  * 不依赖交易所网络,行情断了也能按最后一根收盘价结算

撮合规则(与币安现货直觉一致):
  * 市价买:按 ask + slippage 成交;市价卖:按 bid - slippage
  * 限价买:price >= ask 立即成交,否则挂单;限价卖:price <= bid 立即成交
  * 手续费按成交额 taker 费率扣,买入计入成本、卖出从现金扣
  * T+0,加密无 T+1;不做空(现货只做多)
"""
from __future__ import annotations

import time

from .store import store

STATUS_FILLED = "filled"
STATUS_SUBMITTED = "submitted"
STATUS_CANCELLED = "cancelled"
STATUS_REJECTED = "rejected"

DEFAULT_ACCOUNT = "crypto"


class CryptoSim:
    def __init__(self, account: str = DEFAULT_ACCOUNT, initial_cash: float = 100000.0,
                 fee_rate: float = 0.001, slippage_bps: float = 2.0,
                 maker_fee_rate: float = 0.0008, config=None,
                 leverage: float = 1.0, maintenance_margin: float = 0.005):
        self.st = store()
        self.account = account or DEFAULT_ACCOUNT
        self.initial_cash = float(initial_cash)
        self.fee_rate = float(fee_rate)
        self.maker_fee = float(maker_fee_rate)
        self.slippage = float(slippage_bps) / 10000.0
        # 杠杆:1.0 = 现货全款(与老账完全一致);>1 时只占用 1/leverage 的保证金,
        # 其余记成借入资金 debt。全仓模式,debt 按持仓比例分摊偿还。
        self.leverage = max(1.0, float(leverage or 1.0))
        # 维持保证金率:权益/持仓市值 跌破它就是爆仓,币安 BTC 档 0.4%,这里留点余量
        self.maintenance_margin = max(0.0, float(maintenance_margin or 0.005))
        self.st.ensure_account(self.account, self.initial_cash)
        info = self.st.account_info(self.account)
        self.initial_cash = float(info.get("initial_cash") or self.initial_cash)
        self.cash = float(self.st.get(f"cash:{self.account}", self.initial_cash))
        # debt 是老口径(借入资金)的遗留字段,新模型用每仓 margin 记账,恒为 0
        self.debt = 0.0
        self._pos: dict[str, dict] = {}
        self._last: dict[str, float] = {}
        self._load()

    # ------------------------------------------------------------ 持久化
    def _load(self) -> None:
        self._pos = {}
        for r in self.st.positions(self.account):
            qty = float(r["qty"])
            cost = float(r["cost"])
            margin = float(r.get("margin") or 0) or qty * cost
            self._pos[r["symbol"]] = {"qty": qty, "cost": cost,
                                      "dir": int(r.get("dir") or 1),
                                      "margin": margin,
                                      "peak": float(r.get("peak") or 0),
                                      "opened_at": float(r.get("opened_at") or 0)}

    def _save_cash(self) -> None:
        self.st.set(f"cash:{self.account}", round(self.cash, 8))

    # ------------------------------------------------------------ 成交记账
    # 模型:每仓占用 margin(保证金),权益 = 现金 + Σ(保证金 + 浮动盈亏)。
    # 多头 pnl = (现价-成本)×数量,空头 pnl = (成本-现价)×数量。
    # 开仓只扣保证金 + 手续费,平仓退回保证金 + 结算盈亏。
    # leverage=1 时 margin 就是全额,与老现货口径逐分钱一致。
    def _apply_open(self, sym: str, direction: int, qty: float,
                    fill: float, fee: float) -> None:
        notional = fill * qty
        margin = notional / self.leverage
        self.cash -= margin + fee
        p = self._pos.get(sym)
        if p and p["dir"] == direction:
            tot = p["cost"] * p["qty"] + fill * qty
            p["qty"] += qty
            p["cost"] = tot / p["qty"]
            p["margin"] += margin
            p["peak"] = max(float(p.get("peak") or 0), fill)
        else:
            self._pos[sym] = {"qty": qty, "cost": fill, "dir": int(direction),
                              "margin": margin, "peak": fill,
                              "opened_at": time.time()}
        self._persist(sym)

    def _apply_close(self, sym: str, qty: float, fill: float,
                     fee: float) -> float | None:
        """平仓:退回对应保证金 + 结算盈亏 - 手续费。返回这笔的盈亏。"""
        p = self._pos.get(sym)
        if not p or p["qty"] + 1e-12 < qty:
            return None
        before = p["qty"]
        margin_part = p["margin"] * (qty / before)
        pnl = p["dir"] * (fill - p["cost"]) * qty
        self.cash += margin_part + pnl - fee
        p["qty"] -= qty
        p["margin"] -= margin_part
        if p["qty"] <= 1e-9:
            self._pos.pop(sym, None)
        self._persist(sym)
        return pnl

    def _persist(self, symbol: str) -> None:
        p = self._pos.get(symbol)
        if not p or p["qty"] <= 0:
            self.st.upsert_position(self.account, symbol, 0, 0)
            return
        self.st.upsert_position(self.account, symbol, p["qty"], p["cost"],
                                p.get("opened_at") or None, p.get("peak") or 0,
                                dir=int(p.get("dir") or 1),
                                margin=float(p.get("margin") or 0))

    def _snapshot(self) -> None:
        try:
            self.st.add_equity(self.account, time.time(), self.equity(), self.cash)
        except Exception:
            pass

    # ------------------------------------------------------------ 行情注入
    def set_mark(self, prices: dict[str, float]) -> None:
        """更新标记价。撮合和估值都读这里,不单独发请求。"""
        for sym, px in prices.items():
            try:
                px = float(px)
            except (TypeError, ValueError):
                continue
            if px > 0:
                self._last[str(sym).upper()] = px

    def mark(self, symbol: str) -> float:
        return self._last.get(symbol.upper(), 0.0)

    def _exec_price(self, symbol: str, side: str, ref: float,
                    book: dict | None = None) -> float:
        """成交价:优先用盘口,没有盘口用标记价,再叠滑点。"""
        sym = symbol.upper()
        bid = ask = 0.0
        if book:
            bid = float(book.get("bid") or 0)
            ask = float(book.get("ask") or 0)
        if side == "buy":
            base = ask or ref or self.mark(sym)
            return base * (1 + self.slippage)
        base = bid or ref or self.mark(sym)
        return base * (1 - self.slippage)

    # ------------------------------------------------------------ 下单
    def place_order(self, symbol: str, side: str, qty: float, price: float = 0.0,
                    otype: str = "market", strategy: str = "", signal: float | None = None,
                    remark: str = "", meta: dict | None = None,
                    book: dict | None = None) -> dict:
        sym = symbol.upper()
        side = side.lower()
        qty = float(qty)
        price = float(price or 0)
        if qty <= 0:
            return self._reject(sym, side, qty, price, otype, "数量必须大于 0",
                                strategy, signal)
        rec = {"ts": time.time(), "account": self.account, "symbol": sym, "side": side,
               "otype": otype, "price": price, "qty": qty, "status": STATUS_SUBMITTED,
               "filled_price": None, "filled_qty": 0.0, "fee": 0.0,
               "strategy": strategy, "signal": signal, "remark": remark,
               "meta": __import__("json").dumps(meta or {}, ensure_ascii=False)}

        if otype == "limit" and price > 0:
            ref = self.mark(sym) or price
            ask = float((book or {}).get("ask") or ref)
            bid = float((book or {}).get("bid") or ref)
            hit = (side == "buy" and price >= ask) or (side == "sell" and price <= bid)
            if not hit:
                # 挂单:先占住资金/持仓,等 check_pending 撮合
                ok, why = self._reserve(side, sym, qty, price)
                if not ok:
                    return self._reject(sym, side, qty, price, otype, why, strategy, signal)
                oid = self.st.insert_order(rec)
                rec["id"] = oid
                rec["status"] = STATUS_SUBMITTED
                rec["remark"] = (remark + " · 挂单").strip(" ·")
                self.st.update_order(oid, remark=rec["remark"])
                return rec
            otype = "market"

        # 市价立即成交
        fill = self._exec_price(sym, side, price, book)
        amount = fill * qty
        fee = amount * self.fee_rate
        p = self._pos.get(sym)
        # 方向判断:买 = 平空或开多;卖 = 平多或开空
        closing = bool(p) and ((side == "buy" and p["dir"] < 0)
                               or (side == "sell" and p["dir"] > 0))
        if closing:
            if p["qty"] + 1e-12 < qty:
                return self._reject(sym, side, qty, price, otype,
                                    f"持仓不足(持有 {p['qty']:.8f})", strategy, signal)
            self._apply_close(sym, qty, fill, fee)
        else:
            need = amount / self.leverage + fee
            if need > self.cash + 1e-9:
                return self._reject(sym, side, qty, price, otype,
                                    f"可用保证金不足(需 {need:.2f},可用 {self.cash:.2f})",
                                    strategy, signal)
            self._apply_open(sym, 1 if side == "buy" else -1, qty, fill, fee)
        self._save_cash()
        rec.update(status=STATUS_FILLED, filled_price=round(fill, 10),
                   filled_qty=qty, fee=round(fee, 10))
        oid = self.st.insert_order(rec)
        rec["id"] = oid
        self._snapshot()
        return rec

    def _reserve(self, side: str, sym: str, qty: float, price: float) -> tuple[bool, str]:
        """挂单校验(不做真实冻结,撮合时再核一次)。"""
        p = self._pos.get(sym)
        closing = bool(p) and ((side == "buy" and p["dir"] < 0)
                               or (side == "sell" and p["dir"] > 0))
        if closing:
            if p["qty"] + 1e-12 < qty:
                return False, "持仓不足"
            return True, ""
        need = price * qty * (1.0 / self.leverage + self.fee_rate)
        if need > self.cash + 1e-9:
            return False, f"可用保证金不足(需 {need:.2f},可用 {self.cash:.2f})"
        return True, ""

    def _reject(self, sym: str, side: str, qty: float, price: float, otype: str,
                why: str, strategy: str, signal: float | None) -> dict:
        rec = {"ts": time.time(), "account": self.account, "symbol": sym, "side": side,
               "otype": otype, "price": price, "qty": qty, "status": STATUS_REJECTED,
               "filled_price": None, "filled_qty": 0.0, "fee": 0.0,
               "strategy": strategy, "signal": signal, "remark": why, "meta": "{}"}
        rec["id"] = self.st.insert_order(rec)
        return rec

    # ------------------------------------------------------------ 挂单撮合
    def check_pending(self, books: dict[str, dict] | None = None) -> list[dict]:
        """用最新盘口尝试成交挂单。返回本次成交的订单。"""
        books = books or {}
        filled = []
        for row in self.st.pending_orders(self.account):
            sym = str(row["symbol"]).upper()
            side = str(row["side"])
            price = float(row["price"])
            qty = float(row["qty"])
            book = books.get(sym) or {}
            ref = self._last.get(sym) or price
            ask = float(book.get("ask") or ref)
            bid = float(book.get("bid") or ref)
            if side == "buy" and price < ask:
                continue
            if side == "sell" and price > bid:
                continue
            fill = price  # 限价单按挂单价成交
            amount = fill * qty
            fee = amount * self.maker_fee
            p = self._pos.get(sym)
            closing = bool(p) and ((side == "buy" and p["dir"] < 0)
                                   or (side == "sell" and p["dir"] > 0))
            if closing:
                if self._apply_close(sym, qty, fill, fee) is None:
                    continue
            else:
                need = amount / self.leverage + fee
                if need > self.cash + 1e-9:
                    continue
                self._apply_open(sym, 1 if side == "buy" else -1, qty, fill, fee)
            self.st.update_order(int(row["id"]), status=STATUS_FILLED,
                                 filled_price=round(fill, 10), filled_qty=qty,
                                 fee=round(fee, 10),
                                 remark=(row.get("remark") or "").replace(" · 挂单", " · 已成交"))
            filled.append(dict(row, status=STATUS_FILLED, filled_price=fill,
                               filled_qty=qty, fee=fee))
        if filled:
            self._save_cash()
            self._snapshot()
        return filled

    def cancel_order(self, oid: int) -> tuple[bool, str]:
        row = next((r for r in self.st.orders(self.account, 500)
                    if int(r["id"]) == int(oid)), None)
        if not row:
            return False, "找不到这笔委托"
        st = str(row.get("status") or "")
        if st == STATUS_FILLED:
            return False, "已成交,无法撤单"
        if st in (STATUS_CANCELLED, STATUS_REJECTED):
            return False, "订单已结束"
        self.st.update_order(int(oid), status=STATUS_CANCELLED,
                             remark=(row.get("remark") or "") + " · 已撤单")
        return True, "已撤单"

    # ------------------------------------------------------------ 估值
    def update_peaks(self, prices: dict) -> None:
        """刷新持仓期间的「有利极值」。多头记最高价,空头记最低价。"""
        dirty = []
        for sym, p in self._pos.items():
            px = prices.get(sym) or self.mark(sym)
            if not px:
                continue
            peak = float(p.get("peak") or 0) or p["cost"]
            better = px > peak if p["dir"] > 0 else px < peak
            if better:
                p["peak"] = float(px)
                dirty.append(sym)
        for sym in dirty:
            self._persist(sym)

    def unrealized(self, sym: str, p: dict) -> float:
        last = self.mark(sym) or p["cost"]
        return p["dir"] * (last - p["cost"]) * p["qty"]

    def positions(self) -> list[dict]:
        out = []
        for sym, p in self._pos.items():
            last = self.mark(sym) or p["cost"]
            margin = max(1e-12, float(p["margin"]))
            pnl = self.unrealized(sym, p)
            peak = float(p.get("peak") or 0) or p["cost"]
            from_peak = (last / peak - 1) * 100 if peak > 0 else 0.0
            if p["dir"] < 0:
                from_peak = -from_peak
            out.append({"symbol": sym, "qty": p["qty"], "cost": p["cost"],
                        "price": last, "dir": int(p["dir"]),
                        "direction": "空" if p["dir"] < 0 else "多",
                        "market_value": p["qty"] * last,
                        "pnl": pnl,
                        # 盈亏% 是保证金收益率 —— 加杠杆后这才是自己钱的涨跌
                        "pnl_pct": (pnl / margin * 100) if margin > 0 else 0.0,
                        "px_pct": p["dir"] * (last / p["cost"] - 1) * 100
                        if p["cost"] > 0 else 0.0,
                        "margin": margin, "debt": 0.0,
                        "leverage": self.leverage,
                        "pnl_on_margin_pct": (pnl / margin * 100) if margin > 0 else 0.0,
                        "peak": peak, "from_peak": from_peak,
                        "opened_at": p.get("opened_at") or 0})
        out.sort(key=lambda x: -abs(x["market_value"]))
        return out

    def market_value(self) -> float:
        return sum(p["dir"] * p["qty"] * (self.mark(sym) or p["cost"])
                   for sym, p in self._pos.items())

    def total_margin(self) -> float:
        return sum(float(p["margin"]) for p in self._pos.values())

    def equity(self) -> float:
        eq = self.cash
        for sym, p in self._pos.items():
            eq += float(p["margin"]) + self.unrealized(sym, p)
        return eq

    def margin_ratio(self) -> float:
        """权益 / 占用保证金。跌到 maintenance_margin 以下就是爆仓。"""
        used = self.total_margin()
        if used <= 0:
            return 1.0
        return self.equity() / used

    def account_info(self) -> dict:
        eq = self.equity()
        init = self.initial_cash or 1.0
        return {"account": self.account, "cash": self.cash,
                "market_value": self.market_value(),
                "margin_used": self.total_margin(),
                "debt": 0.0,
                "leverage": self.leverage,
                "margin_ratio": self.margin_ratio(),
                "equity": eq,
                "pnl": eq - init, "pnl_pct": (eq / init - 1) * 100,
                "initial": init}

    def equity_curve(self) -> list[dict]:
        return self.st.equity_curve(self.account)

    def reset(self, initial_cash: float | None = None) -> None:
        cash = float(initial_cash if initial_cash is not None else self.initial_cash)
        self.initial_cash = cash
        self.cash = cash
        self.debt = 0.0
        self._pos.clear()
        self.st.reset_account(self.account, cash)
        self.st.set(f"cash:{self.account}", round(cash, 8))
        self._snapshot()

    def reload(self) -> None:
        """外部(界面重置/另一进程)改过库之后,把内存状态拉回一致。"""
        info = self.st.account_info(self.account)
        if info.get("initial_cash"):
            self.initial_cash = float(info["initial_cash"])
        self._load()
        self.cash = float(self.st.get(f"cash:{self.account}", self.initial_cash))

    # ------------------------------------------------------------ 强平
    def check_liquidation(self, books: dict[str, dict] | None = None) -> list[dict]:
        """维持保证金不足就全平。返回平仓订单列表(空表示安全)。

        现货 1 倍永远不触发(margin_ratio 恒 > 1);杠杆越高、走反得越狠越早触发。
        """
        if self.leverage <= 1.0 or not self._pos:
            return []
        if self.margin_ratio() > self.maintenance_margin:
            return []
        books = books or {}
        orders = []
        for sym, p in list(self._pos.items()):
            qty = float(p["qty"])
            if qty <= 0:
                continue
            # 平多要卖,平空要买
            side = "sell" if p["dir"] > 0 else "buy"
            try:
                o = self.place_order(sym, side, qty, self.mark(sym), "market",
                                     strategy="risk", signal=None,
                                     remark="强制平仓:维持保证金不足",
                                     book=books.get(sym))
                orders.append(o)
            except Exception:
                continue
        if orders:
            self.st.set(f"liquidated:{self.account}", time.time())
        return orders

    def sync_equity(self) -> None:
        self._snapshot()
