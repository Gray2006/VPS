"""无界面跑量化引擎(纸面撮合), 用于长期验证策略。

不依赖 GUI, 可以当守护进程挂着。结果写 data/ 下的快照和净值,
下次打开软件的量化页就能看到历史。

  python -m quantlab.crypto.run_daemon            # 常驻
  python -m quantlab.crypto.run_daemon --once     # 只跑一轮
  python -m quantlab.crypto.run_daemon --loop 300 # 自定义间隔(秒)
"""
from __future__ import annotations

import argparse
import sys
import time
import traceback


def main() -> int:
    ap = argparse.ArgumentParser(description="量化引擎无界面守护")
    ap.add_argument("--account", default="crypto")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", type=int, default=0, help="秒; 0 表示用配置里的 interval_s")
    a = ap.parse_args()

    from ..config import cfg
    from .engine import CryptoEngine

    interval = a.loop or int((cfg().get("crypto_quant") or {}).get("interval_s") or 300)
    print(f"量化引擎守护启动 account={a.account} interval={interval}s", flush=True)

    if a.once:
        try:
            eng = CryptoEngine(a.account)
            r = eng.run_once()
            print(f"一轮完成: {r}", flush=True)
            return 0
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return 1

    while True:
        t0 = time.time()
        try:
            eng = CryptoEngine(a.account)
            r = eng.run_once()
            eq = (r.get("account") or {}).get("equity")
            pos = len(r.get("positions") or [])
            print(f"[{time.strftime('%H:%M:%S')}] 权益 {eq} 持仓 {pos} "
                  f"轮次 {r.get('round')}", flush=True)
        except Exception:  # noqa: BLE001
            print(f"[{time.strftime('%H:%M:%S')}] 出错", flush=True)
            traceback.print_exc()
        time.sleep(max(30, interval - (time.time() - t0)))


if __name__ == "__main__":
    sys.exit(main())
