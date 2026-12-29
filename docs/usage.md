# 使用说明

## 安装

```bash
git clone https://github.com/Gray2006/VPS.git
cd VPS
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

依赖只有 `requests >= 2.31`。不需要 numpy / pandas —— 全部用标准库实现，
因为逻辑简单到不值得引入重依赖，也因为小账户上装 pandas 比交易本身还费资源。

## 配置

### 密钥（只用环境变量）

```bash
export OKX_API_KEY=your_key
export OKX_API_SECRET=your_secret
export OKX_PASSPHRASE=your_passphrase
```

**代码里任何位置都不读密钥文件。** 如果某个下游需要文件形态，
自己写一个 wrapper 从环境变量导出，不要提交进去。

### 策略参数

`config.json`：

```json
{
  "crypto_quant": {
    "channel": "sim",
    "dry_run": true,
    "bar": "1h",
    "interval_s": 300,
    "pool": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    "per_position_pct": 0.1,
    "stop_loss": 0.05,
    "take_profit": 0.15,
    "atr_mult": 2.5,
    "max_positions": 3,
    "leverage": 2,
    "risk": {
      "daily_loss_limit": 0.05,
      "max_drawdown": 0.10,
      "max_opens_per_day": 20
    }
  }
}
```

| 字段 | 说明 |
|---|---|
| `channel` | `sim` 模拟 / `live` 实盘 |
| `dry_run` | `true` 时只记录不下单 |
| `pool` | 手动指定品种池；`universe: true` 时改为动态筛选 |
| `bar` / `interval_s` | K 线周期 / 轮转间隔（秒） |
| `per_position_pct` | 单仓占权益比例 |
| `stop_loss` / `take_profit` | 固定百分比止损止盈（`atr_mult > 0` 时由 ATR 接管） |
| `atr_mult` | 止损 = `atr_mult × ATR`；设 0 关闭 ATR 自适应 |
| `leverage` | 杠杆；`atr_mult > 0` 时由 `calc_lever()` 反算 |
| `universe` | 是否启用动态品种池 |

## 运行

### 模拟（零密钥，推荐先跑这个）

```bash
python examples/sim_backtest.py
```

用内置确定性数据跑完整流程：信号 → 风控 → 撮合 → 指标。
不联网、不需要密钥。

### 回测

```bash
python -m quantlab.crypto.backtest --days 30 --json result.json
```

回测和实盘共用 `strategy.signal()` + `sim.fill()`，
区别只是数据来自 `feed` 的历史 K 线。

### 参数搜索

```bash
python -m quantlab.crypto.autotune --loop 86400
```

按 `autotune_bar`（默认 1d）重扫参数空间，结果写 `data/crypto.db`。

**注意**：参数搜索容易过拟合。回购协议里有 30 天数据只够分出
「明显不行」和「不确定」，不够分出「最优」。

### 实盘

```bash
export OKX_API_KEY=... OKX_API_SECRET=... OKX_PASSPHRASE=...
python -m quantlab.crypto.run_daemon --account crypto_v2
```

后台运行：

```bash
setsid nohup python -m quantlab.crypto.run_daemon \
  > /tmp/quant.out 2>&1 < /dev/null &
```

## systemd

```ini
[Unit]
Description=Quant engine
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/quant
EnvironmentFile=-/opt/quant/.env
Environment=PYTHONUNBUFFERED=1
Environment=TZ=Asia/Shanghai
ExecStart=/opt/quant/.venv/bin/python -m quantlab.crypto.run_daemon
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
systemctl enable --now quant
journalctl -u quant -f
```

## 紧急停止

```bash
# 全停（不重启进程，删除即恢复）
touch /opt/quant/HALT

# 恢复
rm /opt/quant/HALT

# 暂停单个模块（带自动到期）
echo "$(( $(date +%s) + 86400 ))|manual pause" > /opt/quant/PAUSE_macro
```

## 复盘

新审计只读取本地导出文件，不连接交易账户：

```bash
python scripts/audit.py --fills-file fills.json --contracts-file contracts.json --provenance-file order_sources.json --json out.json
```

按明确的合约面值、货币单位及订单来源关联归因；来源缺失记为 unknown，不推断人工单。报告提供按模块、品种、UTC 周的净额、换手和集中度敏感性。详见 [OFFLINE_RESEARCH.md](OFFLINE_RESEARCH.md)。历史实盘报告保留原始文字，尚未按新方法复核。

## 测试

```bash
pytest -q
```

测试全部离线，不联网、不需要密钥、不产生任何真实请求。

## 常见问题

**Q: 名义额算出来比预期大几十倍**
A: 忘了乘 `ctVal`。`sz` 是张数，`px × sz` 不是名义额。
详见 [pitfalls.md](pitfalls.md)。

**Q: 拉历史 K 线时翻页一直重复**
A: `before` 语义不是"紧跟 ts 的 100 根"。用 `after` + 品种逐个拉满。

**Q: 熔断从来没触发过**
A: 先确认写文件的一侧和读文件的一侧**都存在**。
`grep` 写入方之后必须 `grep` 读取方。

**Q: 回测赚钱实盘亏钱**
A: 先确认回测和实盘是否共用同一份策略代码。
如果两套实现，它们一定已经漂移了。
