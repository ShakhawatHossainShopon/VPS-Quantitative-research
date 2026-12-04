from typing import Any, Dict
from services.daily_drawdown_service import daily_drawdown_service


def get_daily_drawdown_models() -> Dict[str, Any]:
    try:
        models = daily_drawdown_service.list_models()
        return {"success": True, "data": models, "message": "Daily drawdown models retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def get_daily_drawdown_model_by_id(model_id: str) -> Dict[str, Any]:
    try:
        model = daily_drawdown_service.get_model(model_id)
        if not model:
            return {"success": False, "data": None, "message": f"Daily drawdown model '{model_id}' not found"}
        return {"success": True, "data": model, "message": "Daily drawdown model retrieved"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
