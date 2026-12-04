from typing import Any, Dict, List, Optional
from pydantic import BaseModel


class AlgoClientSnapshot(BaseModel):
    client_id: int
    name: str
    symbol: str
    timeframe: str
    magic_number: int
    status: str
    allocated_capital: float
    valuation_equity: float
    net_pnl: float
    current_tier: str
    next_trade_risk: float
    open_trades_count: int


class AlgoClientsListResponse(BaseModel):
    success: bool
    data: List[Dict[str, Any]]
    mt5_account_mode: str = "UNKNOWN"
    message: str = "OK"
