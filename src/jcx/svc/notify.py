"""systemd sd_notify 机制层（NOTIFY_SOCKET unix dgram 裸发）。

监控批① 协同件（ias 舰队监控设计 2026-11-12 §「worker 三信号」——units 加
``WatchdogSec`` 后服务进程需 READY=1 通告与 WATCHDOG=1 周期心跳）。本模块
只做机制层：**消费方一行接入**（``ready()`` 一次 + ``WatchdogThread().start()``
一个），零领域词汇，与 :mod:`jcx.svc.metrics` 同族通用件。

协议要点（sd_notify(3)）：

- ``NOTIFY_SOCKET`` 缺席（非 systemd 环境，如本地裸跑/pytest）→ **no-op 返回
  False 不抛错**——这是官方协议定义的合法形态，不是静默降级；
- ``@`` 前缀 = 抽象命名空间地址（传输时替换为 ``\\0`` 首字节）；
- ``WATCHDOG_USEC`` 由 systemd 注入（=WatchdogSec×10⁶），心跳惯例取半周期。
"""

from __future__ import annotations

import os
import socket
import threading


def notify(text: str) -> bool:
    """发送一条 sd_notify 载荷；返回是否真发出（无 NOTIFY_SOCKET=False）。"""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]  # 抽象命名空间首字节 NUL 形
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(text.encode(), addr)
    return True


def ready() -> bool:
    """启动完成通告（Type=notify 服务由 systemd 挡到就绪才放行依赖）。"""
    return notify("READY=1")


def watchdog_interval() -> float | None:
    """心跳间隔（秒）；无 WATCHDOG_USEC 环境=无看门狗 → None。"""
    usec = os.environ.get("WATCHDOG_USEC")
    if not usec:
        return None
    return int(usec) / 1e6 / 2  # 半周期惯例


class WatchdogThread(threading.Thread):
    """周期 WATCHDOG=1 心跳线程（daemon）。

    Args:
        interval: 心跳间隔秒；缺省 None=按 ``WATCHDOG_USEC`` 环境半周期推导，
            环境亦缺席则 :meth:`start` 为合法 no-op（无看门狗部署形态）。
    """

    def __init__(self, interval: float | None = None) -> None:
        self._interval = interval
        self._stop_evt = threading.Event()
        super().__init__(daemon=True, name="sd-notify-watchdog")

    def start(self) -> None:
        interval = self._interval if self._interval is not None else watchdog_interval()
        if interval is None:
            return  # 无看门狗环境：不设线程（units 未配 WatchdogSec 的常态）
        self._interval = interval
        super().start()

    def run(self) -> None:
        assert self._interval is not None  # start() 已保证推导
        while not self._stop_evt.wait(self._interval):
            notify("WATCHDOG=1")

    def stop(self) -> None:
        self._stop_evt.set()
