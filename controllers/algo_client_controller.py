from typing import Any, Dict
from services.algo_client_service import algo_client_service


def list_clients() -> Dict[str, Any]:
    try:
        return {
            "success": True,
            "data": algo_client_service.list_clients(),
            "mt5_account_mode": algo_client_service.get_account_mode(),
            "message": "Algo clients retrieved",
        }
    except Exception as exc:
        return {"success": False, "data": [], "mt5_account_mode": "UNKNOWN", "message": str(exc)}


def get_client(client_id: int) -> Dict[str, Any]:
    try:
        item = algo_client_service.get_client(client_id)
        if not item:
            return {"success": False, "data": None, "message": f"Algo client #{client_id} not found"}
        return {
            "success": True,
            "data": item,
            "mt5_account_mode": algo_client_service.get_account_mode(),
            "message": "Algo client retrieved",
        }
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def run_demo_test_order(client_id: int) -> Dict[str, Any]:
    try:
        res = algo_client_service.execute_demo_test_order(client_id)
        return {"success": True, "data": res, "message": "Demo verification order placed"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
