"""W1 HTTP 指标词汇 kit——舰队契约的 py 侧消费件。

契约正本=ias ``ias-rest/src/metrics_vocab.rs``（rs/py 词汇单源，commit
ee6ba3d 批⑥a 2026-11-13；接入参照 ``metrics_kit.rs`` 同目录）。本模块把
契约词汇做成一行接入标准件——下面常量**逐字照抄** vocab 源码（出处就地
标注；tests/svc/http_metrics_test.py 逐字面锁死，rs 改表未同步即红），
机制层 ``metrics.py`` 保持零领域词汇（分层职责：机制/词汇分立）。

一行接入（服务侧）::

    app = build_app(cfg, title="...", metrics=HttpMetrics("avs-asr"))

``build_app`` 检测到 ``HttpMetrics`` 即双挂载：``GET /metrics`` 端点（经
``.registry``，与 healthz/readyz 同形）+ 逐请求观测 middleware
（BaseHTTPMiddleware：``howell_http_requests_total`` counter 带
(service,method,route,status) + ``*_duration_seconds`` histogram 带
(service,route)，秒计时）。

语义与 rs 侧（``metrics_kit.rs``）对齐：

- ``service`` label=进程身份（py 侧 svc 名，与机形册 ``ports.service``
  同词表；构造入参传入，不做自动猜测——fail-loud 优先）；
- ``route`` label=**路由模板**（``request.scope["route"].path`` 形如
  ``/things/{id}``——id 原始路径永不入 label 防高基数；未匹配归组
  ``_unmatched``。rs 侧对应 MatchedPath；axum 内置 404 不走 layer 的
  语义边界是 rs 特有，Starlette middleware 天然全覆盖含 404）；
- 观测顺序=counter inc 先行、histogram observe 随后（rs 源码同序）；
- label 输出序=字母序（rs 编码器字母序；契约=label 集合非序）；
- ``DURATION_BUCKETS`` 声明 11 个有限桶界——vocab ``[f64; 12]`` 的第 12 位
  ``+Inf`` 由机制层恒自动附加，渲染形与 rs 逐行一致；
- ``/metrics`` 端点自身也计数（middleware 在响应渲染完成后观测——无
  自递归，rs 侧 render_route 在 layer 之外故不计，此为本侧有意的窄差异）。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from starlette.types import Scope

from jcx.svc.metrics import MetricRegistry

# ---- 契约字面（逐字照抄 ias ee6ba3d metrics_vocab.rs；改动须先改 rs 正本） ----

#: 请求计数族名（counter；vocab HTTP_REQUESTS_TOTAL）。
HTTP_REQUESTS_TOTAL = "howell_http_requests_total"
#: 请求时延族名（histogram，秒；vocab HTTP_REQUEST_DURATION_SECONDS）。
HTTP_REQUEST_DURATION_SECONDS = "howell_http_request_duration_seconds"
#: ``*_total`` 的 label 集（声明序=两侧一致；vocab HTTP_REQUESTS_LABELS）。
HTTP_REQUESTS_LABELS: tuple[str, ...] = ("service", "method", "route", "status")
#: 时延直方图的 label 集（vocab HTTP_DURATION_LABELS）。
HTTP_DURATION_LABELS: tuple[str, ...] = ("service", "route")
#: help 文本（双侧逐字一致——契约含描述；vocab HTTP_REQUESTS_HELP）。
HTTP_REQUESTS_HELP = "Total HTTP requests (howell fleet vocab, W1 kit)"
#: 时延族 help（vocab HTTP_DURATION_HELP）。
HTTP_DURATION_HELP = "HTTP request duration in seconds (howell fleet vocab, W1 kit)"
#: 时延桶界（秒；vocab DURATION_BUCKETS 的 11 个有限界，+Inf 由机制层附加）。
DURATION_BUCKETS: tuple[float, ...] = (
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
)
#: 未匹配路由的兜底 label 值（vocab ROUTE_UNMATCHED——404/爬虫路径不族化）。
ROUTE_UNMATCHED = "_unmatched"


class HttpMetrics:
    """HTTP 请求计数 + 时延直方图（W1 词汇表的装配形态，Clone 语义=单实例共享）。

    用法：``build_app(..., metrics=HttpMetrics(service))`` 一行接入；需要
    自定义 registry（服务自带其他指标）时 ``HttpMetrics(service, registry=reg)``。
    """

    def __init__(self, service: str, *, registry: MetricRegistry | None = None) -> None:
        self._service = service
        self._registry = MetricRegistry() if registry is None else registry
        self._requests = self._registry.counter(
            HTTP_REQUESTS_TOTAL, help=HTTP_REQUESTS_HELP, labels=HTTP_REQUESTS_LABELS
        )
        self._duration = self._registry.histogram(
            HTTP_REQUEST_DURATION_SECONDS,
            buckets=DURATION_BUCKETS,
            help=HTTP_DURATION_HELP,
            labels=HTTP_DURATION_LABELS,
        )

    @property
    def registry(self) -> MetricRegistry:
        """承载两家族的注册表（``build_app`` 据此挂 ``GET /metrics``）。"""
        return self._registry

    def observe(self, method: str, route: str, status: int | str, secs: float) -> None:
        """纯记录入口（middleware 与调用方手工埋点共用；rs ``observe`` 同序同义）。"""
        st = str(status)
        self._requests.labels(service=self._service, method=method, route=route, status=st).inc()
        self._duration.labels(service=self._service, route=route).observe(secs)

    def install(self, app: FastAPI) -> None:
        """挂载逐请求观测 middleware（``build_app`` 注入 HttpMetrics 时自动调用）。

        姿势=Starlette BaseHTTPMiddleware：``call_next`` 后 scope 已被 router
        填入 ``route``（响应形 route 模板取此兑现；探针实证于 starlette 1.10）。
        未处理异常沿 middleware 上抛时不计数（rs 侧 panic 同样不入册——双侧一致）。
        """

        async def middleware(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            start = time.perf_counter()
            response = await call_next(request)
            self.observe(
                request.method,
                _route_label(request.scope),
                response.status_code,
                time.perf_counter() - start,
            )
            return response

        app.middleware("http")(middleware)


def _route_label(scope: Scope) -> str:
    """route label 取形：匹配路由的模板路径（含 ``{param}`` 占位原样保留），
    未匹配（404/redirect 等 router 未入册路径）兜底契约常量。"""
    path = getattr(scope.get("route"), "path", None)
    return path if isinstance(path, str) and path else ROUTE_UNMATCHED
