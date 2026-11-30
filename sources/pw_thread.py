"""
Playwright 专用线程：每个用到浏览器的采集器各占一个常驻线程。

为什么要有这个文件：

1. Playwright 的同步 API 不能在 asyncio 事件循环所在的线程里启动，否则直接抛
   "It looks like you are using Playwright Sync API inside the asyncio loop."
   ——采集被放到 async 接口或异步脚本里跑时就会这样。
2. 同步 API 的 Browser / Context / Page 也不能跨线程乱用，浏览器最好一个线程到底。
3. 一个线程里只能有一个 Playwright 实例：第二个 sync_playwright().start()
   会把上一个实例留在该线程的事件循环当成「正在运行的循环」，同样报上面那个错。
   所以是「每个采集器一个线程」，不是一个线程装两家。

用法（在采集器模块里）：

    from .pw_thread import Runner
    _RUNNER = Runner("pw-cscb")

    def fetch_list(*args, **kwargs):
        return _RUNNER.run(lambda: _fetch_list_impl(*args, **kwargs))
"""

import itertools
import queue
import threading
import traceback

_SEQ = itertools.count(1)


class Runner:
    """把一个常驻线程包起来，任务丢进去排队，结果回传调用方线程。"""

    def __init__(self, name=None):
        self.name = name or f"playwright-{next(_SEQ)}"
        self._queue = queue.Queue()
        self._worker = None
        self._lock = threading.Lock()

    def _worker_main(self):
        while True:
            fn, box, done = self._queue.get()
            try:
                box["result"] = fn()
            except BaseException as exc:      # 异常原样带回调用线程
                box["error"] = exc
                box["traceback"] = traceback.format_exc()
            finally:
                done.set()

    def _ensure_worker(self):
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_main, name=self.name, daemon=True
                )
                self._worker.start()
            return self._worker

    def run(self, fn):
        """
        在专用线程里执行 fn 并返回结果。

        已经在那个线程里（比如 fetch_list 内部又调了别的浏览器动作）时直接就地执行，
        避免自己等自己造成死锁。
        """
        worker = self._ensure_worker()

        if threading.current_thread() is worker:
            return fn()

        box = {}
        done = threading.Event()
        self._queue.put((fn, box, done))
        done.wait()

        if "error" in box:
            raise box["error"]
        return box["result"]
