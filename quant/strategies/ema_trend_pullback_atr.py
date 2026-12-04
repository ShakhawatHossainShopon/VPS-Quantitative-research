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

    def get_live_supervision(
        self,
        raw_df: pd.DataFrame,
        bid: float,
        ask: float,
        digits: int = 2,
        timeframe_seconds: int = 300,
        max_bars: int = 90,
    ) -> Dict[str, Any]:
        """
        Return automatic real-time supervision telemetry + compact 90-bar price/indicator series
        for Live Algo Client Supervision Dashboard (zero manual chart configuration).
        """
        fast = int(self.cfg["fast_ema"])
        slow = int(self.cfg["slow_ema"])
        atr_p = int(self.cfg["atr_period"])
        atr_mult = float(self.cfg["atr_sl_multiplier"])
        max_sp_pct = float(self.cfg["max_spread_to_sl_pct"])
        min_bars = max(slow, atr_p) + 5

        live_bid = round(float(bid), digits)
        live_ask = round(float(ask), digits)
        spread = max(0.0, float(ask) - float(bid))

        if raw_df is None or len(raw_df) < min_bars:
            return {
                "headline": f"Warming up indicators — need at least {min_bars} closed candles",
                "state_label": "INSUFFICIENT_DATA",
                "waiting_for": f"Collecting historical bars ({0 if raw_df is None else len(raw_df)}/{min_bars})",
                "spread_check": {
                    "passed": False,
                    "label": "NO",
                    "spread": round(spread, digits),
                    "sl_dist": 0.0,
                    "spread_pct_of_sl": 0.0,
                    "max_pct": round(max_sp_pct * 100.0, 2),
                    "detail": "Waiting for ATR warmup",
                },
                "strategy_checks": [
                    {"label": "Indicator Warmup", "passed": False, "status": "WAIT", "detail": f"{0 if raw_df is None else len(raw_df)}/{min_bars} bars"},
                ],
                "live_sl_dist": 0.0,
                "price_chart": {
                    "times": [],
                    "close": [],
                    "live_bid": live_bid,
                    "live_ask": live_ask,
                    "digits": digits,
                    "timeframe_seconds": timeframe_seconds,
                    "overlays": [],
                },
            }

        d = self.compute_indicators(raw_df)
        bar = d.iloc[-2]  # Strictly last CLOSED candle
        ema_f = float(bar["ema_fast"])
        ema_s = float(bar["ema_slow"])
        atr = float(bar["atr"])
        op = float(bar["open"])
        hi = float(bar["high"])
        lo = float(bar["low"])
        cl = float(bar["close"])

        is_bull = ema_f > ema_s
        trend = "BULLISH" if is_bull else "BEARISH"
        sl_dist = max(0.0, atr * atr_mult)
        spread_pct_of_sl = round((100.0 * spread / sl_dist), 2) if sl_dist > 0 else 999.9
        spread_ok = sl_dist > 0 and (spread / sl_dist) <= max_sp_pct

        # Check closed-candle pullback & confirmation
        touch_ok = (lo <= ema_f) if is_bull else (hi >= ema_f)
        confirm_ok = (cl > ema_f and cl > op) if is_bull else (cl < ema_f and cl < op)
        raw_signal = ("BUY" if is_bull else "SELL") if (touch_ok and confirm_ok) else "HOLD"

        # Distance from live price to EMA Fast
        price_diff = live_bid - ema_f
        abs_diff = abs(price_diff)
        diff_sign = "+" if price_diff >= 0 else "-"

        if raw_signal in ("BUY", "SELL") and spread_ok:
            state_label = "SIGNAL_READY"
            headline = f"{raw_signal} Setup Triggered ({trend}: EMA {fast} {'>' if is_bull else '<'} EMA {slow}) — Ready for sizing & execution"
            waiting_for = f"Closed candle confirmed {raw_signal} pullback at EMA {fast} (${ema_f:,.{digits}f})"
        elif raw_signal in ("BUY", "SELL") and not spread_ok:
            state_label = "SPREAD_BLOCKED"
            headline = f"{raw_signal} Setup Blocked by Spread Guard ({spread_pct_of_sl:.1f}% > {max_sp_pct * 100:.0f}% max)"
            waiting_for = f"Waiting for spread (${spread:.{digits}f}) to tighten below {max_sp_pct * 100:.0f}% of ATR SL (${sl_dist:.{digits}f})"
        else:
            state_label = "WATCHING_PULLBACK"
            headline = (
                f"Watching {trend} Trend (EMA {fast} {'>' if is_bull else '<'} EMA {slow}) — "
                f"Waiting for pullback to EMA {fast} (${ema_f:,.{digits}f})"
            )
            need_close = "bullish close above" if is_bull else "bearish close below"
            waiting_for = f"Live price {diff_sign}${abs_diff:,.{digits}f} from EMA {fast} — waiting for touch & {need_close} EMA {fast}"

        spread_check = {
            "passed": spread_ok,
            "label": "YES" if spread_ok else "NO",
            "spread": round(spread, digits),
            "sl_dist": round(sl_dist, digits),
            "spread_pct_of_sl": spread_pct_of_sl,
            "max_pct": round(max_sp_pct * 100.0, 2),
            "detail": (
                f"{spread_pct_of_sl:.1f}% of SL <= {max_sp_pct * 100:.0f}% (${spread:.{digits}f} / ${sl_dist:.{digits}f})"
                if spread_ok
                else f"Spread Too High: {spread_pct_of_sl:.1f}% > {max_sp_pct * 100:.0f}%"
            ),
        }

        strategy_checks = [
            {
                "label": "Trend Direction",
                "passed": True,
                "status": "YES",
                "detail": f"{trend} (EMA {fast} ${ema_f:,.{digits}f} {'>' if is_bull else '<'} EMA {slow} ${ema_s:,.{digits}f})",
            },
            {
                "label": f"Pullback Touch (EMA {fast})",
                "passed": touch_ok,
                "status": "YES" if touch_ok else "WAIT",
                "detail": (
                    f"Last closed bar touched EMA {fast}"
                    if touch_ok
                    else f"Price {diff_sign}${abs_diff:,.{digits}f} from EMA {fast}"
                ),
            },
            {
                "label": f"Spread <= {max_sp_pct * 100:.0f}% SL",
                "passed": spread_ok,
                "status": "YES" if spread_ok else "NO",
                "detail": spread_check["detail"],
            },
            {
                "label": "Closed-Candle Confirmation",
                "passed": bool(touch_ok and confirm_ok),
                "status": "YES" if (touch_ok and confirm_ok) else "WAIT",
                "detail": (
                    f"{raw_signal} candle confirmed on last close"
                    if (touch_ok and confirm_ok)
                    else f"Waiting for {'bullish' if is_bull else 'bearish'} close {'above' if is_bull else 'below'} EMA {fast}"
                ),
            },
        ]

        # Build compact 90-bar chart series (last bar updated live with current bid)
        tail = d.tail(max(10, int(max_bars))).copy()
        times_list: list[int] = []
        for ts in tail["time"]:
            if isinstance(ts, pd.Timestamp):
                times_list.append(int(ts.timestamp()))
            else:
                times_list.append(int(ts))

        closes = [round(float(v), digits) for v in tail["close"].tolist()]
        if closes:
            closes[-1] = live_bid

        ema_f_vals = [round(float(v), digits) for v in tail["ema_fast"].tolist()]
        ema_s_vals = [round(float(v), digits) for v in tail["ema_slow"].tolist()]

        price_chart = {
            "times": times_list,
            "close": closes,
            "live_bid": live_bid,
            "live_ask": live_ask,
            "digits": digits,
            "timeframe_seconds": int(timeframe_seconds),
            "overlays": [
                {"key": "ema_fast", "label": f"EMA {fast}", "color": "#2563EB", "values": ema_f_vals},
                {"key": "ema_slow", "label": f"EMA {slow}", "color": "#F59E0B", "values": ema_s_vals},
            ],
        }

        return {
            "headline": headline,
            "state_label": state_label,
            "waiting_for": waiting_for,
            "trend": trend,
            "ema_fast": round(ema_f, digits),
            "ema_slow": round(ema_s, digits),
            "atr": round(atr, digits),
            "live_sl_dist": round(sl_dist, digits),
            "candle_time": str(bar["time"]) if "time" in bar.index else "",
            "spread_check": spread_check,
            "strategy_checks": strategy_checks,
            "price_chart": price_chart,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EmaTrendPullbackAtrStrategy":
        return cls(config=data.get("config"))


MODEL_CLASS = EmaTrendPullbackAtrStrategy
