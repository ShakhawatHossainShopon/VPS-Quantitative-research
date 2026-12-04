from typing import Any, Dict
from models.position_sizer_model import PositionSizerPreviewRequest
from services.position_sizer_service import position_sizer_service


def get_position_sizers() -> Dict[str, Any]:
    try:
        models = position_sizer_service.list_models()
        return {"success": True, "data": models, "message": "Position sizers retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def get_position_sizer_by_id(model_id: str) -> Dict[str, Any]:
    try:
        model = position_sizer_service.get_model(model_id)
        if not model:
            return {"success": False, "data": None, "message": f"Position sizer '{model_id}' not found"}
        return {"success": True, "data": model, "message": "Position sizer retrieved"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def preview_position_size(req: PositionSizerPreviewRequest) -> Dict[str, Any]:
    try:
        result = position_sizer_service.preview(
            symbol=req.symbol,
            target_risk=req.target_risk,
            sl_distance=req.sl_distance,
            tolerance=req.tolerance,
            model_id=req.model_id,
        )
        return {"success": True, "data": result, "message": result.get("message", "Preview computed")}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
