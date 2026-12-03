# VPS-Quantitative-research

Modular 4-file Python MVC backend for the 24/7 MetaTrader 5 Personal VPS, powered by **FastAPI**, **SQLite (WAL)**, **native MetaTrader5 SDK**, **Lenovo EnergyDrv Battery Conservation IOCTL**, and an **Auto-Registering Core Router**.

## Architecture

```text
C:\mt5-vps\
├── core\           # Config, SQLite WAL DB, Zero-Touch Auto-Router, Rotating Logger
├── models\         # Pydantic schemas & SQLite table helpers
├── services\       # MT5 SDK (dynamic Exness m/c resolver), Power/EnergyDrv, Remote Sync Loop
├── controllers\    # Standard { success, data, message } handlers
├── routes\         # *_route.py modules (auto-discovered & mounted by core/router_registry.py)
├── data\           # Local SQLite database (gitignored)
├── logs\           # Rotating logs (1 MB x 3 backups, gitignored)
└── main.py         # Thin FastAPI bootstrap
```

## 4-File Workflow for Adding Any New API Feature

You **never** need to edit `main.py` or `core/`:

1. **Model** (`models/<feature>_model.py`) — Define request/response schemas and SQLite helpers.
2. **Service** (`services/<feature>_service.py`) — Implement business/SDK/system logic.
3. **Controller** (`controllers/<feature>_controller.py`) — Orchestrate service calls and return `{ success, data, message }`.
4. **Route** (`routes/<feature>_route.py`) — Export `router = APIRouter(prefix="/api/<feature>", tags=["..."])`.

On startup, `core/router_registry.py` automatically scans `routes/*_route.py` and mounts every exported `router`.

## Quick Start

```powershell
python -m venv venv
.\venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
# Edit .env with your VPS_API_KEY
.\venv\Scripts\python.exe main.py
```
