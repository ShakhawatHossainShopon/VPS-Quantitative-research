"""
Universal Position Sizer (Production Module)
--------------------------------------------
Converted verbatim from verified research notebook:
  quant/position_sizing_development/universal_position_sizer/01_universal_position_sizer.ipynb

Standalone top-level sizing package compatible with ANY Risk Management Model
and ANY MT5 asset:
  1. Accepts target_risk from the active Risk Model step (e.g., $15, $20, $100).
  2. Enforces strict allowed risk band: [max(0, target_risk - tolerance), target_risk].
  3. Always selects the largest valid MT5 lot <= target_risk (closest to upper bound).
  4. Returns POSITION_SIZE_MATCHED when matched, or blocks entry with RISK_RANGE_NOT_MATCHED.
"""

from __future__ import annotations

import copy
import math
from typing import Any, Dict, Optional

MODEL_ID = "universal_position_sizer"
DISPLAY_NAME = "Universal Position Sizer"
DESCRIPTION = (
    "Calculates exact MT5 lot size inside [target_risk - tolerance, target_risk], "
    "selecting the highest valid lot closest to target_risk or raising a real-time "
    "RISK_RANGE_NOT_MATCHED alert."
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "risk_tolerance": 2.0,
}

CONFIG_SCHEMA: Dict[str, Any] = {
    "fields": [
        {
            "key": "risk_tolerance",
            "label": "Risk Tolerance ($)",
            "type": "number",
            "step": 0.5,
            "min": 0.0,
            "default": 2.0,
            "help": "Allowed downward band [target_risk - tolerance, target_risk] (e.g. $15 with $2 tolerance allows $13-$15, preferring highest valid lot).",
        },
    ],
}


def build_config(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "risk_tolerance": float(DEFAULT_CONFIG["risk_tolerance"]),
    }
    if overrides:
        if "risk_tolerance" in overrides and overrides["risk_tolerance"] is not None:
            cfg["risk_tolerance"] = float(overrides["risk_tolerance"])

    if cfg["risk_tolerance"] < 0:
        raise ValueError("risk_tolerance must be >= 0")

    return cfg


class UniversalPositionSizer:
    MODEL_ID = MODEL_ID
    DISPLAY_NAME = DISPLAY_NAME
    DESCRIPTION = DESCRIPTION
    model_id = MODEL_ID
    display_name = DISPLAY_NAME
    description = DESCRIPTION

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.cfg: Dict[str, Any] = build_config(config)
        self.risk_tolerance: float = float(self.cfg["risk_tolerance"])

    def calculate(
        self,
        target_risk: float,
        entry_price: float,
        sl_price: float,
        symbol_spec: Dict[str, Any],
        tolerance: Optional[float] = None,
    ) -> Dict[str, Any]:
        tol = self.risk_tolerance if tolerance is None else float(tolerance)
        target = float(target_risk)
        min_allowed = round(max(0.0, target - tol), 6)
        max_allowed = round(target, 6)

        sl_dist = abs(float(entry_price) - float(sl_price))
        tick_size = float(symbol_spec["tick_size"])
        tick_value = float(symbol_spec["tick_value"])
        vol_min = float(symbol_spec["volume_min"])
        vol_max = float(symbol_spec["volume_max"])
        vol_step = float(symbol_spec["volume_step"])

        if target <= 0 or sl_dist <= 0 or tick_size <= 0 or tick_value <= 0 or vol_step <= 0:
            return {
                "matched": False,
                "lot_size": 0.0,
                "actual_risk": 0.0,
                "target_risk": max_allowed,
                "min_allowed_risk": min_allowed,
                "max_allowed_risk": max_allowed,
                "alert_code": "INVALID_SIZING_INPUT",
                "message": "Invalid target_risk, SL distance, or symbol specification.",
            }

        loss_per_lot = (sl_dist / tick_size) * tick_value
        # Largest valid MT5 lot whose risk does not exceed target_risk (closest to upper bound)
        raw_lot = target / loss_per_lot
        steps = math.floor((raw_lot + 1e-12) / vol_step)
        lot = round(min(steps * vol_step, vol_max), 8)
        actual_risk = round(lot * loss_per_lot, 2)

        if lot >= vol_min and min_allowed <= actual_risk <= (max_allowed + 1e-6):
            return {
                "matched": True,
                "lot_size": lot,
                "actual_risk": actual_risk,
                "target_risk": max_allowed,
                "min_allowed_risk": min_allowed,
                "max_allowed_risk": max_allowed,
                "loss_per_lot": round(loss_per_lot, 4),
                "alert_code": "POSITION_SIZE_MATCHED",
                "message": f"Locked {lot} lot -> Risk ${actual_risk:.2f} (within ${min_allowed:.2f}-${max_allowed:.2f})",
            }

        return {
            "matched": False,
            "lot_size": 0.0,
            "closest_lot": lot,
            "actual_risk": actual_risk,
            "target_risk": max_allowed,
            "min_allowed_risk": min_allowed,
            "max_allowed_risk": max_allowed,
            "loss_per_lot": round(loss_per_lot, 4),
            "alert_code": "RISK_RANGE_NOT_MATCHED",
            "message": f"Risk Range Not Matched: Target ${min_allowed:.2f}-${max_allowed:.2f}, Closest valid lot {lot} = ${actual_risk:.2f}",
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "config": copy.deepcopy(self.cfg),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UniversalPositionSizer":
        return cls(config=data.get("config"))


MODEL_CLASS = UniversalPositionSizer
