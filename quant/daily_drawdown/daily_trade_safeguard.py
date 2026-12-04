"""
Daily Trade Safeguard (Production Daily Drawdown Guard Module)
--------------------------------------------------------------
Converted verbatim from verified research notebook:
  quant/daily_drawdown_development/daily_trade_safeguard/01_daily_trade_safeguard.ipynb

Core rules (No sessions, No 4% cap — pure & clean):
  1. Auto Daily Reset at 03:00 AM BDT (UTC+6) (`reset_hour_bdt = 3`).
  2. Max Daily Trades pause (`max_trades_daily = 6`).
  3. Max Daily Losses lockout (`max_daily_losses = 4`).
  4. Win Rate Validation pause after `min_trades_for_win_rate = 5` if `win_rate_pct < 40.0%`.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

BDT_TZ = timezone(timedelta(hours=6))

MODEL_ID = "daily_trade_safeguard"
DISPLAY_NAME = "Daily Trade Safeguard"
DESCRIPTION = (
    "Daily trade cap, daily loss-count lockout, and win-rate validation pause "
    "with automatic 03:00 AM BDT reset."
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "reset_hour_bdt": 3,
    "max_trades_daily": 6,
    "max_daily_losses": 4,
    "min_trades_for_win_rate": 5,
    "min_win_rate_pct": 40.0,
}

CONFIG_SCHEMA: Dict[str, Any] = {
    "fields": [
        {
            "key": "reset_hour_bdt",
            "label": "Daily Reset Hour (BDT 0-23)",
            "type": "integer",
            "step": 1,
            "min": 0,
            "max": 23,
            "default": 3,
            "help": "Bangladesh Time (UTC+6) hour when daily counters automatically reset (3 = 03:00 AM BDT).",
        },
        {
            "key": "max_trades_daily",
            "label": "Max Trades Daily",
            "type": "integer",
            "step": 1,
            "min": 1,
            "default": 6,
            "help": "Maximum trades allowed per trading day on this asset.",
        },
        {
            "key": "max_daily_losses",
            "label": "Max Daily Losses",
            "type": "integer",
            "step": 1,
            "min": 1,
            "default": 4,
            "help": "Pause trading until next daily reset once total daily losses reach this count.",
        },
        {
            "key": "min_trades_for_win_rate",
            "label": "Min Trades for Win Rate Check",
            "type": "integer",
            "step": 1,
            "min": 1,
            "default": 5,
            "help": "Start validating daily win rate once at least this many trades close today.",
        },
        {
            "key": "min_win_rate_pct",
            "label": "Min Win Rate (%)",
            "type": "number",
            "step": 1.0,
            "min": 0.0,
            "max": 100.0,
            "default": 40.0,
            "help": "Pause trading until tomorrow if daily win rate drops below this percentage after min trades.",
        },
    ],
}


def build_config(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "reset_hour_bdt": int(DEFAULT_CONFIG["reset_hour_bdt"]),
        "max_trades_daily": int(DEFAULT_CONFIG["max_trades_daily"]),
        "max_daily_losses": int(DEFAULT_CONFIG["max_daily_losses"]),
        "min_trades_for_win_rate": int(DEFAULT_CONFIG["min_trades_for_win_rate"]),
        "min_win_rate_pct": float(DEFAULT_CONFIG["min_win_rate_pct"]),
    }
    if overrides:
        for k in ("reset_hour_bdt", "max_trades_daily", "max_daily_losses", "min_trades_for_win_rate"):
            if k in overrides and overrides[k] is not None:
                cfg[k] = int(overrides[k])
        if "min_win_rate_pct" in overrides and overrides["min_win_rate_pct"] is not None:
            cfg["min_win_rate_pct"] = float(overrides["min_win_rate_pct"])

    if not (0 <= cfg["reset_hour_bdt"] <= 23):
        raise ValueError("reset_hour_bdt must be between 0 and 23")
    if cfg["max_trades_daily"] < 1:
        raise ValueError("max_trades_daily must be >= 1")
    if cfg["max_daily_losses"] < 1:
        raise ValueError("max_daily_losses must be >= 1")
    if cfg["min_trades_for_win_rate"] < 1:
        raise ValueError("min_trades_for_win_rate must be >= 1")
    if not (0.0 <= cfg["min_win_rate_pct"] <= 100.0):
        raise ValueError("min_win_rate_pct must be between 0 and 100")

    return cfg


class DailyTradeSafeguard:
    MODEL_ID = MODEL_ID
    DISPLAY_NAME = DISPLAY_NAME
    DESCRIPTION = DESCRIPTION
    model_id = MODEL_ID
    display_name = DISPLAY_NAME
    description = DESCRIPTION

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.cfg: Dict[str, Any] = build_config(config)
        self.current_day: Optional[str] = None
        self.trades_today: int = 0
        self.wins_today: int = 0
        self.losses_today: int = 0
        self.daily_pnl: float = 0.0
        self.paused: bool = False
        self.pause_reason: Optional[str] = None
        self.reset_day(None)

    def get_trading_day(self, dt: Optional[datetime] = None) -> str:
        now = dt if dt is not None else datetime.now(BDT_TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        bdt = now.astimezone(BDT_TZ)
        if bdt.hour < int(self.cfg["reset_hour_bdt"]):
            bdt = bdt - timedelta(days=1)
        return bdt.strftime("%Y-%m-%d")

    def reset_day(self, day_str: Optional[str]) -> None:
        self.current_day = day_str
        self.trades_today = 0
        self.wins_today = 0
        self.losses_today = 0
        self.daily_pnl = 0.0
        self.paused = False
        self.pause_reason = None

    def _sync_day(self, dt: Optional[datetime] = None) -> None:
        day = self.get_trading_day(dt)
        if self.current_day != day:
            self.reset_day(day)

    @property
    def win_rate_pct(self) -> float:
        return round(100.0 * self.wins_today / self.trades_today, 1) if self.trades_today > 0 else 0.0

    def can_trade(self, dt: Optional[datetime] = None) -> Dict[str, Any]:
        self._sync_day(dt)
        if self.trades_today >= int(self.cfg["max_trades_daily"]):
            self.paused = True
            self.pause_reason = f"MAX_DAILY_TRADES_REACHED ({self.trades_today}/{self.cfg['max_trades_daily']})"
        elif self.losses_today >= int(self.cfg["max_daily_losses"]):
            self.paused = True
            self.pause_reason = f"MAX_DAILY_LOSSES_REACHED ({self.losses_today}/{self.cfg['max_daily_losses']})"
        elif (
            self.trades_today >= int(self.cfg["min_trades_for_win_rate"])
            and self.win_rate_pct < float(self.cfg["min_win_rate_pct"])
        ):
            self.paused = True
            self.pause_reason = f"WIN_RATE_BELOW_MIN ({self.win_rate_pct}% < {self.cfg['min_win_rate_pct']}%)"
        return {
            "allowed": not self.paused,
            "trading_day": self.current_day,
            "trades_today": self.trades_today,
            "wins_today": self.wins_today,
            "losses_today": self.losses_today,
            "win_rate_pct": self.win_rate_pct,
            "daily_pnl": round(self.daily_pnl, 2),
            "reason": self.pause_reason or "SAFE_TO_TRADE",
        }

    def on_trade_closed(self, is_win: bool, pnl: float, dt: Optional[datetime] = None) -> Dict[str, Any]:
        self._sync_day(dt)
        self.trades_today += 1
        self.daily_pnl = round(self.daily_pnl + float(pnl), 6)
        if is_win:
            self.wins_today += 1
        else:
            self.losses_today += 1
        return self.can_trade(dt)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "config": copy.deepcopy(self.cfg),
            "current_day": self.current_day,
            "trades_today": self.trades_today,
            "wins_today": self.wins_today,
            "losses_today": self.losses_today,
            "daily_pnl": self.daily_pnl,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DailyTradeSafeguard":
        inst = cls(config=data.get("config"))
        inst.current_day = data.get("current_day")
        inst.trades_today = int(data.get("trades_today", 0))
        inst.wins_today = int(data.get("wins_today", 0))
        inst.losses_today = int(data.get("losses_today", 0))
        inst.daily_pnl = float(data.get("daily_pnl", 0.0))
        inst.paused = bool(data.get("paused", False))
        inst.pause_reason = data.get("pause_reason")
        return inst


MODEL_CLASS = DailyTradeSafeguard
