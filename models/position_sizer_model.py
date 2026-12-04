from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class PositionSizerMetadata(BaseModel):
    model_id: str
    display_name: str
    description: str
    default_config: Dict[str, Any]
    config_schema: Dict[str, Any]


class PositionSizersListResponse(BaseModel):
    success: bool
    data: List[PositionSizerMetadata]
    message: str = "OK"


class PositionSizerPreviewRequest(BaseModel):
    symbol: str = Field(..., min_length=2)
    target_risk: float = Field(..., gt=0)
    sl_distance: float = Field(..., gt=0)
    tolerance: Optional[float] = Field(default=None, ge=0)
    model_id: str = "universal_position_sizer"
