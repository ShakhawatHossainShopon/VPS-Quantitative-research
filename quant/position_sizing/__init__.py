"""
Auto-discovering Registry for Standalone Production Position Sizers.

Every non-private module in `quant/position_sizing/*.py` exporting:
  - MODEL_ID (str)
  - DISPLAY_NAME (str)
  - DESCRIPTION (str)
  - DEFAULT_CONFIG (dict)
  - CONFIG_SCHEMA (dict)
  - MODEL_CLASS (class)
is automatically discovered and registered in POSITION_SIZERS_REGISTRY.
"""

from __future__ import annotations

import copy
import importlib
import pkgutil
from typing import Any, Dict, List, Optional

from quant.position_sizing.universal_position_sizer import UniversalPositionSizer

POSITION_SIZERS_REGISTRY: Dict[str, Dict[str, Any]] = {}


def _discover_position_sizers() -> None:
    POSITION_SIZERS_REGISTRY.clear()
    for mod_info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        if mod_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{mod_info.name}")
        model_id = getattr(module, "MODEL_ID", None)
        model_cls = getattr(module, "MODEL_CLASS", None)
        if not model_id or model_cls is None:
            continue
        POSITION_SIZERS_REGISTRY[model_id] = {
            "model_id": model_id,
            "display_name": getattr(module, "DISPLAY_NAME", model_id),
            "description": getattr(module, "DESCRIPTION", ""),
            "default_config": copy.deepcopy(getattr(module, "DEFAULT_CONFIG", {})),
            "config_schema": copy.deepcopy(getattr(module, "CONFIG_SCHEMA", {})),
            "model_class": model_cls,
        }


def list_position_sizers() -> List[Dict[str, Any]]:
    if not POSITION_SIZERS_REGISTRY:
        _discover_position_sizers()
    return [
        {
            "model_id": entry["model_id"],
            "display_name": entry["display_name"],
            "description": entry["description"],
            "default_config": copy.deepcopy(entry["default_config"]),
            "config_schema": copy.deepcopy(entry["config_schema"]),
        }
        for entry in POSITION_SIZERS_REGISTRY.values()
    ]


def create_position_sizer(model_id: str = "universal_position_sizer", config: Optional[Dict[str, Any]] = None) -> Any:
    if not POSITION_SIZERS_REGISTRY:
        _discover_position_sizers()
    entry = POSITION_SIZERS_REGISTRY.get(model_id)
    if not entry:
        raise KeyError(f"Unknown position sizer '{model_id}'. Available: {list(POSITION_SIZERS_REGISTRY.keys())}")
    return entry["model_class"](config)


_discover_position_sizers()

__all__ = [
    "UniversalPositionSizer",
    "POSITION_SIZERS_REGISTRY",
    "list_position_sizers",
    "create_position_sizer",
]
