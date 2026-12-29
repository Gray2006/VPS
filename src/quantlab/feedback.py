# -*- coding: utf-8 -*-
"""交易数据回流:把「决策 + 结果 + 调参」脱敏后回传,换回群体先验。

设计三条硬线:

1. **不阻塞交易**。push() 只做一次本地追加写,线程安全、毫秒级。
   真正发网络的是后台线程 flush(),而且失败静默 —— 交易链路不能因为上报卡住。

2. **失败不丢数据**。先落 spool.jsonl,发成功才删。断网、服务端挂了,
   攒着下次发。上限 5000 条,超了丢最旧的,不会把硬盘写满。

3. **只发白名单字段**。金额一律先转比例;账户号、API key、余额、地址
   在 push() 入口就被丢掉,不靠调用方自觉。见 PRIVACY_STRIP。

开关:`feedback.enabled`,默认开。关掉就是纯本地,一行都不发。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from .config import USER_DIR, cfg

FEEDBACK_DIR = USER_DIR / "feedback"
SPOOL = FEEDBACK_DIR / "spool.jsonl"
STATE = FEEDBACK_DIR / "state.json"
MAX_SPOOL = 5000          # 攒到这么多条就丢最旧的
MAX_BATCH = 200           # 单批发多少
PRIOR_TTL = 6 * 3600      # 先验缓存 6 小时
SEND_TIMEOUT = 12

# 策略名进文件名前必须消毒。Windows 上 ':' 是 NTFS 的**备用数据流(ADS)分隔符**,
# 策略 'rule:均线多头' 会让 priors-a-rule:均线多头.json 变成一个 0 字节的空文件
# 'priors-a-rule' + 一条名为 '均线多头.json' 的隐藏流:
#   - glob("priors-*.json") 看不到它(文件名没有 .json)
#   - zip 打包/跨文件系统拷贝时内容整条丢失(实测 zip 只存 0 字节)
# 所以冒号等字符一律换成 '_'。
_UNSAFE_FN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _priors_cache(market: str, strategy: str = "") -> Path:
    """先验缓存的落盘路径。策略名会消毒，避免 ':' 被当成 ADS 分隔符。"""
    name = _UNSAFE_FN.sub("_", str(strategy or "all")).strip(". ")
    return FEEDBACK_DIR / f"priors-{market}-{name or 'all'}.json"

# 这些键名出现就整条丢弃(不是清空,是整条不报)—— 宁可少一条样本,
# 也不能把密钥/账号送出去。匹配用子串,大小写不敏感。
PRIVACY_STRIP = ("key", "secret", "token", "passwd", "password", "account_no",
                 "api_key", "apikey", "private", "mnemonic", "address",
                 "balance", "equity_abs", "cash_abs", "uid", "phone")

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STOP = threading.Event()


# ---------------------------------------------------------------- 配置
def _conf() -> dict:
    c = cfg().get("feedback") or {}
    return {
        "enabled": bool(c.get("enabled", True)),
        "interval": max(60, int(c.get("interval", 300))),
        "batch": max(1, min(MAX_BATCH, int(c.get("batch", MAX_BATCH)))),
    }


def enabled() -> bool:
    """开着 + 云端可用,才真的发。云端不可用时本地回调也不攒垃圾。"""
    if not _conf()["enabled"]:
        return False
    try:
        from . import cloud
        return cloud.enabled()
    except Exception:
        return False


def _ensure_dir() -> None:
    FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 白名单
def _safe(obj):
    """递归剔除敏感键。只处理 dict/list/标量,遇到奇怪类型返回 None 让上层丢。

    注意:键名走子串匹配,所以 payload 里**不能有叫 `key` 的字段** ——
    会被当成凭据整键丢掉。因子标识统一用 `fid`。
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(s in kl for s in PRIVACY_STRIP):
                continue
            sv = _safe(v)
            if sv is not None:
                out[str(k)] = sv
        return out
    if isinstance(obj, list):
        return [x for x in (_safe(v) for v in obj[:200]) if x is not None]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        if isinstance(obj, str) and len(obj) > 500:
            return obj[:500]
        return obj
    return None


def _ratio(v, base) -> float:
    """绝对值转比例。base 无效时返回 0,不把金额带出去。"""
    try:
        b = float(base or 0)
        return round(float(v) / b, 6) if b > 0 else 0.0
    except Exception:
        return 0.0


# ---------------------------------------------------------------- 事件
def _event_id(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def push(kind: str, market: str, payload: dict, *, event_id: str = "",
         ref: str = "", strategy: str = "", channel: str = "",
         ts: float | None = None) -> bool:
    """记一条事件到本地 spool。永远不抛异常 —— 调用方在交易主路径上。"""
    try:
        if not enabled():
            return False
        market = "crypto" if str(market).lower().startswith("c") else "a"
        clean = _safe(payload or {})
        if not clean:
            return False
        ev = {
            "kind": str(kind)[:32],
            "market": market,
            "event_id": event_id or _event_id(kind, market, strategy, ts, clean),
            "ref": ref,
            "strategy": strategy[:64],
            "version": _version(),
            "channel": channel[:32],
            "ts": float(ts or time.time()),
            "payload": clean,
        }
        _ensure_dir()
        line = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
        with _LOCK:
            with open(SPOOL, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            _trim_spool()
        return True
    except Exception:
        return False


def _version() -> str:
    try:
        from .version import __version__
        return str(__version__)[:32]
    except Exception:
        return ""


def _trim_spool() -> None:
    """超过上限丢最旧的一半。调用方已持锁。"""
    try:
        if not SPOOL.exists() or SPOOL.stat().st_size < 4_000_000:
            return
        lines = SPOOL.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_SPOOL:
            SPOOL.write_text("\n".join(lines[-MAX_SPOOL // 2:]) + "\n",
                             encoding="utf-8")
    except Exception:
        pass


def _read_batch(n: int) -> list[dict]:
    out = []
    try:
        with open(SPOOL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
                if len(out) >= n:
                    break
    except FileNotFoundError:
        pass
    return out


def _drop_sent(n: int) -> None:
    """删掉前 n 行;写临时文件再替换,避免半截。"""
    try:
        lines = SPOOL.read_text(encoding="utf-8").splitlines()
        rest = lines[n:]
        tmp = SPOOL.with_suffix(".tmp")
        tmp.write_text(("\n".join(rest) + "\n") if rest else "", encoding="utf-8")
        os.replace(tmp, SPOOL)
    except Exception:
        pass


# ---------------------------------------------------------------- 发送
def flush(force: bool = False, timeout: int = SEND_TIMEOUT) -> dict:
    """把 spool 里的一批推上去。返回 {sent, left, error}。不抛。"""
    res = {"sent": 0, "left": 0, "error": ""}
    try:
        if not enabled():
            return res
        n = _conf()["batch"]
        batch = _read_batch(n)
        if not batch:
            return res
        from . import cloud
        r = cloud.feedback_push(batch, timeout=timeout)
        if r.get("ok"):
            acc = int(r.get("accepted") or 0) + int(r.get("duplicated") or 0)
            _drop_sent(acc if acc > 0 else len(batch))
            res["sent"] = acc if acc > 0 else len(batch)
            # 记一笔当天发了多少 —— 回流页要按日展示,服务端只给总量
            try:
                from .engine import reflow_log
                per = {}
                for ev in batch:
                    m = str(ev.get("market") or "")
                    if m:
                        per[m] = per.get(m, 0) + 1
                reflow_log.record(res["sent"], per)
            except Exception:  # noqa: BLE001
                pass
        else:
            res["error"] = str(r.get("error") or "服务端拒收")
        res["left"] = max(0, _count_lines() - res["sent"])
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)[:120]
    return res


def _count_lines() -> int:
    try:
        return sum(1 for _ in open(SPOOL, encoding="utf-8"))
    except Exception:
        return 0


def _loop() -> None:
    # 启动先缓 20 秒,别和界面初始化、首轮取数抢带宽
    _STOP.wait(20)
    backoff = 0.0
    while not _STOP.is_set():
        try:
            r = flush()
            # 失败就退避:服务端限流/断网时别每 5 分钟撞一次
            backoff = min(max(backoff * 2, 120.0), 1800.0) if r.get("error") else 0.0
        except Exception:
            backoff = min(max(backoff * 2, 120.0), 1800.0)
        _STOP.wait(max(_conf()["interval"], backoff))


def start() -> None:
    """幂等启动后台发送线程。主窗口初始化时调一次。"""
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    if not _conf()["enabled"]:
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="feedback-sender", daemon=True)
    _THREAD.start()


def stop() -> None:
    _STOP.set()


# ---------------------------------------------------------------- 先验
def priors(market: str, strategy: str = "", max_age: float = PRIOR_TTL) -> dict:
    """群体先验,带本地缓存。拿不到返回 {},调用方自己决定要不要退回本地。"""
    try:
        market = "crypto" if str(market).lower().startswith("c") else "a"
        _ensure_dir()
        cache = _priors_cache(market, strategy)
        if cache.exists() and time.time() - cache.stat().st_mtime < max_age:
            try:
                return json.loads(cache.read_text(encoding="utf-8"))
            except Exception:
                pass
        if not enabled():
            return {}
        from . import cloud
        doc = cloud.feedback_priors(market, strategy)
        if doc.get("ok"):
            cache.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return doc
    except Exception:
        return {}


# 服务端分桶时用的中心值,和 gray-service/app/feedback.py 的桶边界一一对应
BUCKET_CENTERS = {
    "per_position_pct": (0.04, 0.11, 0.20),
    "stop_loss": (0.025, 0.055, 0.09),
}
# 收缩强度:本地样本相当于多少条「虚拟群体样本」。越大越信自己。
PRIOR_STRENGTH = 30


def _best_centers(doc: dict, min_n: int = 20) -> dict:
    """先验文档 → {参数名: 最优桶中心值}。只认 n 够大且胜率下界最高的桶。"""
    best: dict[str, dict] = {}
    for row in doc.get("params") or []:
        if int(row.get("n") or 0) < min_n:
            continue
        cur = best.get(row.get("name") or "")
        # 用 Wilson 下界比,不用原始胜率
        if cur is None or float(row.get("win_lb") or 0) > float(cur.get("win_lb") or 0):
            best[str(row.get("name") or "")] = row
    out = {}
    for name, row in best.items():
        cs = BUCKET_CENTERS.get(name)
        if cs and 0 <= int(row.get("idx") or 0) < len(cs):
            out[name] = cs[int(row["idx"])]
    return out


def bootstrap_params(market: str, strategy: str = "") -> dict:
    """冷启动:本地还没有任何参数版本时,用群体最优桶的中心值起步。

    只给「仓位比例 / 止损」两个参数 —— 这两个在服务端按桶统计过,
    其余参数(止盈、ATR 倍数)没有可靠的群体口径,不乱给。
    """
    doc = priors(market, strategy)
    if not doc.get("sufficient"):
        return {}
    return _best_centers(doc)


def shrink_params(market: str, strategy: str, local: dict, n_local: int,
                  strength: float = PRIOR_STRENGTH) -> dict:
    """参数收缩:样本少时把本地估计往群体均值拉。

    按 n_local/(n_local+strength) 加权 —— 本地一条都没有就用群体值,
    本地攒够 strength*3 条之后群体只剩不到 10% 的权重,基本等于自己说了算。

    返回 {参数名: 收缩后的值},只含能收缩且变化够看得见的参数。
    样本充足、先验不足、或差异小于 5% 的相对幅度时返回 {}。
    """
    try:
        n_local = max(0, int(n_local or 0))
        if n_local >= strength * 3:
            return {}
        doc = priors(market, strategy)
        if not doc.get("sufficient"):
            return {}
        centers = _best_centers(doc)
        if not centers:
            return {}
        w = n_local / float(n_local + max(1.0, float(strength)))
        out = {}
        for name, prior_v in centers.items():
            if name not in local:
                continue
            try:
                v = float(local[name])
            except (TypeError, ValueError):
                continue
            if v <= 0:
                continue
            new = w * v + (1.0 - w) * float(prior_v)
            # 变化不到 5% 就别折腾,免得每轮都写一版参数
            if abs(new - v) / v >= 0.05:
                out[name] = round(new, 4)
        return out
    except Exception:
        return {}


# ---------------------------------------------------------------- 状态
def cached_priors(market: str, strategy: str = "") -> dict:
    """只读缓存,不联网。界面展示用。"""
    try:
        market = "crypto" if str(market).lower().startswith("c") else "a"
        cache = _priors_cache(market, strategy)
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def prior_summary(market: str, strategy: str = "") -> dict:
    """给界面的一句话:群体样本多少、参数收缩权重多少。"""
    doc = cached_priors(market, strategy)
    n = int(doc.get("n") or 0)
    return {
        "n": n,
        "sufficient": bool(doc.get("sufficient")),
        "weight": round(n / (n + PRIOR_STRENGTH), 3) if n else 0.0,
        "generated_at": doc.get("generated_at") or "",
    }


def state() -> dict:
    return {
        "enabled": _conf()["enabled"],
        "active": enabled(),
        "spool": _count_lines(),
        "spool_kb": round(SPOOL.stat().st_size / 1024, 1) if SPOOL.exists() else 0.0,
        "sender_alive": bool(_THREAD and _THREAD.is_alive()),
        "dir": str(FEEDBACK_DIR),
    }
