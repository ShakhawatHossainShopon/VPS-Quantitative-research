from typing import Any, Dict, List
from pydantic import BaseModel


class StrategyMetadata(BaseModel):
    model_id: str
    display_name: str
    description: str
    default_config: Dict[str, Any]
    config_schema: Dict[str, Any]


class StrategiesListResponse(BaseModel):
    success: bool
    data: List[StrategyMetadata]
    message: str = "OK"
