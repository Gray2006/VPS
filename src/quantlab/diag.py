# -*- coding: utf-8 -*-
"""诊断设施:让「pythonw 下无声死掉」这件事留下证据。

背景(2026-11-27):用 pythonw 启动时 `sys.stdout` / `sys.stderr` 都是 `None`。
任何 `print(...)` 都会抛 `RuntimeError: lost sys.stdout`;`traceback.print_exc()`
则干脆什么都不输出。结果是窗口一闪就没了,连一行日志都留不下。

这里做三件事:
1. `install_stdio_fallback()` —— 把 None 的 stdout/stderr 换成写文件的对象,
   从根上堵掉「一句 print 弄死整个进程」。
2. `install_crash_hooks()` —— faulthandler(抓原生崩溃)+ sys.excepthook
   + threading.excepthook,统一写 logs/crash.log。
3. `breadcrumb()` —— 启动阶段打点,下一次消失能看出死在哪一步。

所有函数都保证不抛异常:诊断设施自己崩了就失去意义了。
"""
from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

_MAX_LOG = 512 * 1024          # 单个日志超过这个大小就截断,只留尾巴
_KEEP = 96 * 1024              # 截断后保留的字节数

# faulthandler 要一直握着文件对象,否则会被回收、崩溃时写不出来
_fault_file = None


def logs_dir() -> Path:
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__)
    d = base.resolve().parent.parent / "logs"      # quantlab/diag.py -> 仓库根/logs
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        try:
            d = Path(os.getcwd()) / "logs"
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            return Path(os.getcwd())
    return d


def _trim(path: Path) -> None:
    """日志只管长不管删不行,超过上限就砍掉前半。"""
    try:
        if path.stat().st_size <= _MAX_LOG:
            return
        data = path.read_bytes()[-_KEEP:]
        # 从第一个换行处切,避免留下半行
        cut = data.find(b"\n")
        if 0 <= cut < len(data) - 1:
            data = data[cut + 1:]
        path.write_bytes(data)
    except Exception:
        pass


def _append(name: str, line: str) -> None:
    try:
        p = logs_dir() / name
        with open(p, "a", encoding="utf-8", errors="replace") as f:
            f.write(line)
        _trim(p)
    except Exception:
        pass


class _FileStream:
    """顶替 pythonw 下为 None 的 stdout/stderr:写进文件,不再抛异常。"""

    def __init__(self, path: Path):
        self._path = path

    def write(self, s):
        try:
            with open(self._path, "a", encoding="utf-8", errors="replace") as f:
                f.write(s)
        except Exception:
            pass
        return len(s) if isinstance(s, str) else 0

    def writelines(self, seq):
        for s in seq:
            self.write(s)

    def flush(self):
        pass

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("no fileno")

    @property
    def encoding(self):
        return "utf-8"

    @property
    def errors(self):
        return "replace"

    @property
    def buffer(self):
        return self


def install_stdio_fallback() -> None:
    """pythonw 下 stdout/stderr 是 None,换成写文件的,顺带把输出留下来。

    已经在控制台里跑(有真的 stdout)就什么都不做。
    """
    try:
        d = logs_dir()
        if sys.stdout is None:
            sys.stdout = _FileStream(d / "stdout.log")
        if sys.stderr is None:
            sys.stderr = _FileStream(d / "stderr.log")
    except Exception:
        pass


def _fmt_exc(exc_type, exc, tb, where: str) -> str:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    head = [
        "=" * 70,
        f"{ts}  [{where}]  pid={os.getpid()}",
        f"python={sys.version.splitlines()[0]}",
        f"exe={sys.executable}",
        f"argv={sys.argv}",
        f"cwd={os.getcwd()}",
        "-" * 70,
    ]
    body = "".join(traceback.format_exception(exc_type, exc, tb))
    return "\n".join(head) + "\n" + body + "\n"


def write_crash(exc_type, exc, tb, where: str = "uncaught") -> None:
    try:
        text = _fmt_exc(exc_type, exc, tb, where)
    except Exception:
        text = f"crash hook 自身出错: {where}\n"
    _append("crash.log", text)
    # 有真控制台的话也照常打一份
    try:
        if sys.stderr is not None and not isinstance(sys.stderr, _FileStream):
            sys.stderr.write(text)
    except Exception:
        pass


def install_crash_hooks() -> None:
    """faulthandler + 两个 excepthook。必须在建 QApplication 之前调。"""
    global _fault_file
    try:
        import faulthandler
        if _fault_file is None:
            _fault_file = open(logs_dir() / "crash.log", "a",
                               encoding="utf-8", errors="replace", buffering=1)
        faulthandler.enable(file=_fault_file, all_threads=True)
    except Exception:
        pass

    try:
        sys.excepthook = lambda t, e, tb: write_crash(t, e, tb, "main-thread")
    except Exception:
        pass

    try:
        import threading

        def _thread_hook(args):        # noqa: ANN001
            if args.exc_type is SystemExit:
                return
            write_crash(args.exc_type, args.exc_value, args.exc_traceback,
                        f"thread:{getattr(args.thread, 'name', '?')}")

        threading.excepthook = _thread_hook
    except Exception:
        pass


def breadcrumb(stage: str) -> None:
    """启动打点。正常启动一轮下来十几行,不占地方。"""
    _append("startup.log", f"{time.strftime('%H:%M:%S')} [{os.getpid()}] {stage}\n")


def warn(msg: str) -> None:
    """给「本来想 print 到 stderr」的地方用:有 stderr 就往那写,没有就落文件。"""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
    try:
        if sys.stderr is not None and not isinstance(sys.stderr, _FileStream):
            sys.stderr.write(line)
            return
    except Exception:
        pass
    _append("gui-warn.log", line)
