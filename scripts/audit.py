#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""实盘归因审计：复现 docs/performance.md 里所有表格的数字。

    export OKX_API_KEY=... OKX_API_SECRET=... OKX_PASSPHRASE=...
    python scripts/audit.py --days 30
    python scripts/audit.py --days 30 --json out.json

只读接口（fills-history / account / positions），不下任何单。

三件事：
  1. 按模块归因（macro / auto_short / bounce / trend / other）
  2. 标注疑似人工单：名义额 × 杠杆超出账户能力
  3. 剔除事故与集中利润后的「干净窗口」

最容易被忽略的是第 3 步。剔除异常之后不检验剩余窗口，
就会得出「系统在赚钱」的错误结论 —— 见 docs/lessons.md 第 10、11 条。
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE = "https://www.okx.com"

# 商品合约（macro 模块）
MACRO_INSTS = {
    "XAU-USDT-SWAP", "XAG-USDT-SWAP", "XCU-USDT-SWAP",
    "CL-USDT-SWAP", "NG-USDT-SWAP", "OIL-USDT-SWAP",
}

# 合约面值。取不到 instruments 时的兜底；实际应优先用 --ctval 或在线拉取。
FALLBACK_CTVAL = {
    "XAU-USDT-SWAP": 0.001, "XAG-USDT-SWAP": 0.01, "XCU-USDT-SWAP": 1.0,
    "CL-USDT-SWAP": 0.1, "NG-USDT-SWAP": 1.0, "OIL-USDT-SWAP": 1.0,
    "BTC-USDT-SWAP": 0.01, "ETH-USDT-SWAP": 0.1,
}

# 手续费往返门槛（taker 0.05% × 2）
ROUND_TRIP_FEE = 0.001


# ---------------------------------------------------------------- HTTP
def _creds() -> tuple[str, str, str]:
    k = os.environ.get("OKX_API_KEY", "")
    s = os.environ.get("OKX_API_SECRET", "")
    p = os.environ.get("OKX_PASSPHRASE", "")
    if not (k and s and p):
        sys.exit("需要环境变量 OKX_API_KEY / OKX_API_SECRET / OKX_PASSPHRASE")
    return k, s, p


def request(method: str, path: str, params: dict | None = None) -> dict:
    key, secret, passwd = _creds()
    params = params or {}
    qs = ("?" + urlencode(params)) if params else ""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        "%03dZ" % (datetime.now(timezone.utc).microsecond // 1000)
    body = ""
    msg = ts + method.upper() + path + qs + body
    sign = base64.b64encode(
        hmac.new(secret.encode(), msg.encode(), hashlib.sha256).digest()).decode()
    headers = {
        "OK-ACCESS-KEY": key,
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": passwd,
        "Content-Type": "application/json",
    }
    req = Request(BASE + path + qs, headers=headers, method=method.upper())
    with urlopen(req, timeout=30) as r:      # noqa: S310
        out = json.loads(r.read().decode())
    if str(out.get("code")) != "0":
        sys.exit("OKX 返回错误 code=%s msg=%s"
                 % (out.get("code"), out.get("msg")))
    return out


def ctval_map() -> dict[str, float]:
    """从 instruments 拉面值。失败时退回内置表。"""
    try:
        out = request("GET", "/api/v5/public/instruments",
                      {"instType": "SWAP"})
        m = {d["instId"]: float(d.get("ctVal") or 1.0)
             for d in out.get("data") or []}
        if m:
            return m
    except SystemExit:
        raise
    except Exception:                        # noqa: BLE001
        pass
    return dict(FALLBACK_CTVAL)


# ---------------------------------------------------------------- 取数
def fetch_fills(days: int) -> list[dict]:
    since = int((time.time() - days * 86400) * 1000)
    rows: list[dict] = []
    cursor = None
    for _ in range(400):
        prm = {"instType": "SWAP", "limit": "100"}
        if cursor:
            prm["after"] = cursor            # after 才是往回翻
        out = request("GET", "/api/v5/trade/fills-history", prm)
        data = out.get("data") or []
        if not data:
            break
        rows.extend(data)
        oldest = min(int(x.get("ts") or 0) for x in data)
        if oldest <= since:
            break
        cursor = str(data[-1].get("billId") or "")
        if not cursor:
            break
    return [r for r in rows if int(r.get("ts") or 0) >= since]


def normalize(raw: list[dict], ct: dict[str, float]) -> list[dict]:
    out = []
    for f in raw:
        inst = str(f.get("instId") or "")
        px = float(f.get("fillPx") or 0)
        sz = float(f.get("fillSz") or 0)
        c = ct.get(inst, FALLBACK_CTVAL.get(inst, 1.0))
        out.append({
            "ts": int(f.get("ts") or 0),
            "inst": inst,
            "px": px,
            "sz": sz,
            "notional": px * sz * c,          # 必须乘面值
            "pnl": float(f.get("fillPnl") or 0),
            "fee": float(f.get("fee") or 0),
            "side": str(f.get("side") or ""),
            "clOrdId": str(f.get("clOrdId") or ""),
            "subType": str(f.get("subType") or ""),
        })
    out.sort(key=lambda r: r["ts"])
    return out


# ---------------------------------------------------------------- 归因
def classify(rec: dict) -> str:
    """按模块归类。

    优先级：商品合约 → macro；其余按 clOrdId 前缀判断。
    归因链必须完整，"other" 非零说明有未覆盖的下单路径。
    """
    if rec["inst"] in MACRO_INSTS:
        return "macro"
    cid = rec["clOrdId"]
    if cid.startswith("S"):
        return "auto_short"
    if cid.startswith("B"):
        return "bounce"
    if cid.startswith("T"):
        return "trend"
    if cid.startswith("O"):
        return "close-leg"                   # 平仓腿，不参与模块归因
    return "other"


def group_by(recs: list[dict], keyf) -> dict:
    g = collections.defaultdict(lambda: {"n": 0, "notional": 0.0,
                                         "gross": 0.0, "fee": 0.0})
    for r in recs:
        k = keyf(r)
        a = g[k]
        a["n"] += 1
        a["notional"] += r["notional"]
        a["gross"] += r["pnl"]
        a["fee"] += r["fee"]
    for a in g.values():
        a["net"] = a["gross"] + a["fee"]
        a["gross_pct"] = (a["gross"] / a["notional"]) if a["notional"] else 0.0
    return g


def detect_manual(recs: list[dict], equity: float, max_lev: float = 10.0,
                  pos_max: float = 0.12) -> list[dict]:
    """疑似人工单：单笔名义额超出「程序可能下的上限」。

    程序单上限 ≈ 权益 × 单仓上限 × 最大杠杆。
    超过这个值的不可能是程序下的 —— 注意不要用「无 clOrdId」判断，
    多数程序根本不设 clOrdId（见 docs/lessons.md 第 12 条）。
    """
    cap = equity * pos_max * max_lev
    hits = collections.defaultdict(lambda: {"n": 0, "notional": 0.0,
                                            "pnl": 0.0, "fee": 0.0})
    for r in recs:
        if r["notional"] > cap and r["pnl"] != 0:
            a = hits[r["inst"]]
            a["n"] += 1
            a["notional"] += r["notional"]
            a["pnl"] += r["pnl"]
            a["fee"] += r["fee"]
    return [dict(inst=k, **v, net=v["pnl"] + v["fee"])
            for k, v in sorted(hits.items(), key=lambda kv: kv[1]["pnl"])]


# ---------------------------------------------------------------- 报告
def fmt_table(title: str, g: dict, total_notional: float = 0.0) -> str:
    lines = ["", title, "-" * 78,
             "  %-14s %5s %12s %11s %10s %11s"
             % ("group", "n", "notional", "gross", "fee", "net")]
    tg = tf = tn = 0.0
    cnt = 0
    for k, a in sorted(g.items(), key=lambda kv: kv[1]["net"]):
        lines.append("  %-14s %5d %12.1f %+11.4f %+10.4f %+11.4f"
                     % (k, a["n"], a["notional"], a["gross"], a["fee"], a["net"]))
        tg += a["gross"]
        tf += a["fee"]
        tn += a["notional"]
        cnt += a["n"]
    lines.append("  %-14s %5d %12.1f %+11.4f %+10.4f %+11.4f"
                 % ("TOTAL", cnt, tn, tg, tf, tg + tf))
    if tn:
        lines.append("  手续费/名义额 = %.4f%%   毛利/名义额 = %.4f%%"
                     % (tf / tn * 100, tg / tn * 100))
        lines.append("  往返门槛 %.4f%% → 毛利%s门槛"
                     % (ROUND_TRIP_FEE * 100,
                        "高于" if (tg / tn) > ROUND_TRIP_FEE else "低于"))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="实盘归因审计（只读）")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", default="")
    ap.add_argument("--equity", type=float, default=0.0,
                    help="当前权益；不给就查账户")
    ap.add_argument("--exclude-inst", default="",
                    help="剔除品种，逗号分隔，例如 MEME-USDT-SWAP")
    args = ap.parse_args()

    print("=" * 78)
    print("拉取最近 %d 天成交 ..." % args.days)
    raw = fetch_fills(args.days)
    ct = ctval_map()
    recs = normalize(raw, ct)
    print("  成交 %d 笔" % len(recs))
    if not recs:
        return 0

    # 权益
    eq = args.equity
    if eq <= 0:
        try:
            bal = request("GET", "/api/v5/account/balance")
            d = (bal.get("data") or [{}])[0]
            eq = float(d.get("totalEq") or 0)
        except Exception:                     # noqa: BLE001
            eq = 0.0
    if eq > 0:
        notional_sum = sum(r["notional"] for r in recs)
        print("  当前权益 %.4f，名义额合计 %.1f" % (eq, notional_sum))
        print("  换手率 = %.0f 倍权益（%d 天）"
              % (notional_sum / eq, args.days))

    # 1. 按模块
    print(fmt_table("一、按模块", group_by(recs, classify)))

    # 2. 按品种
    g_inst = group_by(recs, lambda r: r["inst"])
    print(fmt_table("二、按品种", g_inst))

    # 3. 疑似人工单
    print()
    print("三、疑似人工单（单笔名义额 > 权益 × 12% × 10）")
    print("-" * 78)
    if eq <= 0:
        print("  跳过：拿不到权益")
        accidents = []
    else:
        accidents = detect_manual(recs, eq)
        if not accidents:
            print("  未发现")
        for a in accidents:
            print("  %-16s %4d 笔 名义 %10.1f  损益 %+9.4f  费 %+8.4f  净 %+9.4f"
                  % (a["inst"], a["n"], a["notional"], a["pnl"],
                     a["fee"], a["net"]))

    # 4. 剔除事故
    bad = {a["inst"] for a in accidents}
    clean = [r for r in recs if r["inst"] not in bad]
    if bad:
        print(fmt_table("四、剔除事故品种后", group_by(clean, classify)))

    # 5. 剔除单品种
    excl = {x.strip() for x in args.exclude_inst.split(",") if x.strip()}
    if excl:
        filt = [r for r in clean if r["inst"] not in excl]
        print(fmt_table("五、再剔除 %s" % ", ".join(sorted(excl)),
                        group_by(filt, classify)))

    # 6. 利润集中度
    print()
    print("六、利润集中度（谁在赚钱）")
    print("-" * 78)
    pos = [(k, v) for k, v in g_inst.items() if v["gross"] > 0]
    total_pos = sum(v["gross"] for _k, v in pos)
    if total_pos > 0:
        for k, v in sorted(pos, key=lambda kv: -kv[1]["gross"])[:8]:
            print("  %-16s %+9.4f  %5.1f%%"
                  % (k, v["gross"], v["gross"] / total_pos * 100))
        top = sorted(pos, key=lambda kv: -kv[1]["gross"])[0]
        if top[1]["gross"] / total_pos > 0.5:
            print()
            print("  警告：%s 一个品种占全部正毛利的 %.0f%%。"
                  % (top[0], top[1]["gross"] / total_pos * 100))
            print("        这种集中度不能当作策略有效的证据。")
    else:
        print("  没有任何品种毛利为正")

    # 7. 按周
    print()
    print("七、按周趋势（看稳定性，不只看总额）")
    print("-" * 78)

    def week_of(r):
        t = datetime.fromtimestamp(r["ts"] / 1000).isocalendar()
        return "W%02d" % t[1]

    gw = group_by(recs, week_of)
    for k, a in sorted(gw.items()):
        bar = "#" * min(40, int(abs(a["net"]) * 400))
        print("  %-5s %4d 笔  净 %+8.4f  %s" % (k, a["n"], a["net"], bar))

    # 导出
    if args.json:
        blob = {
            "days": args.days,
            "equity": eq,
            "n_fills": len(recs),
            "by_module": {k: dict(v) for k, v in group_by(recs, classify).items()},
            "by_inst": {k: dict(v) for k, v in g_inst.items()},
            "suspected_manual": accidents,
            "by_week": {k: dict(v) for k, v in gw.items()},
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(blob, f, ensure_ascii=False, indent=2)
        print("\n已写入 %s" % args.json)

    print()
    print("=" * 78)
    print("看完数字之后，请回答三个问题（docs/lessons.md 第 10、11 条）：")
    print("  1. 剔掉事故之后，剩下的窗口是什么样？")
    print("  2. 正利润里，最大单一来源占多少？")
    print("  3. 毛利/名义额 是否高于往返手续费？")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
