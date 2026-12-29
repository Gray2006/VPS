# 架构

## 分层

```
┌─────────────────────────────────────────────────────────────┐
│ 入口层                                                        │
│   run_daemon.py    常驻进程，按 interval_s 轮转              │
│   autotune.py      离线参数搜索，按 autotune_bar 重扫         │
│   backtest.py      回测入口                                  │
└───────────────────────────┬─────────────────────────────────┘
                            │
┌───────────────────────────┴─────────────────────────────────┐
│ 决策层   engine.py  ← 唯一的主循环                           │
│                                                              │
│   1. universe.refresh()     更新品种池                        │
│   2. feed.bars()            拉 K 线                           │
│   3. strategy.signal()      算分数                            │
│   4. risk.gate()            过风控闸门                        │
│   5. sim / gateway.fill()   撮合或真实下单                    │
│   6. store.append()         落库                              │
│   7. flywheel / feedback    反馈回灌                          │
└───────────────────────────┬─────────────────────────────────┘
                            │
┌───────────────────────────┴─────────────────────────────────┐
│ 领域层                                                        │
│   strategy.py   信号：价格 vs MA20、动量、市场宽度、regime     │
│   universe.py   品种池：成交额、ATR 区间、涨跌幅过滤           │
│   risk.py       风控：日亏上限、最大回撤、连亏、开仓数、冷却   │
│   sim.py        模拟撮合：费率、滑点、维持保证金、杠杆         │
│   metrics.py    指标：收益、夏普、最大回撤、胜率、盈亏比       │
└───────────────────────────┬─────────────────────────────────┘
                            │
┌───────────────────────────┴─────────────────────────────────┐
│ 适配层                                                        │
│   okx_swap.py   OKX v5：签名、下单、OCO 算法单、持仓查询       │
│   feed.py       行情：K 线缓存与增量更新                       │
│   store.py      SQLite 持久化（参数、决策、成交、权益曲线）     │
└─────────────────────────────────────────────────────────────┘
```

## 关键设计决定

### 回测与实盘共用同一条代码路径

`backtest.py` 和 `engine.py` 都调用 `strategy.signal()` + `sim.fill()`。
只有最外层的「数据来源」和「成交方式」不同。

**为什么**：两套实现必然漂移。漂移的地方就是你回测赚钱、实盘亏钱的地方。

### 信号是可解释的加权和

```python
score = w_trend * trend_score
      + w_momentum * momentum_score
      + w_breadth * breadth_score
```

权重存在 `learn.DEFAULT_WEIGHTS`，由 `FactorTuner` 在实盘反馈上调整。
**不用黑箱模型** —— 每一步都要能在复盘时拆开看，否则归因无从下手。

### 杠杆由波动率反算

```python
def calc_lever(atr, stop_margin=0.15, min_stop_atr=1.5, lo=1.0, hi=10.0):
    if atr <= 0:
        return 3.0
    return max(lo, min(hi, round(stop_margin / (min_stop_atr * atr), 1)))
```

约束是「止损空间至少 1.5 倍 ATR」，杠杆只是解这个约束的结果。
低波动品种自动得到高杠杆。

**代价**（写在 performance.md 里）：高杠杆 → 大名义额 → 高手续费。
XAU 因此贡献了全部手续费的 45%。

### 离场只有一条线

移动止损。TP1/TP2/GIVEBACK 全部删除过 —— 实测 14 笔平仓里它们触发 0 次，
而移动止损触发 29 次。四套并列只会互相踩。

### 风控是独立的一层，不是策略里的 if

`risk.gate()` 在 `strategy.signal()` 之后、下单之前。
它读的是**账户级**状态（权益、回撤、连亏、当日开仓数），
不是单笔信号。这样任何策略都被同一套闸门管住。

## 数据流

```
K线 (feed)
   ↓
信号 (strategy)  ──→  分数
   ↓
风控 (risk)      ──→  允许/拒绝/缩量
   ↓
撮合 (sim | okx_swap)
   ↓
落库 (store)     ──→  decisions / fills / equity
   ↓
反馈 (flywheel)  ──→  调整权重与阈值
   ↑
   回头影响下一轮信号
```

## 持久化

SQLite 单文件（`data/crypto.db`），三张核心表：

| 表 | 内容 |
|---|---|
| `decisions` | 每次信号：品种、分数、是否开仓、拒绝原因 |
| `fills` | 每笔成交：价格、数量、手续费、盈亏 |
| `equity` | 权益曲线：时间戳、权益、持仓数 |

`decisions` 表是复盘的关键 —— **记录「为什么没做」和记录「做了什么」一样重要**。
没有拒绝日志，就无法区分「策略判断错了」和「策略根本没触发」。

## 扩展点

| 想做什么 | 改哪里 |
|---|---|
| 换交易所 | 实现 `okx_swap.OKXSwapGateway` 同接口的类 |
| 加信号因子 | `strategy.py` 加 `*_score` 函数，在 `DEFAULT_WEIGHTS` 加权重 |
| 改风控规则 | `risk.py` 的 `gate()`，保持返回 `(allow, size_mult, reason)` |
| 加指标 | `metrics.py`，纯函数，不碰状态 |
| 换持久化 | `store.py`，它已经把 SQLite 细节隔离 |
