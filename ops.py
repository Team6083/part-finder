"""The ops listener: /healthz, /readyz and /metrics, on their own port (METRICS_LISTEN_ADDR),
never on the API port."""
from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


class OpsState:
    """Shared with the runner: draining flips /readyz to 503 as soon as shutdown starts."""

    def __init__(self):
        self.draining = False


def create_ops_app(state: OpsState) -> Starlette:
    async def healthz(request):
        # The process is alive. Dependencies are not checked here.
        return JSONResponse({"status": "ok"})

    async def readyz(request):
        # The service has no required dependency (the cache is in memory or a local file;
        # stores are called per request), so it is ready until it is told to stop.
        if state.draining:
            return JSONResponse({"status": "shutting_down"}, status_code=503)
        return JSONResponse({"status": "ready"})

    async def metrics(request):
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return Starlette(routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/readyz", readyz, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
    ])
