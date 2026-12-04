from typing import Any, Dict
from services.strategy_service import strategy_service


def get_strategies() -> Dict[str, Any]:
    try:
        models = strategy_service.list_models()
        return {"success": True, "data": models, "message": "Strategies retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def get_strategy_by_id(model_id: str) -> Dict[str, Any]:
    try:
        model = strategy_service.get_model(model_id)
        if not model:
            return {"success": False, "data": None, "message": f"Strategy '{model_id}' not found"}
        return {"success": True, "data": model, "message": "Strategy retrieved"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
