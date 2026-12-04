from fastapi import APIRouter
from controllers import strategy_controller

router = APIRouter(prefix="/api/strategies", tags=["Strategies"])


@router.get("")
def list_all_strategies():
    return strategy_controller.get_strategies()


@router.get("/{model_id}")
def get_single_strategy(model_id: str):
    return strategy_controller.get_strategy_by_id(model_id)
