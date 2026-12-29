# -*- coding: utf-8 -*-
"""7×24 调度:加密没有开盘收盘,只有一个循环。

和 A 股 LearnScheduler 的区别:
  * A 股有「收盘后跑一次」的窗口;加密没有,所以按固定节奏(默认 5 分钟)轮询
  * A 股用 QThread 挂在界面上;这里用普通线程,脚本/服务端也能直接跑
  * 连续失败会退避(5→10→20 分钟封顶),避免网络断时刷屏和刷请求

线程安全:run_once 里所有落库都走独立连接,界面只读快照。
"""
from __future__ import annotations

import threading
import time
import traceback

from ..config import cfg
from .engine import CryptoEngine


class CryptoQuantScheduler:
    def __init__(self, account: str | None = None, on_event=None):
        try:
            c = cfg().get("crypto_quant") or {}
        except Exception:
            c = {}
        self.account = account or str(c.get("account") or "crypto")
        # 下限 3 秒:秒级模式要能真的按秒跑。行情侧靠单币 ticker(缓存 1s)
        # 和并发拉取撑住,不是靠把间隔调小硬刷。
        self.interval = max(3, int(c.get("interval_s") or 300))
        self.on_event = on_event
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self.engine: CryptoEngine | None = None
        self.running = False
        self.rounds = 0
        self.fails = 0
        self.last_run: dict | None = None
        self.last_error = ""
        self.started_at = 0.0

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self.running = True
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="crypto-q", daemon=True)
        self._thread.start()
        self._emit("info", f"调度启动 · 每 {self.interval}s 一轮")

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.running = False
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=3.0)
        self._thread = None
        self._emit("info", "调度已停止")

    def wake(self) -> None:
        """立即跑一轮(界面按钮用),不打断正在跑的那轮。"""
        self._wake.set()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        try:
            self.engine = CryptoEngine(self.account)
        except Exception as e:  # noqa: BLE001
            self.last_error = f"引擎初始化失败:{e}"
            self._emit("error", self.last_error)
            self.running = False
            return
        next_at = time.time()
        while not self._stop.is_set():
            now = time.time()
            manual = self._wake.is_set()
            if manual or now >= next_at:
                self._wake.clear()
                self._run_once()
                backoff = min(self.interval * (2 ** min(self.fails, 3)), 1800)
                next_at = time.time() + (backoff if self.fails else self.interval)
            # 100ms 粒度等,保证 stop() 能及时退出
            self._stop.wait(0.1)
        self.running = False

    def _run_once(self) -> None:
        if not self.engine:
            return
        with self._lock:
            try:
                res = self.engine.run_once()
                self.rounds += 1
                self.last_run = res
                errs = res.get("errors") or []
                if errs:
                    self.fails += 1
                    self.last_error = errs[0]
                    self._emit("warn", errs[0])
                else:
                    self.fails = 0
                    self.last_error = ""
                acct = res.get("account") or {}
                self._emit("run", {
                    "round": self.rounds,
                    "elapsed": res.get("elapsed"),
                    "equity": acct.get("equity"),
                    "pnl_pct": acct.get("pnl_pct"),
                    "orders": len(res.get("orders") or []),
                    "errors": len(errs),
                })
            except Exception as e:  # noqa: BLE001
                self.fails += 1
                self.last_error = f"本轮异常:{e}"
                self._emit("error", self.last_error + "\n" + traceback.format_exc(limit=2))

    def _emit(self, kind: str, payload) -> None:
        cb = self.on_event
        if not cb:
            return
        try:
            cb(kind, payload)
        except Exception:
            pass


_SCHED: CryptoQuantScheduler | None = None
_SCHED_LOCK = threading.Lock()


def scheduler(account: str | None = None, on_event=None) -> CryptoQuantScheduler:
    """全局单例:界面和脚本共用同一个循环,避免两个调度线程同时下单。"""
    global _SCHED
    if _SCHED is None:
        with _SCHED_LOCK:
            if _SCHED is None:
                _SCHED = CryptoQuantScheduler(account, on_event)
    if on_event is not None:
        _SCHED.on_event = on_event
    return _SCHED
