"""FastAPI application entry point."""

from fastapi import FastAPI

from gpu_platform.routes import router

app = FastAPI(
    title="GPU Resource Management Platform",
    description="Multi-tenant GPU sharing with per-token pricing and auto-scaling",
    version="0.1.0",
)

app.include_router(router)


@app.get("/health")
async def health_check():
    return {"status": "ok"}
