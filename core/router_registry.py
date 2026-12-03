import importlib
import pkgutil
from typing import List
from fastapi import APIRouter, FastAPI
import routes
from core.logger import get_logger

logger = get_logger("core.router_registry")


def register_all_routes(app: FastAPI) -> List[str]:
    """
    Zero-Touch Auto-Router:
    Dynamically discovers every `routes/*_route.py` module exposing `router` (APIRouter)
    and registers it on the FastAPI app without manual imports in main.py.
    """
    registered: List[str] = []

    for mod_info in sorted(pkgutil.iter_modules(routes.__path__), key=lambda m: m.name):
        if not mod_info.name.endswith("_route"):
            continue

        module_path = f"routes.{mod_info.name}"
        module = importlib.import_module(module_path)
        router = getattr(module, "router", None)

        if isinstance(router, APIRouter):
            app.include_router(router)
            registered.append(module_path)
            logger.info("Auto-registered route module: %s (prefix=%s)", module_path, router.prefix)
        else:
            logger.warning("Skipped %s: no APIRouter named 'router' found", module_path)

    return registered
