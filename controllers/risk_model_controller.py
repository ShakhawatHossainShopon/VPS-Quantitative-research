from typing import Any, Dict
from services.risk_model_service import risk_model_service


def get_risk_models() -> Dict[str, Any]:
    try:
        models = risk_model_service.list_models()
        return {"success": True, "data": models, "message": "Risk models retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def get_risk_model_by_id(model_id: str) -> Dict[str, Any]:
    try:
        model = risk_model_service.get_model(model_id)
        if not model:
            return {"success": False, "data": None, "message": f"Risk model '{model_id}' not found"}
        return {"success": True, "data": model, "message": "Risk model retrieved"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
