from typing import Any, Dict, Optional
from pydantic import BaseModel, Field


class BacktestRunRequest(BaseModel):
    symbol: str = Field(default="BTCUSD", min_length=2)
    timeframe: str = Field(default="M5")
    date_from: str = Field(..., min_length=10)
    date_to: str = Field(..., min_length=10)
    auto_rollover: bool = False
    strategy_id: str = "ema_trend_pullback_atr"
    strategy_config: Optional[Dict[str, Any]] = None
    risk_model_id: str = "four_step_dynamic_risk_model"
    risk_config: Optional[Dict[str, Any]] = None
    daily_drawdown_id: str = "daily_trade_safeguard"
    daily_drawdown_config: Optional[Dict[str, Any]] = None
    position_sizer_id: str = "universal_position_sizer"
    position_sizer_config: Optional[Dict[str, Any]] = None
