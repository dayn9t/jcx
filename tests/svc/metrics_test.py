"""Tests for jcx.svc.metrics: generic Prometheus registry + /metrics mounting.

W1 裁决形（ias 舰队控制面设计 2026-11-12）：指标面=共享件埋入——独立
exporter 群不上，服务自报走 jcx/svc `/metrics` 标准端点（与 healthz/readyz
同形挂载）；**指标词汇单源契约归 ias**（schemars 正典随其实施批③出）——
本模块只做机制层（注册/存储/线程安全/Prometheus 文本渲染），不含任何
领域词汇。
"""

from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from pydantic import BaseModel

from jcx.svc.app import build_app
from jcx.svc.metrics import MetricRegistry


class Cfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8011


# ---- 三类型渲染形（HELP/TYPE/序列/label 维度） ----


def test_counter_renders_with_help_and_type() -> None:
    reg = MetricRegistry()
    reg.counter("jcx_test_requests_total", help="total requests").inc()
    reg.counter("jcx_test_requests_total").inc(2)
    text = reg.render()
    assert "# HELP jcx_test_requests_total total requests" in text
    assert "# TYPE jcx_test_requests_total counter" in text
    assert "jcx_test_requests_total 3" in text


def test_counter_labels_render_dimensions() -> None:
    reg = MetricRegistry()
    c = reg.counter("jcx_test_backend_calls_total", labels=("backend",))
    c.labels(backend="u2pp").inc()
    c.labels(backend="qwen").inc(4)
    text = reg.render()
    assert 'jcx_test_backend_calls_total{backend="u2pp"} 1' in text
    assert 'jcx_test_backend_calls_total{backend="qwen"} 4' in text


def test_gauge_sets_and_renders() -> None:
    reg = MetricRegistry()
    g = reg.gauge("jcx_test_queue_depth", help="current queue depth")
    g.set(3)
    g.set(7)
    assert "jcx_test_queue_depth 7" in reg.render()
    assert "# TYPE jcx_test_queue_depth gauge" in reg.render()


def test_histogram_buckets_nested_cumulative() -> None:
    reg = MetricRegistry()
    h = reg.histogram("jcx_test_latency_seconds", buckets=(0.1, 0.5, 1.0, 5.0), help="latency")
    for v in (0.05, 0.3, 0.4, 0.9, 4.0, 30.0):
        h.observe(v)
    text = reg.render()
    # 桶嵌套累计：le=0.5 含 ≤0.1 的两观测=3；+Inf=总数
    assert 'jcx_test_latency_seconds_bucket{le="0.5"} 3' in text
    assert 'jcx_test_latency_seconds_bucket{le="5.0"} 5' in text
    assert 'jcx_test_latency_seconds_bucket{le="+Inf"} 6' in text
    assert "jcx_test_latency_seconds_count 6" in text
    # _sum=总和（0.05+0.3+0.4+0.9+4.0+30.0=35.65）
    assert "jcx_test_latency_seconds_sum 35.65" in reg.render()
    assert "# TYPE jcx_test_latency_seconds histogram" in text


# ---- histogram label 维度（W1 批⑥a 机制层扩展——仿 Counter/Gauge _Labeled 形） ----


def test_labeled_histogram_renders_per_series_buckets_and_sum() -> None:
    reg = MetricRegistry()
    h = reg.histogram(
        "jcx_test_http_seconds",
        buckets=(0.1, 0.5, 1.0),
        help="latency",
        labels=("service", "route"),
    )
    ha = h.labels(service="s", route="/a")
    hb = h.labels(service="s", route="/b")
    ha.observe(0.05)
    ha.observe(0.3)
    hb.observe(0.9)
    text = reg.render()
    assert "# HELP jcx_test_http_seconds latency" in text
    assert "# TYPE jcx_test_http_seconds histogram" in text
    # le 桶 × label 组合；嵌套累计（le=0.5 含 ≤0.1 观测=2）；空桶也出册
    assert 'jcx_test_http_seconds_bucket{le="0.1",route="/a",service="s"} 1' in text
    assert 'jcx_test_http_seconds_bucket{le="0.5",route="/a",service="s"} 2' in text
    assert 'jcx_test_http_seconds_bucket{le="+Inf",route="/a",service="s"} 2' in text
    assert 'jcx_test_http_seconds_bucket{le="0.5",route="/b",service="s"} 0' in text
    assert 'jcx_test_http_seconds_bucket{le="1.0",route="/b",service="s"} 1' in text
    # _sum/_count 同带 label 维度（字母序渲染——le < route < service，异于声明序）
    assert 'jcx_test_http_seconds_sum{route="/a",service="s"} 0.35' in text
    assert 'jcx_test_http_seconds_count{route="/a",service="s"} 2' in text
    # _fmt_bucket_le 不回归：1.0 按字面渲染（非整数省小数形）
    assert 'le="1.0"' in text


def test_labeled_histogram_duplicate_label_lookup_same_series() -> None:
    reg = MetricRegistry()
    h = reg.histogram("jcx_test_dim_seconds", buckets=(1.0,), labels=("route",))
    assert h.labels(route="/x") is h.labels(route="/x")
    assert reg.histogram("jcx_test_dim_seconds", buckets=(1.0,)) is h  # 重复注册复用


def test_labeled_histogram_label_shape_mismatch_rejected() -> None:
    import pytest

    reg = MetricRegistry()
    h = reg.histogram("jcx_test_bad_seconds", buckets=(1.0,), labels=("route",))
    with pytest.raises(ValueError, match="label"):
        h.labels(instance="/x")  # 未知 label 名 → fail-loud
    with pytest.raises(ValueError, match="label"):
        h.observe(0.5)  # 声明了 label 维度的族禁止无名直记（同 Counter.inc 语义）


def test_concurrent_labeled_histogram_observes() -> None:
    reg = MetricRegistry()
    h = reg.histogram("jcx_test_par_seconds", buckets=(1000.0,), labels=("worker",))

    def worker(i: int) -> None:
        s = h.labels(worker=str(i % 2))
        for _ in range(250):
            s.observe(1.0)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    text = reg.render()
    assert 'jcx_test_par_seconds_count{worker="0"} 1000' in text
    assert 'jcx_test_par_seconds_count{worker="1"} 1000' in text


def test_render_orders_metrics_by_name() -> None:
    reg = MetricRegistry()
    reg.gauge("jcx_test_zeta")
    reg.counter("jcx_test_alpha")
    text = reg.render()
    assert text.index("jcx_test_alpha") < text.index("jcx_test_zeta")


def test_duplicate_registration_reuses_same_series() -> None:
    reg = MetricRegistry()
    a = reg.counter("jcx_test_same_total")
    b = reg.counter("jcx_test_same_total")
    a.inc()
    b.inc()
    assert "jcx_test_same_total 2" in reg.render()


def test_label_shape_mismatch_rejected() -> None:
    reg = MetricRegistry()
    c = reg.counter("jcx_test_dim_total", labels=("backend",))
    import pytest

    with pytest.raises(ValueError, match="label"):
        c.labels(instance="u2pp")  # 未知 label 名 → fail-loud 非静默


# ---- 线程安全（FastAPI threadpool 并发 inc） ----


def test_concurrent_increments_are_serialized() -> None:
    reg = MetricRegistry()
    c = reg.counter("jcx_test_parallel_total")

    def worker() -> None:
        for _ in range(500):
            c.inc()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: worker(), range(8)))
    assert "jcx_test_parallel_total 4000" in reg.render()


# ---- /metrics 挂载（build_app 可选注入，与 healthz/readyz 同形） ----


def test_build_app_with_metrics_mounts_endpoint() -> None:
    reg = MetricRegistry()
    reg.gauge("jcx_test_up", help="service up").set(1)
    app = build_app(Cfg(), title="t", metrics=reg)
    resp = TestClient(app).get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "jcx_test_up 1" in resp.text


def test_build_app_without_metrics_has_no_endpoint() -> None:
    app = build_app(Cfg(), title="t")  # metrics 缺省 None=不挂载（同 ready 语义）
    assert TestClient(app).get("/metrics").status_code == 404
