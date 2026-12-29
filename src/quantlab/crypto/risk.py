# -*- coding: utf-8 -*-
"""风控闸:开仓前先过它,过不去就不许开。

市面软件的共识(Bitsgap/3Commas/Freqtrade 的风控页)只有几条真正救命:
  1) 日亏损上限 —— 当天亏到 X% 就停手,别在坏日子里放大错误
  2) 最大回撤熔断 —— 从权益峰值回撤 Y% 就全停,等人工复位
  3) 连续亏损降频 —— 连亏 N 笔就缩仓位,不是加倍下注(反马丁)
  4) 每日开仓次数上限 —— 防信号抖动导致反复进出,手续费吃光利润

状态全部落 crypto.db 的 KV,进程重启不丢。规则只做「减法」:
只拦开仓,不拦止损/减仓,否则熔断会把仓位锁死在高位。
"""
from __future__ import annotations

import time

from .store import store

DEFAULTS = {
    "daily_loss_limit": 0.05,      # 当日亏损 5% 停新仓
    "max_drawdown": 0.20,          # 峰值回撤 20% 全停
    "consec_loss_soft": 4,         # 连亏 4 笔 → 仓位减半
    "consec_loss_hard": 8,         # 连亏 8 笔 → 停新仓
    "max_opens_per_day": 20,       # 每日最多开仓次数
    "cooldown_minutes": 60,        # 熔断后至少等这么久
}


class RiskGate:
    def __init__(self, account: str = "crypto", overrides: dict | None = None):
        self.st = store()
        self.account = account
        self.rules = dict(DEFAULTS)
        if overrides:
            for k, v in overrides.items():
                if k in self.rules:
                    try:
                        self.rules[k] = float(v) if k != "cooldown_minutes" else float(v)
                    except (TypeError, ValueError):
                        pass

    # ------------------------------------------------------------ 状态
    @property
    def _key(self) -> str:
        return f"risk:{self.account}"

    def state(self) -> dict:
        s = self.st.get(self._key) or {}
        return {
            "day": s.get("day") or "",
            "day_start": float(s.get("day_start") or 0),
            "peak": float(s.get("peak") or 0),
            "consec_loss": int(s.get("consec_loss") or 0),
            "opens_today": int(s.get("opens_today") or 0),
            "halted_until": float(s.get("halted_until") or 0),
            "halt_reason": s.get("halt_reason") or "",
            "hard_halt": bool(s.get("hard_halt")),
        }

    def _save(self, s: dict) -> None:
        self.st.set(self._key, s)

    # ------------------------------------------------------------ 每天翻页
    def _roll_day(self, s: dict, equity: float, now: float) -> dict:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if s.get("day") != day:
            s["day"] = day
            s["day_start"] = equity
            s["opens_today"] = 0
            # 日亏损熔断是「当天」的事,翻页就解,但硬熔断(回撤)不自动解
            if not s.get("hard_halt"):
                s["halted_until"] = 0.0
                s["halt_reason"] = ""
        return s

    # ------------------------------------------------------------ 每轮喂权益
    def on_equity(self, equity: float, now: float | None = None) -> dict:
        now = now or time.time()
        s = self.state()
        s = self._roll_day(s, equity, now)
        s["peak"] = max(float(s.get("peak") or 0), equity)
        if float(s.get("day_start") or 0) <= 0:
            s["day_start"] = equity
        self._save(s)
        return s

    # ------------------------------------------------------------ 开仓前检查
    def can_open(self, equity: float, now: float | None = None) -> dict:
        """返回 {ok, reason, scale}。scale 是仓位缩放系数(1=全仓,0=不许开)。"""
        now = now or time.time()
        s = self.state()
        s = self._roll_day(s, equity, now)
        s["peak"] = max(float(s.get("peak") or 0), equity)
        self._save(s)

        if s["hard_halt"]:
            return {"ok": False, "scale": 0.0,
                    "reason": f"回撤熔断生效中({s['halt_reason']}),需人工复位"}
        if s["halted_until"] > now:
            left = int(s["halted_until"] - now)
            return {"ok": False, "scale": 0.0,
                    "reason": f"熔断中,还剩 {left // 60} 分钟({s['halt_reason']})"}

        day_start = float(s.get("day_start") or equity)
        if day_start > 0 and equity / day_start - 1 <= -abs(self.rules["daily_loss_limit"]):
            s["halted_until"] = now + max(60.0, self.rules["cooldown_minutes"] * 60)
            s["halt_reason"] = f"当日亏损 {(equity / day_start - 1):.2%} 超限"
            self._save(s)
            return {"ok": False, "scale": 0.0, "reason": s["halt_reason"]}

        peak = float(s.get("peak") or equity)
        if peak > 0 and equity / peak - 1 <= -abs(self.rules["max_drawdown"]):
            s["hard_halt"] = True
            s["halt_reason"] = f"峰值回撤 {(equity / peak - 1):.2%} 超限"
            self._save(s)
            return {"ok": False, "scale": 0.0, "reason": s["halt_reason"]}

        if s["opens_today"] >= int(self.rules["max_opens_per_day"]):
            return {"ok": False, "scale": 0.0,
                    "reason": f"今日已开仓 {s['opens_today']} 次,达到上限"}

        n_loss = int(s["consec_loss"])
        if n_loss >= int(self.rules["consec_loss_hard"]):
            s["halted_until"] = now + max(60.0, self.rules["cooldown_minutes"] * 60)
            s["halt_reason"] = f"连续亏损 {n_loss} 笔"
            self._save(s)
            return {"ok": False, "scale": 0.0, "reason": s["halt_reason"]}
        if n_loss >= int(self.rules["consec_loss_soft"]):
            return {"ok": True, "scale": 0.5,
                    "reason": f"连续亏损 {n_loss} 笔,仓位减半"}

        # 回撤到一半时也缩一手,别等打到硬线
        dd = (equity / peak - 1) if peak > 0 else 0.0
        if dd <= -abs(self.rules["max_drawdown"]) * 0.5:
            return {"ok": True, "scale": 0.6,
                    "reason": f"回撤 {dd:.2%},仓位降到六成"}
        return {"ok": True, "scale": 1.0, "reason": ""}

    # ------------------------------------------------------------ 记账
    def on_open(self) -> None:
        s = self.state()
        s["opens_today"] = int(s.get("opens_today") or 0) + 1
        self._save(s)

    def on_closed(self, pnl: float) -> None:
        s = self.state()
        if pnl < 0:
            s["consec_loss"] = int(s.get("consec_loss") or 0) + 1
        elif pnl > 0:
            s["consec_loss"] = 0
        self._save(s)

    # ------------------------------------------------------------ 人工复位
    def reset(self) -> None:
        s = self.state()
        s.update({"hard_halt": False, "halted_until": 0.0, "halt_reason": "",
                  "consec_loss": 0, "opens_today": 0, "peak": 0.0})
        self._save(s)

    def status(self, equity: float | None = None) -> dict:
        s = self.state()
        out = dict(s)
        out["rules"] = dict(self.rules)
        if equity and float(s.get("peak") or 0) > 0:
            out["drawdown"] = equity / float(s["peak"]) - 1
        else:
            out["drawdown"] = 0.0
        if equity and float(s.get("day_start") or 0) > 0:
            out["day_pnl"] = equity / float(s["day_start"]) - 1
        else:
            out["day_pnl"] = 0.0
        return out
