from fastapi import APIRouter
from controllers import daily_drawdown_controller

router = APIRouter(prefix="/api/daily-drawdown-models", tags=["Daily Drawdown"])


@router.get("")
def list_all_daily_drawdown_models():
    return daily_drawdown_controller.get_daily_drawdown_models()


@router.get("/{model_id}")
def get_single_daily_drawdown_model(model_id: str):
    return daily_drawdown_controller.get_daily_drawdown_model_by_id(model_id)
