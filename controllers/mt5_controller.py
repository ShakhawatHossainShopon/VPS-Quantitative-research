from typing import Any, Dict
from models.mt5_model import ClosePositionRequest, CreateOrderRequest
from services.mt5_service import mt5_service


def get_account() -> Dict[str, Any]:
    try:
        data = mt5_service.get_account_info()
        return {"success": True, "data": data, "message": "Account retrieved"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def get_positions() -> Dict[str, Any]:
    try:
        data = mt5_service.get_positions()
        return {"success": True, "data": data, "message": "Positions retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def get_symbols(limit: int = 120) -> Dict[str, Any]:
    try:
        data = mt5_service.get_symbols(limit=limit)
        return {"success": True, "data": data, "message": "Symbols retrieved"}
    except Exception as exc:
        return {"success": False, "data": [], "message": str(exc)}


def create_position(req: CreateOrderRequest) -> Dict[str, Any]:
    try:
        data = mt5_service.open_position(
            symbol=req.symbol,
            side=req.side,
            volume=req.volume,
            sl=req.sl,
            tp=req.tp,
            comment=req.comment or "MT5-VPS",
        )
        return {"success": True, "data": data, "message": "Order executed"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def close_position(req: ClosePositionRequest) -> Dict[str, Any]:
    try:
        data = mt5_service.close_position(req.ticket)
        return {"success": True, "data": data, "message": f"Position #{req.ticket} closed"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
