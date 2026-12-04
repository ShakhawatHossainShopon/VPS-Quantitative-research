from typing import Any, Dict, List, Optional
from quant.daily_drawdown import create_daily_drawdown_model, list_daily_drawdown_models


class DailyDrawdownService:
    def list_models(self) -> List[Dict[str, Any]]:
        return list_daily_drawdown_models()

    def get_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in list_daily_drawdown_models():
            if m["model_id"] == model_id:
                return m
        return None

    def instantiate(self, model_id: str, config: Optional[Dict[str, Any]] = None) -> Any:
        return create_daily_drawdown_model(model_id, config)


daily_drawdown_service = DailyDrawdownService()
