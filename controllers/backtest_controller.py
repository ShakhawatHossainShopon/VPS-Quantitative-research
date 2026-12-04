from typing import Any, Dict
from models.backtest_model import BacktestRunRequest
from services.backtest_service import backtest_service


def run_backtest_job(req: BacktestRunRequest) -> Dict[str, Any]:
    try:
        payload = req.model_dump() if hasattr(req, "model_dump") else req.dict()
        result = backtest_service.run(payload)
        return {"success": True, "data": result, "message": "Backtest completed"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}
