from typing import Any, Dict, List, Optional
from quant.strategies import create_strategy, list_strategies


class StrategyService:
    def list_models(self) -> List[Dict[str, Any]]:
        return list_strategies()

    def get_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in list_strategies():
            if m["model_id"] == model_id:
                return m
        return None

    def instantiate(self, model_id: str, config: Optional[Dict[str, Any]] = None) -> Any:
        return create_strategy(model_id, config)


strategy_service = StrategyService()
