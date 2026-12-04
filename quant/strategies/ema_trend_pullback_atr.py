"""
EMA Trend Pullback + ATR SL Strategy (Production Module)
--------------------------------------------------------
Converted verbatim from verified research notebook:
  quant/strategy_development/ema_trend_pullback_atr/01_ema_trend_pullback_atr.ipynb

Core properties:
  - Evaluates strictly on the last CLOSED candle (iloc[-2]) — zero repainting.
  - BUY:  EMA(fast) > EMA(slow) AND low <= EMA(fast) AND close > EMA(fast) AND close > open
  - SELL: EMA(fast) < EMA(slow) AND high >= EMA(fast) AND close < EMA(fast) AND close < open
  - Stop-Loss: atr_sl_multiplier * ATR(atr_period) (Wilder ATR)
  - Take-Profit: SL distance * rr_ratio (configurable, default 1:1.5)
  - Live Spread Guard: skips entry if live_spread / sl_dist > max_spread_to_sl_pct.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional

import pandas as pd

MODEL_ID = "ema_trend_pullback_atr"
DISPLAY_NAME = "EMA Trend Pullback + ATR SL"
DESCRIPTION = (
    "Non-repainting EMA 20/50 trend pullback with ATR Stop-Loss, "
    "configurable Risk-to-Reward, and live spread guard."
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "fast_ema": 20,
    "slow_ema": 50,
    "atr_period": 14,
    "atr_sl_multiplier": 1.5,
    "rr_ratio": 1.5,
    "max_spread_to_sl_pct": 0.15,
}

CONFIG_SCHEMA: Dict[str, Any] = {
    "fields": [
        {
            "key": "fast_ema",
            "label": "Fast EMA Period",
            "type": "integer",
            "step": 1,
            "min": 2,
            "default": 20,
            "help": "Fast trend & pullback reference EMA period.",
        },
        {
            "key": "slow_ema",
            "label": "Slow EMA Period",
            "type": "integer",
            "step": 1,
            "min": 5,
            "default": 50,
            "help": "Slow trend direction EMA period (must exceed Fast EMA).",
        },
        {
            "key": "atr_period",
            "label": "ATR Period",
            "type": "integer",
            "step": 1,
            "min": 2,
            "default": 14,
            "help": "Wilder ATR volatility period for dynamic Stop-Loss.",
        },
        {
            "key": "atr_sl_multiplier",
            "label": "ATR SL Multiplier",
            "type": "number",
            "step": 0.1,
            "min": 0.1,
            "default": 1.5,
            "help": "Stop-Loss distance = multiplier x ATR(period).",
        },
        {
            "key": "rr_ratio",
            "label": "Risk-to-Reward (1:X)",
            "type": "number",
            "step": 0.1,
            "min": 0.1,
            "default": 1.5,
            "help": "Take-Profit multiplier per 1R of Stop-Loss distance.",
        },
        {
            "key": "max_spread_to_sl_pct",
            "label": "Max Spread / SL Ratio",
            "type": "number",
            "step": 0.01,
            "min": 0.01,
            "max": 1.0,
            "default": 0.15,
            "help": "Skip entry if live spread exceeds this fraction of SL distance (0.15 = 15%).",
        },
    ],
}


def build_config(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "fast_ema": int(DEFAULT_CONFIG["fast_ema"]),
        "slow_ema": int(DEFAULT_CONFIG["slow_ema"]),
        "atr_period": int(DEFAULT_CONFIG["atr_period"]),
        "atr_sl_multiplier": float(DEFAULT_CONFIG["atr_sl_multiplier"]),
        "rr_ratio": float(DEFAULT_CONFIG["rr_ratio"]),
        "max_spread_to_sl_pct": float(DEFAULT_CONFIG["max_spread_to_sl_pct"]),
    }
    if overrides:
        for k in ("fast_ema", "slow_ema", "atr_period"):
            if k in overrides and overrides[k] is not None:
                cfg[k] = int(overrides[k])
        for k in ("atr_sl_multiplier", "rr_ratio", "max_spread_to_sl_pct"):
            if k in overrides and overrides[k] is not None:
                cfg[k] = float(overrides[k])

    if cfg["fast_ema"] < 2:
        raise ValueError("fast_ema must be >= 2")
    if cfg["slow_ema"] <= cfg["fast_ema"]:
        raise ValueError("slow_ema must be greater than fast_ema")
    if cfg["atr_period"] < 2:
        raise ValueError("atr_period must be >= 2")
    if cfg["atr_sl_multiplier"] <= 0:
        raise ValueError("atr_sl_multiplier must be > 0")
    if cfg["rr_ratio"] <= 0:
        raise ValueError("rr_ratio must be > 0")
    if cfg["max_spread_to_sl_pct"] <= 0 or cfg["max_spread_to_sl_pct"] > 1.0:
        raise ValueError("max_spread_to_sl_pct must be within (0, 1.0]")

    return cfg


class EmaTrendPullbackAtrStrategy:
    MODEL_ID = MODEL_ID
    DISPLAY_NAME = DISPLAY_NAME
    DESCRIPTION = DESCRIPTION
    model_id = MODEL_ID
    display_name = DISPLAY_NAME
    description = DESCRIPTION

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.cfg: Dict[str, Any] = build_config(config)

    def compute_indicators(self, raw_df: pd.DataFrame) -> pd.DataFrame:
        d = raw_df.copy().reset_index(drop=True)
        fast = int(self.cfg["fast_ema"])
        slow = int(self.cfg["slow_ema"])
        atr_p = int(self.cfg["atr_period"])

        d["ema_fast"] = d["close"].ewm(span=fast, adjust=False).mean()
        d["ema_slow"] = d["close"].ewm(span=slow, adjust=False).mean()

        prev_close = d["close"].shift(1)
        tr = pd.concat(
            [
                d["high"] - d["low"],
                (d["high"] - prev_close).abs(),
                (d["low"] - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        d["atr"] = tr.ewm(alpha=1.0 / atr_p, adjust=False).mean()
        return d

    def evaluate_latest(self, raw_df: pd.DataFrame, bid: float, ask: float) -> Dict[str, Any]:
        """Evaluate the latest CLOSED candle (iloc[-2]) for zero-repainting live/backtest signal."""
        min_bars = max(int(self.cfg["slow_ema"]), int(self.cfg["atr_period"])) + 5
        if len(raw_df) < min_bars:
            return {"signal": "HOLD", "reason": "INSUFFICIENT_CANDLES"}

        d = self.compute_indicators(raw_df)
        bar = d.iloc[-2]  # Strictly last CLOSED candle (never repaints)
        ema_f, ema_s, atr = float(bar["ema_fast"]), float(bar["ema_slow"]), float(bar["atr"])
        op, hi, lo, cl = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        spread = max(0.0, float(ask) - float(bid))

        signal = "HOLD"
        reason = "NO_PULLBACK_SETUP"
        if ema_f > ema_s and lo <= ema_f and cl > ema_f and cl > op:
            signal, reason = "BUY", "UPTREND_EMA_PULLBACK_BULLISH_CLOSE"
        elif ema_f < ema_s and hi >= ema_f and cl < ema_f and cl < op:
            signal, reason = "SELL", "DOWNTREND_EMA_PULLBACK_BEARISH_CLOSE"

        candle_time = str(bar["time"]) if "time" in bar.index else ""
        indicators = {
            "candle_time": candle_time,
            "ema_fast": round(ema_f, 4),
            "ema_slow": round(ema_s, 4),
            "atr": round(atr, 4),
            "trend": "BULLISH" if ema_f > ema_s else "BEARISH",
            "spread": round(spread, 5),
        }

        if signal == "HOLD":
            return {"signal": "HOLD", "reason": reason, "indicators": indicators}

        sl_dist = atr * float(self.cfg["atr_sl_multiplier"])
        if sl_dist <= 0 or (spread / sl_dist) > float(self.cfg["max_spread_to_sl_pct"]):
            pct = (spread / sl_dist) * 100.0 if sl_dist > 0 else 999.9
            return {
                "signal": "HOLD",
                "reason": f"SPREAD_TOO_HIGH ({pct:.1f}% > {float(self.cfg['max_spread_to_sl_pct']) * 100:.0f}%)",
                "indicators": indicators,
            }

        entry = float(ask) if signal == "BUY" else float(bid)
        rr = float(self.cfg["rr_ratio"])
        tp_dist = sl_dist * rr
        sl = entry - sl_dist if signal == "BUY" else entry + sl_dist
        tp = entry + tp_dist if signal == "BUY" else entry - tp_dist

        return {
            "signal": signal,
            "entry_price": round(entry, 5),
            "sl_price": round(sl, 5),
            "tp_price": round(tp, 5),
            "sl_dist": round(sl_dist, 5),
            "rr_ratio": rr,
            "spread_pct_of_sl": round(100.0 * spread / sl_dist, 2),
            "reason": reason,
            "indicators": indicators,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "config": copy.deepcopy(self.cfg),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EmaTrendPullbackAtrStrategy":
        return cls(config=data.get("config"))


MODEL_CLASS = EmaTrendPullbackAtrStrategy
