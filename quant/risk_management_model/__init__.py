"""
Auto-discovering Registry for Production Risk Management Models.

Every non-private module in `quant/risk_management_model/*.py` exporting:
  - MODEL_ID (str)
  - DISPLAY_NAME (str)
  - DESCRIPTION (str)
  - DEFAULT_CONFIG (dict)
  - CONFIG_SCHEMA (dict)
  - MODEL_CLASS (class)
is automatically discovered and registered in RISK_MODELS_REGISTRY.
"""

from __future__ import annotations

import copy
import importlib
import pkgutil
from typing import Any, Dict, List, Optional

RISK_MODELS_REGISTRY: Dict[str, Dict[str, Any]] = {}


def _discover_risk_models() -> None:
    RISK_MODELS_REGISTRY.clear()
    for mod_info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        if mod_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{mod_info.name}")
        model_id = getattr(module, "MODEL_ID", None)
        model_cls = getattr(module, "MODEL_CLASS", None)
        if not model_id or model_cls is None:
            continue
        RISK_MODELS_REGISTRY[model_id] = {
            "model_id": model_id,
            "display_name": getattr(module, "DISPLAY_NAME", model_id),
            "description": getattr(module, "DESCRIPTION", ""),
            "default_config": copy.deepcopy(getattr(module, "DEFAULT_CONFIG", {})),
            "config_schema": copy.deepcopy(getattr(module, "CONFIG_SCHEMA", {})),
            "model_class": model_cls,
        }


def list_risk_models() -> List[Dict[str, Any]]:
    if not RISK_MODELS_REGISTRY:
        _discover_risk_models()
    return [
        {
            "model_id": entry["model_id"],
            "display_name": entry["display_name"],
            "description": entry["description"],
            "default_config": copy.deepcopy(entry["default_config"]),
            "config_schema": copy.deepcopy(entry["config_schema"]),
        }
        for entry in RISK_MODELS_REGISTRY.values()
    ]


def create_risk_model(model_id: str, config: Optional[Dict[str, Any]] = None) -> Any:
    if not RISK_MODELS_REGISTRY:
        _discover_risk_models()
    entry = RISK_MODELS_REGISTRY.get(model_id)
    if not entry:
        raise KeyError(f"Unknown risk model '{model_id}'. Available: {list(RISK_MODELS_REGISTRY.keys())}")
    return entry["model_class"](config)


_discover_risk_models()

__all__ = ["RISK_MODELS_REGISTRY", "list_risk_models", "create_risk_model"]
