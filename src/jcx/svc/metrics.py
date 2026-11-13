"""Generic Prometheus metrics registry + text rendering (机制层).

W1 裁决形（ias 舰队控制面设计 2026-11-12，docs/2026-11-12-service-status-
monitoring-design.md §7）：指标面=**共享件埋入**——独立 exporter 群不上，
服务自报走 ``jcx.svc.app.build_app(metrics=...)`` 挂载的 ``GET /metrics``
标准端点（与 healthz/readyz 同形注入；``None``=不挂载）。**指标词汇单源
契约归 ias**（schemars 正典随其实施批③出）——本模块零领域词汇，只提供：

- 三类型 series：counter（只增）/ gauge（瞬时）/ histogram（分桶累计嵌套
  ``le=`` 桶 + ``_sum``/``_count``，p99 由采集端自此算出）；
- label 维度（``labels=("backend",)`` 声明形——值经 ``.labels(...)`` 取具体系列，
  未知名 fail-loud 拒绝，不静默忽略）；
- 线程安全（``threading.Lock``——FastAPI threadpool 并发上报安全）；
- Prometheus text exposition format 0.0.4 渲染（HELP/TYPE 注释行、序列按
  名排序稳定输出；label 输出=字母序——与 rs 侧 prometheus 编码器同形，
  W1 词汇契约双侧对账以此兑现字节对齐）。

重复注册同名同形 series 返回同一实例（模块级单注册表语义由调用方持有
``MetricRegistry`` 实例保证——一个服务一个 registry，经 ``build_app`` 注入）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from typing import Any

# ---- 渲染辅助（浮点格式：整数省小数、余数保精度——Prometheus 惯例） ----


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(round(v, 6))


def _fmt_bucket_le(v: float) -> str:
    # 桶界 le 按声明字面渲染（5.0 保持 "5.0"——Prometheus 惯例，异于序列值
    # 的整数省小数形）；+Inf 恒字面。
    return "+Inf" if v == float("inf") else str(v)


def _label_dims(pairs: Sequence[tuple[str, object]]) -> str:
    # label 输出序=字母序（rs 侧 prometheus 编码器同为字母序——W1 契约
    # 「label 集合非序」，双侧字节对齐即以此形兑现；声明序只管 key 定位）。
    if not pairs:
        return ""
    return ",".join(f'{k}="{v}"' for k, v in sorted(pairs))


class _Labeled[SeriesT]:
    """label 声明形基座：具体系列按声明顺序+值定位（泛型=具体系列值类型）。"""

    _names: tuple[str, ...]
    _lock: threading.Lock
    _series: dict[tuple[float | str | bool, ...], SeriesT]

    def __init__(self, names: tuple[str, ...]) -> None:
        self._names = names
        self._lock = threading.Lock()
        self._series = {}

    def _key(self, kw: dict[str, float | str | bool]) -> tuple[float | str | bool, ...]:
        unknown = set(kw) - set(self._names)
        if unknown:
            raise ValueError(
                f"label mismatch: unknown labels {sorted(unknown)}, declared {self._names}"
            )
        missing = set(self._names) - set(kw)
        if missing:
            raise ValueError(f"label mismatch: missing labels {sorted(missing)}")
        return tuple(kw[n] for n in self._names)


class Counter(_Labeled["_CounterSeries"]):
    """只增计数系列（重启归零；``inc(n)`` 负值拒绝）。"""

    def inc(self, amount: float = 1) -> None:
        if amount < 0:
            raise ValueError(f"counter inc must be >= 0, got {amount}")
        self.labels().record(amount)

    def labels(self, **kw: float | str | bool) -> _CounterSeries:
        key = self._key(kw)
        with self._lock:
            s = self._series.get(key)
            if s is None:
                s = _CounterSeries()
                self._series[key] = s
            return s


class _CounterSeries:
    __slots__ = ("_lock", "_v")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._v = 0.0

    def inc(self, amount: float = 1) -> None:
        self.record(amount)

    def record(self, amount: float) -> None:
        if amount < 0:
            raise ValueError(f"counter inc must be >= 0, got {amount}")
        with self._lock:
            self._v += amount

    def value(self) -> float:
        return self._v


class Gauge(_Labeled["_GaugeSeries"]):
    """瞬时值系列（可上可下）。"""

    def set(self, v: float) -> None:
        self.labels().record(v)

    def labels(self, **kw: float | str | bool) -> _GaugeSeries:
        key = self._key(kw)
        with self._lock:
            s = self._series.get(key)
            if s is None:
                s = _GaugeSeries()
                self._series[key] = s
            return s


class _GaugeSeries:
    __slots__ = ("_lock", "_v")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._v = 0.0

    def set(self, v: float) -> None:
        self.record(v)

    def record(self, v: float) -> None:
        with self._lock:
            self._v = v

    def value(self) -> float:
        return self._v


class _HistogramSeries:
    """单直方图系列（桶界含恒附加 ``+Inf``；观测记入首满足桶）。"""

    __slots__ = ("_lock", "_bounds", "_counts", "_sum", "_n")

    def __init__(self, bounds: tuple[float, ...]) -> None:
        self._bounds = bounds
        self._counts = [0] * len(bounds)
        self._sum = 0.0
        self._n = 0
        self._lock = threading.Lock()

    def observe(self, v: float) -> None:
        with self._lock:
            self._sum += v
            self._n += 1
            for i, b in enumerate(self._bounds):
                if v <= b:
                    self._counts[i] += 1
                    # 桶嵌套累计：落到首满足桶即停（渲染时前缀和形由本计数法保证）
                    break

    def snapshot(self) -> tuple[list[tuple[float, int]], float, int]:
        with self._lock:
            # 嵌套累计渲染：counts 首满足计数法 → 渲染为前缀累计
            out: list[tuple[float, int]] = []
            run = 0
            for b, c in zip(self._bounds, self._counts, strict=True):
                run += c
                out.append((b, run))
            return out, self._sum, self._n


class Histogram(_Labeled["_HistogramSeries"]):
    """分桶直方图（桶界调用方给定，``+Inf`` 恒自动附加；桶嵌套累计（le=桶含
    全部更小观测）——p99 由采集端自此计算）。

    label 维度同 Counter/Gauge（W1 批⑥a 扩展——词汇契约的 duration 族带
    (service,route) labels；旧单系列用法=``labels=()`` 缺省，行为零变化）。
    声明了 label 维度的族禁止无名直记（``observe`` 走默认系列即 fail-loud，
    同 ``Counter.inc`` 语义）。"""

    def __init__(self, buckets: tuple[float, ...], labels: tuple[str, ...] = ()) -> None:
        super().__init__(labels)
        bounds = sorted(buckets)
        if not bounds:
            raise ValueError("histogram needs at least one finite bucket")
        self._bounds = tuple(bounds) + (float("inf"),)

    def observe(self, v: float) -> None:
        self.labels().observe(v)

    def labels(self, **kw: float | str | bool) -> _HistogramSeries:
        key = self._key(kw)
        with self._lock:
            s = self._series.get(key)
            if s is None:
                s = _HistogramSeries(self._bounds)
                self._series[key] = s
            return s


class MetricRegistry:
    """服务级注册表：一个服务一个实例，经 ``build_app(metrics=...)`` 注入挂载。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, Counter] = {}
        self._gauges: dict[str, Gauge] = {}
        self._histograms: dict[str, Histogram] = {}
        self._help: dict[str, str] = {}

    def counter(self, name: str, *, help: str = "", labels: tuple[str, ...] = ()) -> Counter:
        with self._lock:
            if name not in self._counters:
                self._counters[name] = Counter(labels)
                self._help[name] = help
            return self._counters[name]

    def gauge(self, name: str, *, help: str = "", labels: tuple[str, ...] = ()) -> Gauge:
        with self._lock:
            if name not in self._gauges:
                self._gauges[name] = Gauge(labels)
                self._help[name] = help
            return self._gauges[name]

    def histogram(
        self,
        name: str,
        *,
        buckets: tuple[float, ...],
        help: str = "",
        labels: tuple[str, ...] = (),
    ) -> Histogram:
        with self._lock:
            if name not in self._histograms:
                self._histograms[name] = Histogram(buckets, labels)
                self._help[name] = help
            return self._histograms[name]

    def render(self) -> str:
        """Prometheus text exposition format 0.0.4（序列按名排序稳定输出）。"""
        lines: list[str] = []
        for name in sorted(set(self._counters) | set(self._gauges) | set(self._histograms)):
            h = self._help.get(name, "")
            if h:
                lines.append(f"# HELP {name} {h}")
            if name in self._counters:
                lines.append(f"# TYPE {name} counter")
                c = self._counters[name]
                lines.extend(self._labeled_lines(name, c, lambda s: _fmt(s.value())))
            elif name in self._gauges:
                lines.append(f"# TYPE {name} gauge")
                g = self._gauges[name]
                lines.extend(self._labeled_lines(name, g, lambda s: _fmt(s.value())))
            elif name in self._histograms:
                lines.append(f"# TYPE {name} histogram")
                lines.extend(self._histogram_lines(name, self._histograms[name]))
        return "\n".join(lines) + "\n" if lines else ""

    @staticmethod
    def _labeled_lines(name: str, metric: _Labeled[Any], val: Callable[[Any], str]) -> list[str]:
        out: list[str] = []
        if not metric._names:
            series = list(metric._series.values())
            out.append(f"{name} {val(series[0]) if series else '0'}")
            return out
        for key in sorted(metric._series, key=repr):
            s = metric._series[key]
            dims = _label_dims(list(zip(metric._names, key, strict=True)))
            out.append(f"{name}{{{dims}}} {val(s)}")
        return out

    @staticmethod
    def _histogram_lines(name: str, metric: Histogram) -> list[str]:
        out: list[str] = []
        for key in sorted(metric._series, key=repr):
            s = metric._series[key]
            base = list(zip(metric._names, key, strict=True))
            bounds, total, n = s.snapshot()
            for le, cnt in bounds:
                dims = _label_dims([*base, ("le", _fmt_bucket_le(le))])
                out.append(f"{name}_bucket{{{dims}}} {cnt}")
            plain = _label_dims(base)
            suffix = f"{{{plain}}}" if plain else ""
            out.append(f"{name}_sum{suffix} {_fmt(total)}")
            out.append(f"{name}_count{suffix} {n}")
        return out
