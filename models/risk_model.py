from typing import Any, Dict, List
from pydantic import BaseModel


class RiskModelMetadata(BaseModel):
    model_id: str
    display_name: str
    description: str
    default_config: Dict[str, Any]
    config_schema: Dict[str, Any]


class RiskModelsListResponse(BaseModel):
    success: bool
    data: List[RiskModelMetadata]
    message: str = "OK"
