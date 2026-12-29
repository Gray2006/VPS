# -*- coding: utf-8 -*-
"""加密量化独立库:和 A 股的 quantlab.db 完全分开,一个文件 crypto.db。

为什么独立:
  * A 股库的 orders/positions 是整数股、T+1、人民币口径;加密是小数量、T+0、USDT
  * 两边表结构混在一起,以后任何一次迁移都要同时考虑两套语义,必炸
  * 备份/清空/换账户也只动这一个文件

所有表名以 cq_ 开头,一眼看出属于加密量化。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from ..config import DATA_DIR

DB_PATH = DATA_DIR / "crypto.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cq_accounts (
    name         TEXT PRIMARY KEY,
    initial_cash REAL NOT NULL DEFAULT 100000,
    created_at   REAL,
    note         TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cq_positions (
    account    TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    qty        REAL NOT NULL DEFAULT 0,
    cost       REAL NOT NULL DEFAULT 0,     -- 含手续费的单位成本
    peak       REAL NOT NULL DEFAULT 0,     -- 持仓期间最高价(追踪止损用)
    dir        INTEGER NOT NULL DEFAULT 1,  -- 1=多 -1=空
    margin     REAL NOT NULL DEFAULT 0,     -- 占用保证金(含杠杆)
    opened_at  REAL,
    updated_at REAL,
    PRIMARY KEY (account, symbol)
);

CREATE TABLE IF NOT EXISTS cq_orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    account     TEXT NOT NULL DEFAULT 'default',
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,              -- buy / sell
    otype       TEXT NOT NULL DEFAULT 'market',
    price       REAL NOT NULL DEFAULT 0,    -- 限价单的挂单价;市价单填参考价
    qty         REAL NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'submitted',
    filled_price REAL,
    filled_qty  REAL DEFAULT 0,
    fee         REAL DEFAULT 0,
    strategy    TEXT DEFAULT '',
    signal      REAL,
    remark      TEXT DEFAULT '',
    meta        TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_cq_ord ON cq_orders(account, ts);

CREATE TABLE IF NOT EXISTS cq_equity (
    account TEXT NOT NULL,
    ts      REAL NOT NULL,
    equity  REAL NOT NULL,
    cash    REAL NOT NULL,
    PRIMARY KEY (account, ts)
);

CREATE TABLE IF NOT EXISTS cq_kv (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at REAL
);

-- 决策记忆:每下一单记一条,事后回填这笔赚没赚
CREATE TABLE IF NOT EXISTS cq_decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    account    TEXT NOT NULL DEFAULT 'default',
    strategy   TEXT NOT NULL DEFAULT '',
    symbol     TEXT NOT NULL,
    action     TEXT NOT NULL,
    qty        REAL NOT NULL DEFAULT 0,
    price      REAL NOT NULL DEFAULT 0,
    strength   REAL NOT NULL DEFAULT 0,
    market     TEXT DEFAULT '',
    params     TEXT DEFAULT '{}',
    outcome    REAL,
    outcome_at REAL,
    tries      INTEGER NOT NULL DEFAULT 0,
    dropped    INTEGER NOT NULL DEFAULT 0,
    note       TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_cq_dec ON cq_decisions(account, strategy, ts);

-- 参数版本:每次调参留痕,能追到是哪批数据改的
CREATE TABLE IF NOT EXISTS cq_versions (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    account  TEXT NOT NULL DEFAULT 'default',
    strategy TEXT NOT NULL DEFAULT '',
    params   TEXT NOT NULL DEFAULT '{}',
    reason   TEXT DEFAULT '',
    score    REAL,
    n        INTEGER NOT NULL DEFAULT 0
);

-- 预测记忆:每轮给每币一个方向判断,到期判对错
CREATE TABLE IF NOT EXISTS cq_predictions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    bar_ts      REAL NOT NULL DEFAULT 0,   -- 预测依据的最后一根 K 线时间
    account     TEXT NOT NULL DEFAULT 'default',
    symbol      TEXT NOT NULL,
    horizon     INTEGER NOT NULL DEFAULT 24,
    prob_up     REAL,
    prob_flat   REAL,
    prob_down   REAL,
    verdict     TEXT DEFAULT '',
    strength    REAL,
    factors     TEXT NOT NULL DEFAULT '[]',
    ref_price   REAL,
    actual_ret  REAL,
    actual_dir  TEXT,
    correct     INTEGER,
    reviewed_at REAL
);
CREATE INDEX IF NOT EXISTS ix_cq_pred ON cq_predictions(account, symbol, bar_ts);
CREATE INDEX IF NOT EXISTS ix_cq_pred_due ON cq_predictions(correct, bar_ts);
"""


class CryptoStore:
    """每线程一个连接。WAL + timeout,和 A 股 Store 同一套做法。"""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._ready = False
        self._lock = threading.Lock()
        self._init()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=15)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    def _init(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.conn as c:
                c.executescript(_SCHEMA)
                self._migrate(c)
            self._ready = True

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """老库补列:peak 是后加的(追踪止损),dir/margin 是做空和杠杆后加的。"""
        cols = {r[1] for r in c.execute("PRAGMA table_info(cq_positions)").fetchall()}
        if cols and "peak" not in cols:
            c.execute("ALTER TABLE cq_positions ADD COLUMN peak REAL NOT NULL DEFAULT 0")
        if cols and "dir" not in cols:
            c.execute("ALTER TABLE cq_positions ADD COLUMN dir INTEGER NOT NULL DEFAULT 1")
        if cols and "margin" not in cols:
            # 老持仓都是全款买的,保证金 = 成本额
            c.execute("ALTER TABLE cq_positions ADD COLUMN margin REAL NOT NULL DEFAULT 0")
            c.execute("UPDATE cq_positions SET margin = qty * cost WHERE margin = 0")

    def checkpoint(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass

    # ------------------------------------------------------------ 账户
    def ensure_account(self, name: str, initial_cash: float = 100000.0) -> None:
        with self.conn as c:
            c.execute("INSERT OR IGNORE INTO cq_accounts(name, initial_cash, created_at) "
                      "VALUES(?,?,?)", (name, float(initial_cash), time.time()))

    def account_info(self, name: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM cq_accounts WHERE name=?", (name,)).fetchone()
        return dict(row) if row else {}

    def accounts(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cq_accounts ORDER BY created_at").fetchall()]

    def reset_account(self, name: str, initial_cash: float) -> None:
        with self.conn as c:
            c.execute("DELETE FROM cq_positions WHERE account=?", (name,))
            c.execute("DELETE FROM cq_equity WHERE account=?", (name,))
            c.execute("UPDATE cq_accounts SET initial_cash=?, created_at=? WHERE name=?",
                      (float(initial_cash), time.time(), name))

    # ------------------------------------------------------------ 持仓
    def positions(self, account: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cq_positions WHERE account=? AND qty>0 ORDER BY symbol",
            (account,)).fetchall()]

    def upsert_position(self, account: str, symbol: str, qty: float,
                        cost: float, opened_at: float | None = None,
                        peak: float = 0.0, dir: int = 1,
                        margin: float = 0.0) -> None:
        now = time.time()
        with self.conn as c:
            if qty <= 0:
                c.execute("DELETE FROM cq_positions WHERE account=? AND symbol=?",
                          (account, symbol))
                return
            row = c.execute("SELECT opened_at, peak FROM cq_positions "
                            "WHERE account=? AND symbol=?",
                            (account, symbol)).fetchone()
            opened = float(row["opened_at"]) if row and row["opened_at"] else (opened_at or now)
            old_peak = float(row["peak"] or 0) if row else 0.0
            peak = max(old_peak, float(peak or 0))
            c.execute(
                "INSERT INTO cq_positions(account,symbol,qty,cost,peak,dir,margin,"
                "opened_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account,symbol) DO UPDATE SET "
                "qty=excluded.qty, cost=excluded.cost, peak=excluded.peak, "
                "dir=excluded.dir, margin=excluded.margin, "
                "opened_at=excluded.opened_at, updated_at=excluded.updated_at",
                (account, symbol, float(qty), float(cost), peak, int(dir),
                 float(margin), opened, now))

    def clear_positions(self, account: str) -> None:
        with self.conn as c:
            c.execute("DELETE FROM cq_positions WHERE account=?", (account,))

    # ------------------------------------------------------------ 订单
    def insert_order(self, rec: dict) -> int:
        keys = ("ts account symbol side otype price qty status filled_price "
                "filled_qty fee strategy signal remark meta").split()
        with self.conn as c:
            cur = c.execute(
                f"INSERT INTO cq_orders({','.join(keys)}) VALUES({','.join('?' * len(keys))})",
                tuple(rec.get(k) for k in keys))
            return int(cur.lastrowid or 0)

    def update_order(self, oid: int, **kw) -> None:
        if not kw:
            return
        sets = ", ".join(f"{k}=?" for k in kw)
        with self.conn as c:
            c.execute(f"UPDATE cq_orders SET {sets} WHERE id=?", (*kw.values(), int(oid)))

    def orders(self, account: str, limit: int = 200, since: float | None = None) -> list[dict]:
        sql = "SELECT * FROM cq_orders WHERE account=?"
        args: list = [account]
        if since:
            sql += " AND ts>=?"
            args.append(float(since))
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def pending_orders(self, account: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cq_orders WHERE account=? AND status IN ('submitted','partial') "
            "ORDER BY id", (account,)).fetchall()]

    # ------------------------------------------------------------ 净值
    def total_fee(self, account: str) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(fee),0) FROM cq_orders WHERE account=?",
            (account,)).fetchone()
        return float(row[0] or 0) if row else 0.0

    def closed_decisions(self, account: str, limit: int = 1000) -> list[dict]:
        """已回填收益的决策,给绩效指标用。"""
        rows = self.conn.execute(
            "SELECT symbol, action, outcome, ts FROM cq_decisions "
            "WHERE account=? AND outcome IS NOT NULL ORDER BY ts DESC LIMIT ?",
            (account, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def add_equity(self, account: str, ts: float, equity: float, cash: float) -> None:
        """按 10 分钟落点:同一桶覆盖,既不会每分钟一行撑爆表,
        也不会像按小时落点那样「跑的轮次少时曲线只有一两个点」。"""
        bucket = float(int(ts // 600) * 600)
        with self.conn as c:
            c.execute("DELETE FROM cq_equity WHERE account=? AND ts>=? AND ts<?",
                      (account, bucket, bucket + 600))
            c.execute("INSERT OR REPLACE INTO cq_equity(account,ts,equity,cash) "
                      "VALUES(?,?,?,?)", (account, bucket, float(equity), float(cash)))

    def equity_curve(self, account: str, limit: int = 2000) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM cq_equity WHERE account=? ORDER BY ts DESC LIMIT ?",
            (account, int(limit))).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------ KV
    def get(self, key: str, default=None):
        import json
        row = self.conn.execute("SELECT value FROM cq_kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def set(self, key: str, value) -> None:
        import json
        with self.conn as c:
            c.execute("INSERT OR REPLACE INTO cq_kv(key,value,updated_at) VALUES(?,?,?)",
                      (key, json.dumps(value, ensure_ascii=False), time.time()))

    # ------------------------------------------------------------ 统计
    def stats(self) -> dict:
        out = {"size_mb": 0.0}
        try:
            out["size_mb"] = round(self.path.stat().st_size / 1e6, 2)
        except Exception:
            pass
        for t in ("cq_orders", "cq_positions", "cq_decisions", "cq_predictions",
                  "cq_equity", "cq_versions"):
            try:
                out[t] = int(self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except Exception:
                pass
        return out


_STORE: CryptoStore | None = None
_STORE_LOCK = threading.Lock()


def store(path: Path | str | None = None) -> CryptoStore:
    """单例。双检锁 —— UI 线程和调度线程同时首次调用会建两个库。"""
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                _STORE = CryptoStore(path)
    return _STORE
