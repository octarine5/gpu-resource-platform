"""FastAPI application entry point."""

import sys
from pathlib import Path

from fastapi import FastAPI

from gpu_platform.fleet import GPUServer, GPUType
from gpu_platform.routes import create_platform_state, router

# Make sibling top-level `monitoring/` package importable when running uvicorn
# from anywhere (it lives at <repo>/monitoring/ rather than under src/).
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from monitoring.observability import install_observability  # noqa: E402

app = FastAPI(
    title="GPU Resource Management Platform",
    description="Multi-tenant GPU sharing with per-token pricing and auto-scaling",
    version="0.1.0",
)

# Initialise in-process platform state (registry / fleet / allocator / ...)
_state = create_platform_state()

# Seed a small starter fleet so /fleet/status and /inference work without
# requiring a separate bootstrap step. Production deploys would register
# servers via a control-plane API, not at import time.
_fleet = _state["fleet"]
if not _fleet.list_all():
    for i in range(4):
        _fleet.register(
            GPUServer.create(
                gpu_type=GPUType.A100_80GB,
                gpu_count=8,
            )
        )

app.include_router(router)

# HTTP-layer observability: Prometheus /metrics, /health, /ready, OTEL spans.
# Domain KPI tracking lives in gpu_platform.observability (kept separate).
install_observability(app, "gpu-resource-platform")
