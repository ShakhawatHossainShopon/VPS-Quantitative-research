from typing import Any, Dict, List
from pydantic import BaseModel


class DailyDrawdownModelMetadata(BaseModel):
    model_id: str
    display_name: str
    description: str
    default_config: Dict[str, Any]
    config_schema: Dict[str, Any]


class DailyDrawdownModelsListResponse(BaseModel):
    success: bool
    data: List[DailyDrawdownModelMetadata]
    message: str = "OK"
