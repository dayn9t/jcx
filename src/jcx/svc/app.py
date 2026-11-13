"""Generic FastAPI microservice shell: assembly + healthz/readyz + cfg injection.

The reusable template a deployed service wraps around its typed config:

- the validated pydantic config instance is injected as ``app.state.cfg``
  (handlers read it via ``request.app.state.cfg``);
- ``GET /healthz`` — liveness, always 200;
- ``GET /readyz`` — readiness: 200 when the ``ready`` predicate holds (or when
  none is given), 503 otherwise;
- ``GET /metrics`` — optional (``metrics=MetricRegistry()`` injection, same
  optional-injection shape as ``ready``): Prometheus text exposition 0.0.4
  from the shared-component registry (W1 2026-11-12); ``None`` = not mounted.
  Passing ``metrics=HttpMetrics(service)`` instead mounts the W1 fleet-vocab
  kit in one line: the endpoint *plus* a per-request observation middleware
  (``howell_http_requests_total`` + duration histogram, route-template
  labels; see :mod:`jcx.svc.http_metrics`).
- optional ``lifespan`` passthrough for startup/shutdown resource ownership.

Capability endpoints are added by the caller on the returned app — this shell
stays at the scaffolding layer and binds no capability, backend, or model-dir
convention. Promoted & generalized from downstream ``avs_common/app.py``
(2026-11-07): the single-GPU endpoint gate, backend factory contract, and
model-dir environment variable of the downstream original are application
concerns and were deliberately left out.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from jcx.svc.http_metrics import HttpMetrics
from jcx.svc.metrics import MetricRegistry

# NOTE: ``from __future__ import annotations`` is deliberately omitted (same
# reason as the downstream original): FastAPI reads handler annotations at
# decoration time to bind response schemas; concrete runtime types are required.
type LifespanFactory = Callable[[FastAPI], AbstractAsyncContextManager[None]]
"""Async context manager factory handed to FastAPI's ``lifespan`` parameter."""


def build_app[C: BaseModel](
    cfg: C,
    *,
    title: str,
    version: str = "0.1.0",
    ready: Callable[[], bool] | None = None,
    lifespan: LifespanFactory | None = None,
    metrics: MetricRegistry | HttpMetrics | None = None,
) -> FastAPI:
    """Assemble a microservice app around a typed config instance.

    Args:
        cfg: validated config model; injected as ``app.state.cfg``.
        title: service title (OpenAPI).
        version: service version (OpenAPI).
        ready: readiness predicate; ``None`` means always ready.
        lifespan: startup/shutdown resource ownership (FastAPI semantics).
        metrics: plain ``MetricRegistry`` (endpoint only) or ``HttpMetrics``
            (endpoint + W1 fleet-vocab observation middleware); ``None`` =
            not mounted.

    Returns:
        The assembled app; callers add their capability endpoints on it.
    """
    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.cfg = cfg

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        if ready is not None and not ready():
            return JSONResponse(status_code=503, content={"status": "not ready"})
        return JSONResponse(status_code=200, content={"status": "ready"})

    if metrics is not None:
        if isinstance(metrics, HttpMetrics):
            # W1 词汇 kit：端点 + 逐请求观测 middleware 一行双挂载
            metrics.install(app)
            registry = metrics.registry
        else:
            registry = metrics
        app.state.metrics = registry

        @app.get("/metrics", response_class=PlainTextResponse)
        def metrics_endpoint() -> PlainTextResponse:
            return PlainTextResponse(
                content=registry.render(), media_type="text/plain; version=0.0.4"
            )

    return app
