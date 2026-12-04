"""
Four-Step Dynamic Risk Model (Production Module)
------------------------------------------------
Converted verbatim from verified research notebook:
  quant/risk_development/four_step_dynamic_risk_model/01_four_step_dynamic_risk_model.ipynb

Core properties:
  - Hard-isolated Allocated Capital (independent of total MT5 account balance).
  - Symmetric 4-step Profit Scaling & 4-step Drawdown Defense ladders ($60 / $45 / $30 / $15).
  - Exact 16-consecutive-loss survival from Allocated Capital ($600) to Terminal Floor ($0); Profit Target $1,200.
  - Open-risk awareness via effective_balance = current_balance - open_risk_amount.
  - Enforces max_open_trades, terminal_floor cap, default HALT at target/floor, and manual rollover().
"""

from __future__ import annotations

import copy
import math
from typing import Any, Dict, List, Optional

MODEL_ID = "four_step_dynamic_risk_model"
DISPLAY_NAME = "Four-Step Dynamic Risk Model"
DESCRIPTION = (
    "Capital-isolated 4-step symmetric risk model with Profit Scaling and Drawdown Defense ladders "
    "($60 / $45 / $30 / $15), configurable Risk-to-Reward (1:1.5 default), open-risk tier step-down, "
    "max open trades guard, hard terminal floor protection (exact 16 consecutive losses), and profit rollover."
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "allocated_capital": 600.0,
    "profit_target": 1200.0,
    "terminal_floor": 0.0,
    "rr_ratio": 1.5,
    "max_open_trades": 1,
    "profit_tiers": [
        {"step": 1, "min": 600.0, "max": 840.0, "cushion": 240.0, "risk": 60.0},
        {"step": 2, "min": 840.0, "max": 1020.0, "cushion": 180.0, "risk": 45.0},
        {"step": 3, "min": 1020.0, "max": 1140.0, "cushion": 120.0, "risk": 30.0},
        {"step": 4, "min": 1140.0, "max": 1200.0, "cushion": 60.0, "risk": 15.0},
    ],
    "dd_tiers": [
        {"step": 1, "max": 600.0, "min": 360.0, "cushion": -240.0, "risk": 60.0},
        {"step": 2, "max": 360.0, "min": 180.0, "cushion": -180.0, "risk": 45.0},
        {"step": 3, "max": 180.0, "min": 60.0, "cushion": -120.0, "risk": 30.0},
        {"step": 4, "max": 60.0, "min": 0.0, "cushion": -60.0, "risk": 15.0},
    ],
}

CONFIG_SCHEMA: Dict[str, Any] = {
    "core_fields": [
        {
            "key": "allocated_capital",
            "label": "Allocated Capital",
            "type": "number",
            "step": 10,
            "min": 1,
            "default": 600.0,
            "help": "Isolated starting balance allocated to this Algo Client (independent of total MT5 balance).",
        },
        {
            "key": "profit_target",
            "label": "Profit Target",
            "type": "number",
            "step": 10,
            "min": 1,
            "default": 1200.0,
            "help": "Upper cycle balance target that triggers Profit Target Halt (ready for rollover).",
        },
        {
            "key": "terminal_floor",
            "label": "Terminal Floor",
            "type": "number",
            "step": 10,
            "min": 0,
            "default": 0.0,
            "help": "Hard lower balance floor protecting allocated capital.",
        },
        {
            "key": "rr_ratio",
            "label": "Risk-to-Reward (1:X)",
            "type": "number",
            "step": 0.1,
            "min": 0.1,
            "default": 1.5,
            "help": "Reward multiplier per unit of risk (e.g., 1.5 means 1:1.5 R:R).",
        },
        {
            "key": "max_open_trades",
            "label": "Max Open Trades",
            "type": "integer",
            "step": 1,
            "min": 1,
            "default": 1,
            "help": "Maximum simultaneous open trades allowed on the attached MT5 asset.",
        },
    ],
    "tier_tables": [
        {
            "key": "profit_tiers",
            "label": "4-Step Profit Scaling Ladder",
            "columns": ["step", "min", "max", "cushion", "risk"],
            "rows": 4,
        },
        {
            "key": "dd_tiers",
            "label": "4-Step Drawdown Defense Ladder",
            "columns": ["step", "max", "min", "cushion", "risk"],
            "rows": 4,
        },
    ],
}


def build_config(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return validated risk input configuration (uses DEFAULT_CONFIG when overrides is None)."""
    cfg: Dict[str, Any] = {
        "allocated_capital": float(DEFAULT_CONFIG["allocated_capital"]),
        "profit_target": float(DEFAULT_CONFIG["profit_target"]),
        "terminal_floor": float(DEFAULT_CONFIG["terminal_floor"]),
        "rr_ratio": float(DEFAULT_CONFIG["rr_ratio"]),
        "max_open_trades": int(DEFAULT_CONFIG["max_open_trades"]),
        "profit_tiers": [dict(t) for t in DEFAULT_CONFIG["profit_tiers"]],
        "dd_tiers": [dict(t) for t in DEFAULT_CONFIG["dd_tiers"]],
    }
    if overrides:
        for k in ("allocated_capital", "profit_target", "terminal_floor", "rr_ratio"):
            if k in overrides and overrides[k] is not None:
                cfg[k] = float(overrides[k])
        if "max_open_trades" in overrides and overrides["max_open_trades"] is not None:
            cfg["max_open_trades"] = int(overrides["max_open_trades"])
        if "profit_tiers" in overrides and overrides["profit_tiers"] is not None:
            cfg["profit_tiers"] = [
                {
                    "step": int(t["step"]),
                    "min": float(t["min"]),
                    "max": float(t["max"]),
                    "cushion": float(t["cushion"]),
                    "risk": float(t["risk"]),
                }
                for t in overrides["profit_tiers"]
            ]
        if "dd_tiers" in overrides and overrides["dd_tiers"] is not None:
            cfg["dd_tiers"] = [
                {
                    "step": int(t["step"]),
                    "max": float(t["max"]),
                    "min": float(t["min"]),
                    "cushion": float(t["cushion"]),
                    "risk": float(t["risk"]),
                }
                for t in overrides["dd_tiers"]
            ]

    if cfg["allocated_capital"] <= 0:
        raise ValueError("allocated_capital must be > 0")
    if cfg["profit_target"] <= cfg["allocated_capital"]:
        raise ValueError("profit_target must be > allocated_capital")
    if cfg["terminal_floor"] >= cfg["allocated_capital"]:
        raise ValueError("terminal_floor must be < allocated_capital")
    if cfg["rr_ratio"] <= 0:
        raise ValueError("rr_ratio must be > 0")
    if cfg["max_open_trades"] < 1:
        raise ValueError("max_open_trades must be >= 1")
    if len(cfg["profit_tiers"]) != 4:
        raise ValueError("profit_tiers must have exactly 4 steps")
    if len(cfg["dd_tiers"]) != 4:
        raise ValueError("dd_tiers must have exactly 4 steps")

    for t in cfg["profit_tiers"]:
        if t["risk"] <= 0 or t["max"] <= t["min"]:
            raise ValueError(f"Invalid profit tier step {t['step']}: require risk > 0 and max > min")
    for t in cfg["dd_tiers"]:
        if t["risk"] <= 0 or t["max"] <= t["min"]:
            raise ValueError(f"Invalid dd tier step {t['step']}: require risk > 0 and max > min")

    return cfg


class FourStepDynamicRiskModel:
    model_id = MODEL_ID
    display_name = DISPLAY_NAME
    description = DESCRIPTION

    def __init__(self, cfg: Optional[Dict[str, Any]] = None) -> None:
        self.cfg: Dict[str, Any] = build_config(cfg)
        self.allocated_capital: float = self.cfg["allocated_capital"]
        self.profit_target: float = self.cfg["profit_target"]
        self.terminal_floor: float = self.cfg["terminal_floor"]
        self.rr_ratio: float = self.cfg["rr_ratio"]
        self.max_open_trades: int = self.cfg["max_open_trades"]
        self.profit_tiers: List[Dict[str, Any]] = self.cfg["profit_tiers"]
        self.dd_tiers: List[Dict[str, Any]] = self.cfg["dd_tiers"]

        self.cycle_number: int = 1
        self.locked_profit_total: float = 0.0
        self.realized_pnl: float = 0.0
        self.halted: bool = False
        self.halt_reason: Optional[str] = None

    @property
    def current_balance(self) -> float:
        return round(self.allocated_capital + self.realized_pnl, 6)

    def get_tier(self, bal: float) -> Dict[str, Any]:
        if bal >= self.profit_target:
            return {"mode": "Target Reached", "step_name": "Profit Target Halted", "risk": 0.0}
        if bal <= self.terminal_floor:
            return {"mode": "Floor Reached", "step_name": "Terminal Floor Halted", "risk": 0.0}
        if bal == self.allocated_capital:
            return {
                "mode": "Base Balance",
                "step_name": f"Base ({self.allocated_capital:,.0f})",
                "risk": float(self.profit_tiers[0]["risk"]),
            }

        # Symmetric boundary rules:
        # Profit: min <= bal < max | DD: min < bal <= max
        for t in self.profit_tiers:
            if t["min"] <= bal < t["max"]:
                return {
                    "mode": "Profit Scaling",
                    "step_name": f"Profit Step {t['step']}",
                    "risk": float(t["risk"]),
                }
        for t in self.dd_tiers:
            if t["min"] < bal <= t["max"]:
                return {
                    "mode": "Drawdown Defense",
                    "step_name": f"DD Step {t['step']}",
                    "risk": float(t["risk"]),
                }

        return {
            "mode": "Base Balance",
            "step_name": f"Base ({self.allocated_capital:,.0f})",
            "risk": float(self.profit_tiers[0]["risk"]),
        }

    def get_next_risk(self, open_trades_count: int = 0, open_risk_amount: float = 0.0) -> Dict[str, Any]:
        bal = self.current_balance
        effective_bal = round(bal - float(open_risk_amount), 6)

        if self.halted or bal >= self.profit_target or bal <= self.terminal_floor:
            reason = self.halt_reason or (
                "PROFIT_TARGET_REACHED" if bal >= self.profit_target else "TERMINAL_FLOOR_REACHED"
            )
            return {
                "allowed": False,
                "risk_amount": 0.0,
                "rr_ratio": self.rr_ratio,
                "target_reward": 0.0,
                "current_balance": bal,
                "effective_balance": effective_bal,
                "tier": reason,
                "mode": "Halted",
                "reason": reason,
            }

        if open_trades_count >= self.max_open_trades:
            cur_tier = self.get_tier(bal)
            return {
                "allowed": False,
                "risk_amount": 0.0,
                "rr_ratio": self.rr_ratio,
                "target_reward": 0.0,
                "current_balance": bal,
                "effective_balance": effective_bal,
                "tier": cur_tier["step_name"],
                "mode": cur_tier["mode"],
                "reason": f"MAX_OPEN_TRADES_REACHED ({open_trades_count}/{self.max_open_trades})",
            }

        if effective_bal <= self.terminal_floor:
            return {
                "allowed": False,
                "risk_amount": 0.0,
                "rr_ratio": self.rr_ratio,
                "target_reward": 0.0,
                "current_balance": bal,
                "effective_balance": effective_bal,
                "tier": "Terminal Floor Protected",
                "mode": "Floor Protected",
                "reason": "OPEN_RISK_REACHED_TERMINAL_FLOOR",
            }

        tier = self.get_tier(effective_bal)
        approved_risk = round(min(tier["risk"], effective_bal - self.terminal_floor), 6)
        return {
            "allowed": True,
            "risk_amount": approved_risk,
            "rr_ratio": self.rr_ratio,
            "target_reward": round(approved_risk * self.rr_ratio, 6),
            "current_balance": bal,
            "effective_balance": effective_bal,
            "tier": tier["step_name"],
            "mode": tier["mode"],
            "reason": f"APPROVED ({tier['step_name']})",
        }

    def on_trade_closed(self, pnl: float) -> Dict[str, Any]:
        self.realized_pnl = round(self.realized_pnl + float(pnl), 6)
        bal = self.current_balance
        if bal >= self.profit_target:
            self.halted = True
            self.halt_reason = "PROFIT_TARGET_REACHED"
        elif bal <= self.terminal_floor:
            self.halted = True
            self.halt_reason = "TERMINAL_FLOOR_REACHED"
        return {
            "balance": bal,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "tier": self.get_tier(bal)["step_name"],
        }

    def rollover(self) -> Dict[str, Any]:
        """Manual rollover after halt: lock profit and restart fresh cycle at allocated_capital."""
        if self.realized_pnl > 0:
            self.locked_profit_total = round(self.locked_profit_total + self.realized_pnl, 6)
        self.cycle_number += 1
        self.realized_pnl = 0.0
        self.halted = False
        self.halt_reason = None
        return {
            "cycle": self.cycle_number,
            "balance": self.current_balance,
            "locked_profit_total": self.locked_profit_total,
        }

    @staticmethod
    def calculate_lot(entry_price: float, sl_price: float, symbol_spec: Dict[str, Any], risk_amount: float) -> float:
        sl_dist = abs(float(entry_price) - float(sl_price))
        if sl_dist <= 0 or risk_amount <= 0:
            return 0.0
        tick_size = float(symbol_spec["tick_size"])
        tick_value = float(symbol_spec["tick_value"])
        if tick_size <= 0 or tick_value <= 0:
            return 0.0
        loss_per_lot = (sl_dist / tick_size) * tick_value
        if loss_per_lot <= 0:
            return 0.0
        step = float(symbol_spec["volume_step"])
        lot = round(math.floor((float(risk_amount) / loss_per_lot) / step) * step, 8)
        if lot < float(symbol_spec["volume_min"]):
            return 0.0
        return min(lot, float(symbol_spec["volume_max"]))

    def calculate_tp(self, entry_price: float, sl_price: float, direction: str) -> float:
        """Compute Take-Profit price from entry, stop-loss, direction ('BUY'/'SELL'), and rr_ratio."""
        entry = float(entry_price)
        sl = float(sl_price)
        sl_dist = abs(entry - sl)
        tp_dist = sl_dist * self.rr_ratio
        if direction.strip().upper() == "BUY":
            return round(entry + tp_dist, 6)
        return round(entry - tp_dist, 6)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "config": copy.deepcopy(self.cfg),
            "cycle_number": self.cycle_number,
            "locked_profit_total": self.locked_profit_total,
            "realized_pnl": self.realized_pnl,
            "current_balance": self.current_balance,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FourStepDynamicRiskModel":
        inst = cls(cfg=data.get("config"))
        inst.cycle_number = int(data.get("cycle_number", 1))
        inst.locked_profit_total = float(data.get("locked_profit_total", 0.0))
        inst.realized_pnl = float(data.get("realized_pnl", 0.0))
        inst.halted = bool(data.get("halted", False))
        inst.halt_reason = data.get("halt_reason")
        return inst


MODEL_CLASS = FourStepDynamicRiskModel
