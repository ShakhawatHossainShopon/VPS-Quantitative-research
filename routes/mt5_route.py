from fastapi import APIRouter, Query
from controllers import mt5_controller
from models.mt5_model import ClosePositionRequest, CreateOrderRequest

router = APIRouter(prefix="/api/mt5", tags=["MT5"])


@router.get("/account")
def account():
    return mt5_controller.get_account()


@router.get("/positions")
def positions():
    return mt5_controller.get_positions()


@router.get("/symbols")
def symbols(limit: int = Query(default=120, ge=1, le=500)):
    return mt5_controller.get_symbols(limit=limit)


@router.post("/position/create")
def create_position(req: CreateOrderRequest):
    return mt5_controller.create_position(req)


@router.post("/position/close")
def close_position(req: ClosePositionRequest):
    return mt5_controller.close_position(req)
