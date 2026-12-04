import threading
from typing import Any, Dict
from core.logger import get_logger
from quant.engine.backtest_engine import run_backtest

logger = get_logger("services.backtest_service")


class BacktestService:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def run(self, job_config: Dict[str, Any]) -> Dict[str, Any]:
        # Serialize MT5 historical data access cleanly while keeping heartbeat non-blocking
        with self._lock:
            logger.info(
                "Starting backtest: symbol=%s tf=%s range=%s..%s",
                job_config.get("symbol"),
                job_config.get("timeframe"),
                job_config.get("date_from"),
                job_config.get("date_to"),
            )
            result = run_backtest(job_config)
            summary = result.get("summary") or {}
            logger.info(
                "Backtest finished: symbol=%s trades=%s net_pnl=%s",
                summary.get("symbol"),
                summary.get("total_trades"),
                summary.get("net_pnl"),
            )
            return result


backtest_service = BacktestService()
