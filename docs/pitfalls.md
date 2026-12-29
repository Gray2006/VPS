# 工程踩坑

这些不是策略问题，是**会让你白干一整天**的环境问题。

## OKX API

### `history-candles` 的分页语义反直觉

```
after=<ts>   返回【早于】ts 的记录
before=<ts>  返回【最新 100 根】，而不是紧跟 ts 的 100 根
```

想拉一个完整历史窗口，正确做法是**按品种翻页拉满，本地按 ts 查表**。
不要试图用 `before` 精确续接，它的语义不是那样。

### `trade/fills-history` 的 limit 上限是 100

`limit=500` 不会报错，但会静默返回非 '0' 的 code。
**必须检查 `code == '0'`，不能只看 `data` 是否为空。**

### 往回翻页要用 `after` + `billId`

```python
per_page = {"instType": "SWAP", "limit": "100"}
if cursor:
    per_page["after"] = cursor
...
cursor = data[-1]["billId"]
```

- `after` 才是往回翻（越翻越老）
- 游标用 `billId`，**不要用 `ts`** —— 毫秒时间戳会碰撞，导致同一页被重复返回，
  看起来像"翻页没生效"

### `account/bills` 的 `before` 参数不生效

用 `before=<billId>` 翻页会一直返回同一批数据。
拉长历史成交用 `trade/fills-history`，不要指望 `account/bills`。

### `sz` 是张数，`px × sz` 不是名义额

必须乘 `ctVal`：

```
XAU    0.001
XAG    0.01
CL     0.1
BTC    0.01
XCU    1
NG     1
MEME   100
PONS   10
RIVER  0.1
```

`ctVal` 从 `/api/v5/public/instruments` 取，不要硬编码 —— 会变。
缓存到本地 `_allct.json`，缺失时名义额会虚高几十倍，导致费率计算全错。

### `O` 前缀的 clOrdId 全是平仓腿

`O...` 是系统内部 id，对应 `subType` 5/6（平仓）。
按 clOrdId 前缀归因 pnl 是错的 —— 它标的是订单来源，不是开平方向。

### 费率不是聚合值

实测 23 个品种精确等于 **0.1000%**（taker 0.05% × 双边），
只有含 maker 成交的品种更低。聚合平均会被大名义品种稀释。

## Python / 环境

### systemd 单元里读 .env

```ini
[Service]
EnvironmentFile=-/root/wallet/.env
```
`-` 前缀表示文件不存在也不报错。

### 权限：`/root/wallet` 对 ubuntu 用户不可读

所有读操作要 `sudo`：
```bash
sudo bash -c 'cd /root/wallet && /root/wallet/venv/bin/python /tmp/x.py'
```

### 长任务用 setsid，不要挂在前台

```bash
sudo bash -c 'cd /root/wallet && setsid nohup ... > /tmp/x.out 2>&1 < /dev/null &'
```
然后单独读取 `/tmp/x.out`。SSH 断开会杀掉前台进程。

### scp 下载文件前要 chmod

`/root/` 下的文件 ubuntu 读不了：
```bash
sudo cp x /tmp/dump/ && sudo chmod 644 /tmp/dump/x
```

## Windows → Linux 传输

### PowerShell 会吃掉引号和中文

**多行 Python 不要塞进 ssh 命令**，改成先 scp 脚本再执行：

```powershell
# 错：引号嵌套几乎必然坏
ssh ... "sudo bash -c 'cd /x && python -c \"import json; ...\"'"

# 对：写成文件传过去
scp -i $k script.py ubuntu@host:/tmp/script.py
ssh -i $k ... "sudo bash -c 'cd /x && python /tmp/script.py'"
```

### CRLF 会毁掉 shell 脚本

```
#!/bin/bash: No such file or directory
```
文件头带了 `\r`。必须转换：
```powershell
$c = (Get-Content $p -Raw) -replace "`r",""
[System.IO.File]::WriteAllText($out, $c, (New-Object System.Text.UTF8Encoding $false))
```

### BOM 会让 crontab 和 shebang 失效

```
"/tmp/cron.txt":0: bad minute
```
**不要用 `Set-Content -Encoding utf8`**（PowerShell 5 会加 BOM），
用 `UTF8Encoding $false`（无 BOM）。

### Bash 的 `<(...)` 进程替换在 sh 下不支持

`crontab "$BAK"` 后想 `diff` 用 `<(crontab -l)` 会报
`unexpected EOF while looking for matching`。
先写到临时文件再 diff：
```bash
crontab -l > /tmp/_cron_after.txt 2>/dev/null
diff "$BAK" /tmp/_cron_after.txt || true
```

### 改 crontab 必须先完整备份

```bash
# 这个会把原表清空（如果 sudo 下 grep 漏了）
crontab -l | grep -v 'x' > /tmp/new && crontab /tmp/new

# 正确：先完整备份到带时间戳的文件
crontab -l > "/root/wallet/crontab_backup_$(date +%Y%m%d_%H%M%S).txt"
```
我用前一种写法**一次性清空了 8 条生产定时任务**。
现在有 `cron_safe.sh`：强制先备份，安装失败自动回滚，装完打 diff。

## 输出编码

通过 SSH 执行中文输出的脚本，容易变成乱码且难以核对数字。
**诊断脚本一律用英文输出**，把中文留给文档和日志。

## 一个反直觉的：pytest 的 `sys.exit`

脚本末尾 `sys.exit(0 if fail == 0 else 1)` 在 `python -c` / heredoc 里
不会传递退出码给外层 shell，但在 `python file.py` 里会。
CI 里要么用 `pytest`，要么显式 `raise SystemExit`。

## 权益曲线：两条时间轴不能混在一张表里

`CryptoSim.place_order()` 成交时，内部会用 **`time.time()`** 落一次权益快照。
如果用合成 K 线时间（历史数据）回放，成交快照是「现在」，而你的行情是「过去」。

两条时间轴混在 `cq_equity` 里，`metrics._daily()` 按 UTC 日排序后，
会把「现在」当成最后一天，收益率算成 `当前：开仓前`，完全错误。

**现象**：`total_return` 显示 +0.76%，但期末权益 9712 明明低于初始 10000。

**修法**：回放历史数据前先清掉自动快照，只保留单一时序：

```python
sim.st.conn.execute("DELETE FROM cq_equity WHERE account=?", (acc,))
sim.st.conn.commit()
```

然后全部用行情时间显式写入：

```python
sim.st.add_equity(acc, bar_ts, sim.equity(), sim.cash)
```

### 附带：`add_equity` 按 10 分钟分桶

```python
bucket = int(ts // 600) * 600     # 同桶覆盖，不新增
```

快速跑完的回放所有点会落进同一个桶，最后只剩一行。
回放历史数据时必须用**行情时间戳**，不能用 `time.time()`。

### 附带：`_daily()` 按天归并

```python
key = time.strftime("%Y-%m-%d", time.gmtime(ts))
out[key] = eq          # 后写覆盖，即当天最后一点
```

收益、年化、夏普都基于**日**序列。用小时线做一小时的回放，
只有 1 个日点，「收益」会退化成 `最后一点/第一点 - 1`，年化则毫无意义。

回测窗口至少跨几天，否则别信指标里的收益和年化。
