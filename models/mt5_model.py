from typing import Any, Optional
from pydantic import BaseModel, Field


class StandardResponse(BaseModel):
    success: bool
    data: Any = None
    message: str = "OK"


class CreateOrderRequest(BaseModel):
    symbol: str = Field(..., min_length=2, max_length=32)
    side: str = Field(..., description="BUY or SELL")
    volume: float = Field(..., gt=0)
    sl: Optional[float] = Field(default=None, ge=0)
    tp: Optional[float] = Field(default=None, ge=0)
    comment: Optional[str] = Field(default="MT5-VPS", max_length=31)


class ClosePositionRequest(BaseModel):
    ticket: int = Field(..., gt=0)
