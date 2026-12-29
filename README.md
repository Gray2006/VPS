<div align="center">

# VPS

**波动率自适应的加密合约量化引擎** —— 杠杆随 ATR 反算、止损随杠杆伸缩、离场只留一条移动止损线，每一次买卖都留下可复盘的归因记录。

[![CI](https://github.com/Gray2006/VPS/actions/workflows/ci.yml/badge.svg)](https://github.com/Gray2006/VPS/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-%3E%3D3.11-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Status](https://img.shields.io/badge/status-research%20%2F%20not%20profitable-orange)](docs/performance.md)

</div>

> [!WARNING]
> **这不是一个盈利策略。**
> 历史自述的 30 天实盘（1117 笔成交，尚未独立复核）报告手续费约占参考权益 72.47%；旧报告剔除疑似人为事故与模块归属的依据仍待核实，
> 收益集中于单一品种的一次行情的说法也需原始成交复核。详见 [docs/performance.md](docs/performance.md)。
> 代码公开的目的是**记录工程方法和踩过的坑**，不是提供可复制收益。

## 为什么值得看

大多数开源量化仓库只给策略信号。这个仓库给的是**在 27 USDT 的极小账户上，
把一套合约系统跑满 30 天所暴露出的全部结构性错误**，以及每一个错误的定位方式。

三个最贵的教训：

| 教训 | 具体表现 | 代价 |
|---|---|---|
| 换手率是地基 | 27U 账户一月做 4 万 U 名义额，周转 1485 倍 | 按已报告费用复算约为参考权益的 72.47% |
| 机制存在 ≠ 机制生效 | `PAUSE_macro` 天天写，`macro_auto.py` 里 `grep -c PAUSE` = 0 | 熔断空转，亏损模块照常开仓 |
| 归因必须先分模块 | 把 macro 的仓位当成 auto_short 的证据，据此"验证"了一个自己刚找到的 bug | 结论全错，返工两天 |

## 核心设计

### 1. 杠杆由波动率反算，而不是拍一个固定倍数

```
lev      = STOP_MARGIN / (MIN_STOP_ATR × ATR)
sl_pct   = STOP_MARGIN / lev  =  MIN_STOP_ATR × ATR
```

固定 3x 对不同品种完全不同：白银日 ATR 5.45%，3x 下 15% 保证金止损只等于价格
走 5%（0.9 倍 ATR），正常波动就打掉；黄金 ATR 2.83% 时是 1.8 倍 ATR，勉强合理。

反过来算，止损空间恒定等于 `1.5 × ATR`，低波动品种自动获得高杠杆。

**这个设计有一个当时没意识到的代价**：低 ATR → 高杠杆 → 名义额巨大 → 手续费巨大。
XAU 因此贡献了全部手续费的 45%。

### 2. 离场只留一条线

早期同时挂了 TP1 / TP2 / GIVEBACK / 移动止损四套止盈，实测 14 笔平仓里：

```
TP1 触发 0 次（要浮盈 6%）
TP2 触发 0 次（要浮盈 12%）
GIVEBACK 触发 0 次
TRAIL 29 次、NET-BE 4 次、STOP 强平 2 次
```

**真正的离场全在移动止损这条线上。** 四套并列的结果是互相踩着对方，
且 GIVEBACK 比移动止损的锁利比例还早，实际上把移动止损吃掉了。删到只剩一条。

### 3. 归因先分模块

同一账户的多个模块可能共用资金。新离线复盘按完整订单 ID 与声明的决策来源关联；缺少关联则标为 unknown，不从交易品种、订单前缀或大额成交推定策略归属或人工交易。历史复盘使用过此类启发式，新归因不把它当作证据。

## 架构

```
┌──────────────────────────────────────────────────────────────┐
│                        OKX v5 REST                           │
│           余额 / 持仓 / 成交 / 下单 / OCO 算法单              │
└───────────────────────────┬──────────────────────────────────┘
                            │  okx_swap.OKXSwapGateway
┌───────────────────────────┴──────────────────────────────────┐
│  crypto/engine.py      主循环：取数 → 信号 → 风控 → 下单       │
│  crypto/strategy.py    技术面信号（价格 vs MA20、动量、宽度）   │
│  crypto/universe.py    品种池筛选（成交额、ATR 区间、涨跌幅）   │
│  crypto/risk.py        风控闸门（日亏、回撤、连亏、开仓数）     │
│  crypto/sim.py         撮合模拟（手续费 / 滑点 / 维护保证金）   │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────┴──────────────────────────────────┐
│  crypto/learn.py       参数自适应（因子权重 / 阈值 / 决策日志） │
│  crypto/autotune.py    离线训练/留出参数研究           │
│  crypto/backtest.py    下一根开盘的离线回放     │
│  crypto/flywheel.py    实盘反馈回灌                            │
│  crypto/store.py       SQLite 持久化                           │
│  feedback.py           账户级信号推送                           │
└──────────────────────────────────────────────────────────────┘
```

**离线研究与实盘执行分离。** 回放复用原始因子和市况逻辑，固定权重、计算同值中性排名，使用独立可对账的下一开盘账本；不声称与真实合约执行一致，不自动写回实盘参数。

## 快速开始

```bash
git clone https://github.com/Gray2006/VPS.git
cd VPS
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 零密钥、零外部依赖的最小演示（内置确定性数据）
python examples/sim_backtest.py

pytest -q
```

**离线研究与复盘：** [可复现下一开盘回放、训练/留出评估与成交来源审计](docs/OFFLINE_RESEARCH.md)。合成数据不证明收益；不自动采纳参数或操作交易账户。

### 接入实盘

密钥**只从环境变量读**，任何文件里都不存：

```bash
export OKX_API_KEY=...
export OKX_API_SECRET=...
export OKX_PASSPHRASE=...
export OKX_LEVERAGE=2

python -m quantlab.crypto.run_daemon --account crypto_v2
```

`config.json` 里 `dry_run: true` 时只下单不出金（模拟撮合），确认行为再改 `false`。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 模块职责与数据流 |
| [docs/performance.md](docs/performance.md) | **30 天实盘归因与亏损结构（含错误结论的更正记录）** |
| [docs/risk.md](docs/risk.md) | 风控闸门与熔断设计 |
| [docs/lessons.md](docs/lessons.md) | **14 条方法论教训，每条都对应一次真实的判断失误** |
| [docs/pitfalls.md](docs/pitfalls.md) | 工程踩坑：OKX API 分页语义、PowerShell 传脚本、交易对数值 |
| [docs/usage.md](docs/usage.md) | 运行、回测、调参 |

## 项目状态

- ✅ 引擎、回测、风控、参数自适应可运行
- ✅ 离线回放采用下一开盘与独立账本，复用因子逻辑而非声称真实执行一致
- ⚠️ **策略本身未证明有正期望**（见 [docs/performance.md](docs/performance.md)）
- ⚠️ 30 天实盘样本量（1117 笔成交 / 约 200 笔完整往返）不足以做统计显著判断

## 相关

- [Gray2006/AGH](https://github.com/Gray2006/AGH) — 治理与审计底核
- [Gray2006/AGH-CGK](https://github.com/Gray2006/AGH-CGK) — 构建在 AGH 契约上的认知层

## License

MIT — 见 [LICENSE](LICENSE)。**代码可自由使用，但请阅读 performance.md 之后再决定是否碰真金白银。**
