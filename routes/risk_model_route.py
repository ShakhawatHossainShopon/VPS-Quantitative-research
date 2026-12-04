from fastapi import APIRouter
from controllers import risk_model_controller

router = APIRouter(prefix="/api/risk-models", tags=["Risk Models"])


@router.get("")
def list_all_risk_models():
    return risk_model_controller.get_risk_models()


@router.get("/{model_id}")
def get_single_risk_model(model_id: str):
    return risk_model_controller.get_risk_model_by_id(model_id)
