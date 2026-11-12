"""Tests for jcx.svc.notify: systemd sd_notify mechanism layer.

监控批① 协同件（ias 舰队监控设计 2026-11-12 移交三件之一）：units 加
WatchdogSec 后服务进程需要 READY=1 通告与 WATCHDOG=1 周期心跳——本模块
只做机制层（unix dgram 裸发+心跳线程），消费方一行接入；与 /metrics
（jcx.svc.metrics）同族通用层，零领域词汇。
"""

import socket
import tempfile
import time
from pathlib import Path

import pytest

from jcx.svc.notify import WatchdogThread, notify, ready, watchdog_interval


@pytest.fixture
def dgram_socket():
    """临时 unix dgram socket 收包台（NOTIFY_SOCKET 指向它）。"""
    with tempfile.TemporaryDirectory() as td:
        path = str(Path(td) / "notify.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.bind(path)
        yield s, path
        s.close()


def test_notify_without_socket_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    # 非 systemd 环境无 NOTIFY_SOCKET=官方协议定义的合法 no-op（sd_notify(3)）
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert notify("READY=1") is False


def test_notify_sends_payload_to_socket(
    dgram_socket: tuple[socket.socket, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, path = dgram_socket
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    assert notify("READY=1") is True
    data, _addr = s.recvfrom(4096)
    assert data == b"READY=1"


def test_notify_abstract_namespace_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # @ 前缀抽象命名空间（systemd Type=notify 常态）→ \0 替换后可达
    abstract = f"\0jcx-test-notify-{time.monotonic_ns()}"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.bind(abstract)
    try:
        monkeypatch.setenv("NOTIFY_SOCKET", "@" + abstract[1:])
        assert notify("WATCHDOG=1") is True
        data, _ = s.recvfrom(4096)
        assert data == b"WATCHDOG=1"
    finally:
        s.close()


def test_ready_is_sugar(
    dgram_socket: tuple[socket.socket, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, path = dgram_socket
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    assert ready() is True
    assert s.recvfrom(4096)[0] == b"READY=1"


def test_watchdog_interval_absent_env_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    assert watchdog_interval() is None


def test_watchdog_interval_half_of_usec(monkeypatch: pytest.MonkeyPatch) -> None:
    # 半周期惯例：systemd WatchdogSec=10s → 心跳 5s
    monkeypatch.setenv("WATCHDOG_USEC", "10000000")
    assert watchdog_interval() == 5.0


def test_watchdog_thread_without_env_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    t = WatchdogThread()
    t.start()
    assert not t.is_alive()  # 无看门狗环境 start()=合法 no-op


def test_watchdog_thread_beats_then_stops(
    dgram_socket: tuple[socket.socket, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, path = dgram_socket
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    t = WatchdogThread(interval=0.05)
    t.start()
    assert t.is_alive()
    # ≥2 次心跳抵达（0.05s 间隔，0.25s 窗）
    beats = [s.recvfrom(4096)[0] for _ in range(2)]
    assert beats == [b"WATCHDOG=1", b"WATCHDOG=1"]
    t.stop()
    t.join(timeout=1)
    assert not t.is_alive()
