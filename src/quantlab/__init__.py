# -*- coding: utf-8 -*-
"""Gray—量化工作台(本地 A 股量化)。

模块划分:
    data    东财/新浪行情与数据源、SQLite 存储
    engine  指标、因子、选股、回测、绩效审计、行情中枢
    broker  交易网关(模拟撮合 / 同花顺界面自动下单)、风控
    ui      PySide6 界面
"""

__version__ = "1.0.3"
APP_NAME = "Gray"                      # 内部标识:目录名、进程名、User-Agent
APP_TITLE = "Gray—量化工作台"          # 软件内显示名:标题栏、侧栏、关于
