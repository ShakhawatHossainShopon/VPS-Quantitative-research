from typing import Any, Dict, List, Optional
from quant.risk_management_model import create_risk_model, list_risk_models


class RiskModelService:
    def list_models(self) -> List[Dict[str, Any]]:
        return list_risk_models()

    def get_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in list_risk_models():
            if m["model_id"] == model_id:
                return m
        return None

    def instantiate(self, model_id: str, config: Optional[Dict[str, Any]] = None) -> Any:
        return create_risk_model(model_id, config)


risk_model_service = RiskModelService()
