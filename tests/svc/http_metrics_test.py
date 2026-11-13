"""Tests for jcx.svc.http_metrics: W1 HTTP 指标词汇 kit（契约消费面）。

契约正本 = ias ``ias-rest/src/metrics_vocab.rs``（commit ee6ba3d，批⑥a
2026-11-13）；rs 接入参照 = 同目录 ``metrics_kit.rs``。本文件两职责：

- **契约字面锁**：名/label 集/HELP/桶数组逐字断言——rs/py 双侧对账核心，
  rs 侧改表未同步 py 侧即红；断言字面逐字取自 metrics_vocab.rs 源码；
- **rs 测试行逐字对账**：观测行与 ``metrics_kit.rs`` tests 的断言字符串
  byte-parity（label 输出序=字母序双侧一致，契约=label 集合非序）。
"""

from fastapi.testclient import TestClient
from pydantic import BaseModel

from jcx.svc import http_metrics
from jcx.svc.app import build_app
from jcx.svc.http_metrics import HttpMetrics
from jcx.svc.metrics import MetricRegistry


class Cfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8011


# ---- 契约字面锁（逐字 = metrics_vocab.rs 源码） ----


def test_vocab_names_verbatim() -> None:
    assert http_metrics.HTTP_REQUESTS_TOTAL == "howell_http_requests_total"
    assert http_metrics.HTTP_REQUEST_DURATION_SECONDS == "howell_http_request_duration_seconds"
    assert http_metrics.ROUTE_UNMATCHED == "_unmatched"


def test_vocab_label_sets_verbatim() -> None:
    # 声明序 = vocab 声明序（双侧一致；输出序另由渲染层字母序保证）
    assert http_metrics.HTTP_REQUESTS_LABELS == ("service", "method", "route", "status")
    assert http_metrics.HTTP_DURATION_LABELS == ("service", "route")


def test_vocab_help_texts_verbatim() -> None:
    assert http_metrics.HTTP_REQUESTS_HELP == "Total HTTP requests (howell fleet vocab, W1 kit)"
    assert (
        http_metrics.HTTP_DURATION_HELP
        == "HTTP request duration in seconds (howell fleet vocab, W1 kit)"
    )


def test_vocab_buckets_match_rust_table() -> None:
    # vocab DURATION_BUCKETS = [f64; 12]（11 有限界 + +Inf）；本 kit 声明 11
    # 有限界，+Inf 由机制层恒自动附加——合并后须与 Rust 表逐值相等
    assert (
        *http_metrics.DURATION_BUCKETS,
        float("inf"),
    ) == (
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1.0,
        2.5,
        5.0,
        10.0,
        float("inf"),
    )


def test_registered_help_lines_render_verbatim() -> None:
    m = HttpMetrics("demo")
    text = m.registry.render()
    assert (
        "# HELP howell_http_requests_total Total HTTP requests (howell fleet vocab, W1 kit)" in text
    )
    assert (
        "# HELP howell_http_request_duration_seconds HTTP request duration in seconds "
        "(howell fleet vocab, W1 kit)" in text
    )
    assert "# TYPE howell_http_requests_total counter" in text
    assert "# TYPE howell_http_request_duration_seconds histogram" in text


# ---- 观测 API：与 rs metrics_kit.rs 测试断言行逐字对账 ----


def test_observe_lines_byte_parity_with_rust_kit() -> None:
    # 对账源 = ias-rest metrics_kit.rs::tests（observe_records_both_families /
    # counter_and_histogram_land_with_route_template_not_raw_path）
    m = HttpMetrics("s4-demo")
    m.observe("GET", "/x", "200", 0.01)
    m.observe("GET", "/x", "500", 5.0)
    body = m.registry.render()
    assert (
        'howell_http_requests_total{method="GET",route="/x",service="s4-demo",status="200"} 1'
        in body
    )
    assert (
        'howell_http_requests_total{method="GET",route="/x",service="s4-demo",status="500"} 1'
        in body
    )
    assert 'le="+Inf",route="/x",service="s4-demo"} 2' in body

    m2 = HttpMetrics("demo")
    for _ in range(3):
        m2.observe("GET", "/things/{id}", "200", 0.01)
    body2 = m2.registry.render()
    assert (
        'howell_http_requests_total{method="GET",route="/things/{id}",service="demo",status="200"} 3'
        in body2
    )
    assert (
        'howell_http_request_duration_seconds_count{route="/things/{id}",service="demo"} 3' in body2
    )
    assert (
        'howell_http_request_duration_seconds_bucket{le="0.005",route="/things/{id}",service="demo"}'
        in body2
    )


def test_observe_accepts_int_status() -> None:
    m = HttpMetrics("demo")
    m.observe("POST", "/v1/asr", 200, 0.2)
    assert 'status="200"' in m.registry.render()


def test_two_http_metrics_share_one_registry() -> None:
    reg = MetricRegistry()
    a = HttpMetrics("avs-a", registry=reg)
    b = HttpMetrics("avs-b", registry=reg)
    a.observe("GET", "/x", "200", 0.1)
    b.observe("GET", "/x", "200", 0.2)
    body = reg.render()
    assert r'service="avs-a"' in body and r'service="avs-b"' in body
    # 同族名不双注册——两实例共享同一 Counter/Histogram 对象
    assert body.count("# TYPE howell_http_requests_total counter") == 1


# ---- build_app 一行接入：middleware 自动挂载 + 端到端出册 ----


def test_build_app_http_metrics_records_requests_end_to_end() -> None:
    m = HttpMetrics("demo")
    app = build_app(Cfg(), title="t", metrics=m)

    @app.get("/things/{id}")
    def thing(id: str) -> dict[str, str]:
        return {"id": id}

    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/things/7").status_code == 200
    assert client.get("/nope/1").status_code == 404
    body = client.get("/metrics").text

    # counter：逐请求出册（service/method/route/status 齐）
    assert (
        'howell_http_requests_total{method="GET",route="/healthz",service="demo",status="200"} 1'
        in body
    )
    assert (
        'howell_http_requests_total{method="GET",route="_unmatched",service="demo",status="404"} 1'
        in body
    )
    # route 模板取形（id 不入 label 防高基数——契约核心）
    assert (
        'howell_http_requests_total{method="GET",route="/things/{id}",service="demo",status="200"} 1'
        in body
    )
    assert 'route="/things/7"' not in body
    # histogram：duration 落桶 + _count/_sum 带 label
    assert (
        'howell_http_request_duration_seconds_bucket{le="+Inf",route="/healthz",service="demo"} 1'
        in body
    )
    assert 'howell_http_request_duration_seconds_count{route="/nope' not in body
    assert 'howell_http_request_duration_seconds_count{route="_unmatched",service="demo"} 1' in body


def test_build_app_plain_registry_unchanged_no_middleware() -> None:
    # anchor：metrics= 传裸 MetricRegistry 时行为与 W1 机制层原状零差
    # （不挂观测 middleware——无请求入册）
    reg = MetricRegistry()
    reg.gauge("jcx_test_up", help="service up").set(1)
    app = build_app(Cfg(), title="t", metrics=reg)

    @app.get("/things/{id}")
    def thing(id: str) -> dict[str, str]:
        return {"id": id}

    client = TestClient(app)
    client.get("/healthz")
    client.get("/nope/1")
    body = client.get("/metrics").text
    assert "jcx_test_up 1" in body
    assert "howell_http_requests_total" not in body
