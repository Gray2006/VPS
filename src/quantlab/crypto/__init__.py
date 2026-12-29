# -*- coding: utf-8 -*-
"""加密量化模拟盘:独立于 A 股的一套撮合 + 学习 + 调度。

目录:
  feed.py      行情(Binance 公共数据镜像,直连,无需 key)
  sim.py       本地零延迟撮合(市价/限价/挂单/持仓/净值)
  strategy.py  横截面多因子打分
  learn.py     决策记忆 / 参数迭代 / 预测归因
  engine.py    一轮编排
  scheduler.py 7×24 循环

库文件独立:data/crypto.db(和 A 股的 quantlab.db 完全分开)。
"""
from __future__ import annotations

__all__ = ["feed", "sim", "strategy", "learn", "engine", "scheduler", "store"]
