from fastapi import APIRouter
from controllers import backtest_controller
from models.backtest_model import BacktestRunRequest

router = APIRouter(prefix="/api/backtest", tags=["Backtest"])


@router.post("/run")
def run_local_backtest(req: BacktestRunRequest):
    return backtest_controller.run_backtest_job(req)
