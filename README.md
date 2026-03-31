# GPU Resource Management Platform

A cloud service for multi-tenant GPU sharing with per-token pricing,
supply-demand matching via linear programming, and auto-scaling.

## Features

- **Multi-tenant GPU sharing** with quota enforcement and tier-based pricing
- **Fleet management** with container-level GPU virtualization
- **Supply-demand matching** using linear programming (SciPy)
- **Auto-scaling** based on demand forecasting
- **Observability** with per-tenant metrics and heartbeat monitoring

## Quick Start

```bash
pip install -e ".[dev]"
uvicorn gpu_platform.app:app --reload
```

## Running Tests

```bash
pytest tests/
```
