"""Universal Jupyter Research Environment backed directly by live MetaTrader5.

Usage inside any notebook under `quant/*_development/...`:
    import sys, pathlib
    ROOT = next(p for p in [pathlib.Path.cwd(), *pathlib.Path.cwd().parents] if (p / "quant").is_dir())
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from quant.lab_env import setup_quant_lab, connect_mt5, get_symbol_spec, get_ohlcv, get_ohlcv_range, get_tick
    mt5, account = connect_mt5()
"""

from __future__ import annotations

import os
import pathlib
import platform
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

import matplotlib.pyplot as plt
import MetaTrader5 as mt5
import numpy as np
import pandas as pd


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
QUANT_DIR = REPO_ROOT / "quant"

DEFAULT_MT5_PATHS = [
    r"C:\Program Files\MetaTrader 5\terminal64.exe",
    r"C:\Program Files\MetaTrader 5 EXNESS\terminal64.exe",
]

TIMEFRAME_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
    "W1": mt5.TIMEFRAME_W1,
    "MN1": mt5.TIMEFRAME_MN1,
}


def _find_terminal_path(terminal_path: Optional[str] = None) -> Optional[str]:
    if terminal_path and pathlib.Path(terminal_path).is_file():
        return terminal_path
    env_path = os.getenv("MT5_TERMINAL_PATH")
    if env_path and pathlib.Path(env_path).is_file():
        return env_path
    for candidate in DEFAULT_MT5_PATHS:
        if pathlib.Path(candidate).is_file():
            return candidate
    return None


def setup_quant_lab(notebook_title: str = "Quant Research Lab") -> Dict[str, Any]:
    """Configure Light-Mode visual defaults, pandas formatting, and repo paths."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    pd.set_option("display.max_columns", 30)
    pd.set_option("display.width", 140)
    pd.set_option("display.float_format", lambda x: f"{x:,.4f}")

    plt.rcParams.update(
        {
            "figure.facecolor": "#FFFFFF",
            "axes.facecolor": "#F8FAFC",
            "axes.edgecolor": "#CBD5E1",
            "axes.grid": True,
            "grid.color": "#E2E8F0",
            "grid.linestyle": "--",
            "grid.alpha": 0.8,
            "axes.titlesize": 12,
            "axes.titleweight": "bold",
            "axes.labelsize": 10,
            "figure.figsize": (11, 4.5),
            "font.size": 10,
        }
    )

    info = {
        "title": notebook_title,
        "repo_root": str(REPO_ROOT),
        "quant_dir": str(QUANT_DIR),
        "python": platform.python_version(),
        "pandas": pd.__version__,
        "numpy": np.__version__,
        "mt5_package": getattr(mt5, "__version__", "installed"),
    }

    print(f"[Quant Lab Ready] {notebook_title}")
    print(f"  Repo Root : {info['repo_root']}")
    print(f"  Stack     : Python {info['python']} | pandas {info['pandas']} | numpy {info['numpy']} | MetaTrader5 {info['mt5_package']}")
    return info


def connect_mt5(terminal_path: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
    """Initialize and return the live MetaTrader5 module and active account info."""
    path = _find_terminal_path(terminal_path)
    ok = mt5.initialize(path=path) if path else mt5.initialize()
    if not ok:
        raise RuntimeError(
            f"MetaTrader5 initialize failed: {mt5.last_error()} (path={path}). "
            "Make sure MetaTrader 5 terminal is open and logged in."
        )

    acc = mt5.account_info()
    if acc is None:
        raise RuntimeError(f"Connected to MT5 terminal, but no account is logged in: {mt5.last_error()}")

    currency = (acc.currency or "").upper()
    is_cent = currency == "USC" or "CENT" in (acc.server or "").upper()
    login_str = str(acc.login)
    login_masked = ("*" * max(0, len(login_str) - 3)) + login_str[-3:]
    account = {
        "login_masked": login_masked,
        "server": acc.server,
        "currency": currency,
        "is_cent": is_cent,
        "symbol_suffix": "c" if is_cent else "m",
        "balance": float(acc.balance),
        "equity": float(acc.equity),
        "leverage": int(acc.leverage),
        "terminal_path": path,
    }
    print(
        f"[MT5 Connected] Server={account['server']} | Currency={account['currency']} "
        f"| Balance={account['balance']:,.2f} | Leverage=1:{account['leverage']}"
    )
    return mt5, account


def resolve_symbol(symbol: str) -> str:
    """Resolve a base symbol (e.g. 'XAUUSD') to the active broker symbol (e.g. 'XAUUSDm' or 'XAUUSDc')."""
    if mt5.symbol_info(symbol) is not None:
        mt5.symbol_select(symbol, True)
        return symbol

    acc = mt5.account_info()
    preferred_suffix = "c" if (acc and (acc.currency or "").upper() == "USC") else "m"
    for suffix in (preferred_suffix, "m", "c", ""):
        cand = f"{symbol}{suffix}"
        if mt5.symbol_info(cand) is not None:
            mt5.symbol_select(cand, True)
            return cand

    matches = mt5.symbols_get(f"*{symbol}*") or []
    if matches:
        chosen = matches[0].name
        mt5.symbol_select(chosen, True)
        return chosen

    raise ValueError(f"Symbol '{symbol}' not found in MetaTrader 5.")


def get_symbol_spec(symbol: str) -> Dict[str, Any]:
    """Fetch live broker symbol specification directly from MetaTrader5."""
    resolved = resolve_symbol(symbol)
    s = mt5.symbol_info(resolved)
    if s is None:
        raise ValueError(f"Unable to read symbol_info for '{resolved}'.")

    return {
        "symbol": s.name,
        "digits": int(s.digits),
        "point": float(s.point),
        "tick_size": float(s.trade_tick_size),
        "tick_value": float(s.trade_tick_value),
        "contract_size": float(s.trade_contract_size),
        "volume_min": float(s.volume_min),
        "volume_max": float(s.volume_max),
        "volume_step": float(s.volume_step),
        "spread_points": int(s.spread),
        "currency_profit": s.currency_profit,
    }


def get_tick(symbol: str, wait_sec: float = 3.0) -> Dict[str, Any]:
    """Fetch live bid/ask tick directly from MetaTrader5 (waits briefly if freshly subscribed)."""
    resolved = resolve_symbol(symbol)
    deadline = time.time() + wait_sec
    t = mt5.symbol_info_tick(resolved)
    while (t is None or (t.bid == 0 and t.ask == 0)) and time.time() < deadline:
        time.sleep(0.2)
        t = mt5.symbol_info_tick(resolved)
    if t is None:
        raise RuntimeError(f"Unable to read tick for '{resolved}': {mt5.last_error()}")
    return {
        "symbol": resolved,
        "bid": float(t.bid),
        "ask": float(t.ask),
        "spread": float(t.ask - t.bid),
        "time": pd.to_datetime(t.time, unit="s", utc=True),
    }


def get_ohlcv(symbol: str, timeframe: str = "H1", count: int = 500) -> pd.DataFrame:
    """Fetch latest OHLCV candles directly from MetaTrader5 as a clean UTC DataFrame."""
    tf = TIMEFRAME_MAP.get(timeframe.upper())
    if tf is None:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Choose from: {list(TIMEFRAME_MAP)}")
    resolved = resolve_symbol(symbol)
    rates = mt5.copy_rates_from_pos(resolved, tf, 0, int(count))
    if rates is None or len(rates) == 0:
        raise RuntimeError(f"No OHLCV data returned for {resolved} ({timeframe}): {mt5.last_error()}")
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
    return df


def get_ohlcv_range(symbol: str, timeframe: str, date_from: datetime, date_to: datetime) -> pd.DataFrame:
    """Fetch date-range OHLCV candles directly from MetaTrader5 as a clean UTC DataFrame."""
    tf = TIMEFRAME_MAP.get(timeframe.upper())
    if tf is None:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Choose from: {list(TIMEFRAME_MAP)}")
    resolved = resolve_symbol(symbol)
    rates = mt5.copy_rates_range(resolved, tf, date_from, date_to)
    if rates is None or len(rates) == 0:
        raise RuntimeError(f"No OHLCV range data returned for {resolved} ({timeframe}): {mt5.last_error()}")
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
    return df
