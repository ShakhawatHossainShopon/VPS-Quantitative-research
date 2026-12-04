"""
Unified 4-Pillar Historical Backtest Engine (Real MT5 Historical Data)
----------------------------------------------------------------------
Plugs together all 4 standalone production modules with ZERO lookahead:
  1. Strategy          -> quant.strategies.create_strategy(...)
  2. Risk Management   -> quant.risk_management_model.create_risk_model(...)
  3. Daily Drawdown    -> quant.daily_drawdown.create_daily_drawdown_model(...)
  4. Position Sizing   -> quant.position_sizing.create_position_sizer(...)

Data source: Real MetaTrader 5 historical OHLCV bars (`mt5.copy_rates_range`)
with warmup buffer bars, exact symbol specifications (`mt5.symbol_info`),
and exact per-bar historical spread (`bar['spread'] * point`).
STRICTLY READ-ONLY — NEVER places live orders on MT5.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import MetaTrader5 as mt5
import pandas as pd

from quant.daily_drawdown import create_daily_drawdown_model
from quant.position_sizing import create_position_sizer
from quant.risk_management_model import create_risk_model
from quant.strategies import create_strategy
from services.mt5_service import mt5_service

TIMEFRAME_MAP: Dict[str, Tuple[int, int]] = {
    "M1": (mt5.TIMEFRAME_M1, 60),
    "M5": (mt5.TIMEFRAME_M5, 300),
    "M15": (mt5.TIMEFRAME_M15, 900),
    "M30": (mt5.TIMEFRAME_M30, 1800),
    "H1": (mt5.TIMEFRAME_H1, 3600),
    "H4": (mt5.TIMEFRAME_H4, 14400),
    "D1": (mt5.TIMEFRAME_D1, 86400),
}


def _parse_utc_date(value: str, end_of_day: bool = False) -> datetime:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("date_from and date_to are required (YYYY-MM-DD)")
    if len(raw) == 10:
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(ts: Any) -> str:
    if isinstance(ts, pd.Timestamp):
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return ts.tz_convert("UTC").isoformat()
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc).isoformat()
    return str(ts)


def _evaluate_ema_pullback_bar(
    strategy: Any,
    bar: Any,
    bid: float,
    ask: float,
) -> Dict[str, Any]:
    """Causal evaluation of closed candle `bar` identical to EmaTrendPullbackAtrStrategy.evaluate_latest."""
    ema_f = float(bar["ema_fast"])
    ema_s = float(bar["ema_slow"])
    atr = float(bar["atr"])
    op = float(bar["open"])
    hi = float(bar["high"])
    lo = float(bar["low"])
    cl = float(bar["close"])
    spread = max(0.0, float(ask) - float(bid))

    signal = "HOLD"
    reason = "NO_PULLBACK_SETUP"
    if ema_f > ema_s and lo <= ema_f and cl > ema_f and cl > op:
        signal, reason = "BUY", "UPTREND_EMA_PULLBACK_BULLISH_CLOSE"
    elif ema_f < ema_s and hi >= ema_f and cl < ema_f and cl < op:
        signal, reason = "SELL", "DOWNTREND_EMA_PULLBACK_BEARISH_CLOSE"

    if signal == "HOLD":
        return {"signal": "HOLD", "reason": reason}

    sl_dist = atr * float(strategy.cfg["atr_sl_multiplier"])
    max_sp = float(strategy.cfg["max_spread_to_sl_pct"])
    if sl_dist <= 0 or (spread / sl_dist) > max_sp:
        pct = (spread / sl_dist) * 100.0 if sl_dist > 0 else 999.9
        return {
            "signal": "HOLD",
            "reason": f"SPREAD_TOO_HIGH ({pct:.1f}% > {max_sp * 100:.0f}%)",
            "spread_blocked": True,
        }

    entry = float(ask) if signal == "BUY" else float(bid)
    rr = float(strategy.cfg["rr_ratio"])
    tp_dist = sl_dist * rr
    sl = entry - sl_dist if signal == "BUY" else entry + sl_dist
    tp = entry + tp_dist if signal == "BUY" else entry - tp_dist

    return {
        "signal": signal,
        "entry_price": round(entry, 6),
        "sl_price": round(sl, 6),
        "tp_price": round(tp, 6),
        "sl_dist": round(sl_dist, 6),
        "rr_ratio": rr,
        "reason": reason,
    }


def _check_trade_exit_on_bar(
    trade: Dict[str, Any],
    bar_high: float,
    bar_low: float,
    bar_spread: float,
    tick_size: float,
    tick_value: float,
) -> Optional[Tuple[str, float, float]]:
    """
    Conservative SL-first intra-bar exit check using exact Bid/Ask prices:
      - BUY entered on Ask, exits on Bid (bar_low / bar_high).
      - SELL entered on Bid, exits on Ask (bar_high + bar_spread / bar_low + bar_spread).
    Returns (outcome, exit_price, pnl_usd) or None if still open.
    """
    direction = trade["direction"]
    entry = float(trade["entry"])
    sl = float(trade["sl"])
    tp = float(trade["tp"])
    lot = float(trade["lot"])

    if direction == "BUY":
        if bar_low <= sl:
            pnl = -((entry - sl) / tick_size) * tick_value * lot
            return ("LOSS", sl, round(pnl, 2))
        if bar_high >= tp:
            pnl = ((tp - entry) / tick_size) * tick_value * lot
            return ("WIN", tp, round(pnl, 2))
    else:
        ask_high = bar_high + bar_spread
        ask_low = bar_low + bar_spread
        if ask_high >= sl:
            pnl = -((sl - entry) / tick_size) * tick_value * lot
            return ("LOSS", sl, round(pnl, 2))
        if ask_low <= tp:
            pnl = ((entry - tp) / tick_size) * tick_value * lot
            return ("WIN", tp, round(pnl, 2))

    return None


def run_backtest(job_config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Execute a complete 4-pillar historical backtest on real MT5 data.
    NEVER modifies global blueprints and NEVER places live orders.
    """
    symbol_input = str(job_config.get("symbol") or "BTCUSD").strip()
    timeframe = str(job_config.get("timeframe") or "M5").strip().upper()
    if timeframe not in TIMEFRAME_MAP:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Allowed: {list(TIMEFRAME_MAP.keys())}")

    date_from_str = str(job_config.get("date_from") or "").strip()
    date_to_str = str(job_config.get("date_to") or "").strip()
    start_utc = _parse_utc_date(date_from_str, end_of_day=False)
    end_utc = _parse_utc_date(date_to_str, end_of_day=True)
    now_utc = datetime.now(timezone.utc)
    if end_utc > now_utc:
        end_utc = now_utc
    if end_utc <= start_utc:
        raise ValueError("date_to must be after date_from")

    auto_rollover = bool(job_config.get("auto_rollover", False))

    strategy_id = str(job_config.get("strategy_id") or "ema_trend_pullback_atr")
    strategy_cfg = job_config.get("strategy_config") or {}
    risk_model_id = str(job_config.get("risk_model_id") or "four_step_dynamic_risk_model")
    risk_cfg = job_config.get("risk_config") or {}
    dd_model_id = str(job_config.get("daily_drawdown_id") or "daily_trade_safeguard")
    dd_cfg = job_config.get("daily_drawdown_config") or {}
    sizer_id = str(job_config.get("position_sizer_id") or "universal_position_sizer")
    sizer_cfg = job_config.get("position_sizer_config") or {}

    # Instantiate fresh, completely independent per-run instances
    strategy = create_strategy(strategy_id, strategy_cfg)
    risk_model = create_risk_model(risk_model_id, risk_cfg)
    daily_dd = create_daily_drawdown_model(dd_model_id, dd_cfg)
    sizer = create_position_sizer(sizer_id, sizer_cfg)

    # Connect to local MT5 (read-only) and fetch symbol specs + live account balance for reference
    ok, err_msg = mt5_service.ensure_initialized()
    if not ok:
        raise RuntimeError(f"MT5 unavailable for backtest: {err_msg}")

    resolved_sym, info = mt5_service.resolve_symbol(symbol_input)
    if not info:
        raise ValueError(f"Symbol '{symbol_input}' not found in MetaTrader 5")
    mt5.symbol_select(resolved_sym, True)

    acc_info = mt5.account_info()
    live_balance_usd: Optional[float] = None
    if acc_info is not None:
        curr = (getattr(acc_info, "currency", "") or "").upper()
        bal = float(getattr(acc_info, "balance", 0.0) or 0.0)
        live_balance_usd = round(bal / 100.0, 2) if curr in ("USC", "CENT", "EUC", "GBC", "USX") else round(bal, 2)

    point = float(info.point)
    digits = int(info.digits)
    tick_size = float(info.trade_tick_size)
    tick_value = float(info.trade_tick_value)
    symbol_spec = {
        "symbol": resolved_sym,
        "tick_size": tick_size,
        "tick_value": tick_value,
        "volume_min": float(info.volume_min),
        "volume_max": float(info.volume_max),
        "volume_step": float(info.volume_step),
        "point": point,
        "digits": digits,
    }

    tf_const, tf_sec = TIMEFRAME_MAP[timeframe]
    min_warmup = max(
        int(strategy.cfg.get("slow_ema", 50)),
        int(strategy.cfg.get("atr_period", 14)),
        50,
    ) + 30
    # Add calendar cushion for weekends/holidays so MT5 returns full warmup history
    warmup_calendar_sec = max(min_warmup * tf_sec * 2, 4 * 86400)
    fetch_start = start_utc - timedelta(seconds=warmup_calendar_sec)

    rates = mt5.copy_rates_range(resolved_sym, tf_const, fetch_start, end_utc)
    if rates is None or len(rates) < (min_warmup + 2):
        raise RuntimeError(
            f"Insufficient MT5 historical bars for {resolved_sym} ({timeframe}) between {date_from_str} and {date_to_str}. "
            f"Received {0 if rates is None else len(rates)} bars."
        )

    raw_df = pd.DataFrame(rates)
    raw_df["time"] = pd.to_datetime(raw_df["time"], unit="s", utc=True)
    raw_df["spread_price"] = raw_df["spread"].astype(float) * point

    is_ema_strategy = (strategy_id == "ema_trend_pullback_atr")
    df = strategy.compute_indicators(raw_df) if is_ema_strategy else raw_df.copy().reset_index(drop=True)

    # Locate first bar inside the requested date window
    in_window_mask = df["time"] >= pd.Timestamp(start_utc)
    if not bool(in_window_mask.any()):
        raise RuntimeError(f"No historical candles found on or after {date_from_str} for {resolved_sym} ({timeframe})")
    first_window_idx = int(in_window_mask.idxmax())
    min_valid_idx = max(int(strategy.cfg.get("slow_ema", 50)), int(strategy.cfg.get("atr_period", 14))) + 5
    loop_start = max(first_window_idx, min_valid_idx)
    if loop_start >= len(df) - 1:
        raise RuntimeError(f"Not enough historical candles after warmup for {resolved_sym} ({timeframe})")

    allocated_capital = float(risk_model.allocated_capital)
    open_trades: List[Dict[str, Any]] = []
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = [
        {
            "trade_no": 0,
            "time": _format_iso_utc(df.iloc[loop_start]["time"]),
            "equity": round(allocated_capital, 2),
            "balance": round(allocated_capital, 2),
            "pnl": 0.0,
            "outcome": "START",
            "direction": None,
            "tier": f"Base ({allocated_capital:,.0f})",
            "risk": 0.0,
            "lot": 0.0,
            "entry": None,
            "sl": None,
            "tp": None,
        }
    ]
    blocked_events: List[Dict[str, Any]] = []

    blocked_daily_safeguard = 0
    blocked_position_sizer = 0
    blocked_spread_guard = 0
    position_sizer_last_alert: Optional[str] = None
    total_spread_paid_usd = 0.0
    cycles_completed = 0

    peak_equity = allocated_capital
    max_drawdown_usd = 0.0

    def record_block(ts_val: Any, code: str, message: str) -> None:
        blocked_events.append(
            {
                "time": _format_iso_utc(ts_val),
                "code": code,
                "message": message,
            }
        )
        if len(blocked_events) > 30:
            del blocked_events[0]

    def close_trade(trade: Dict[str, Any], exit_time: Any, exit_price: float, pnl: float, outcome: str) -> None:
        nonlocal cycles_completed, peak_equity, max_drawdown_usd
        exit_dt = exit_time.to_pydatetime() if isinstance(exit_time, pd.Timestamp) else exit_time
        is_win = pnl > 0

        risk_model.on_trade_closed(pnl)
        daily_dd.on_trade_closed(is_win=is_win, pnl=pnl, dt=exit_dt)

        cum_equity = round(allocated_capital + float(risk_model.locked_profit_total) + float(risk_model.realized_pnl), 2)
        cycle_bal = round(float(risk_model.current_balance), 2)

        if auto_rollover and risk_model.halted and risk_model.halt_reason == "PROFIT_TARGET_REACHED":
            risk_model.rollover()
            cycles_completed += 1
            cycle_bal = round(float(risk_model.current_balance), 2)

        if cum_equity > peak_equity:
            peak_equity = cum_equity
        dd_now = round(peak_equity - cum_equity, 2)
        if dd_now > max_drawdown_usd:
            max_drawdown_usd = dd_now

        trade_no = len(trades) + 1
        rec = {
            "trade_no": trade_no,
            "entry_time": trade["entry_time"],
            "exit_time": _format_iso_utc(exit_time),
            "direction": trade["direction"],
            "lot": trade["lot"],
            "entry": round(trade["entry"], digits),
            "sl": round(trade["sl"], digits),
            "tp": round(trade["tp"], digits),
            "exit_price": round(exit_price, digits),
            "spread_usd": round(trade["spread_usd"], 2),
            "tier": trade["tier"],
            "risk": round(trade["risk"], 2),
            "pnl": round(pnl, 2),
            "balance": cycle_bal,
            "equity": cum_equity,
            "outcome": outcome,
        }
        trades.append(rec)
        equity_curve.append(
            {
                "trade_no": trade_no,
                "time": rec["exit_time"],
                "equity": cum_equity,
                "balance": cycle_bal,
                "pnl": rec["pnl"],
                "outcome": outcome,
                "direction": trade["direction"],
                "tier": trade["tier"],
                "risk": rec["risk"],
                "lot": trade["lot"],
                "entry": rec["entry"],
                "sl": rec["sl"],
                "tp": rec["tp"],
            }
        )

    bars_scanned = 0
    total_rows = len(df)

    # Bar-by-bar strict zero-lookahead loop:
    # Closed signal bar = i; execution & intra-bar monitoring bar = i + 1
    for i in range(loop_start, total_rows - 1):
        bars_scanned += 1
        sig_bar = df.iloc[i]
        exec_bar = df.iloc[i + 1]
        exec_time = exec_bar["time"]
        exec_dt = exec_time.to_pydatetime()
        exec_open = float(exec_bar["open"])
        exec_high = float(exec_bar["high"])
        exec_low = float(exec_bar["low"])
        exec_spread = float(exec_bar["spread_price"])

        # 1. Check exits for already-open positions on exec_bar (conservative SL-first)
        if open_trades:
            still_open: List[Dict[str, Any]] = []
            for tr in open_trades:
                ex = _check_trade_exit_on_bar(tr, exec_high, exec_low, exec_spread, tick_size, tick_value)
                if ex is not None:
                    outcome, exit_price, pnl = ex
                    close_trade(tr, exec_time, exit_price, pnl, outcome)
                else:
                    still_open.append(tr)
            open_trades = still_open

        # 2. Skip new entries if Risk Model is halted
        if risk_model.halted:
            continue

        # 3. Evaluate closed candle `i` using exec_bar's real historical Bid/Ask open spread
        bid_open = exec_open
        ask_open = exec_open + exec_spread
        if is_ema_strategy:
            sig = _evaluate_ema_pullback_bar(strategy, sig_bar, bid=bid_open, ask=ask_open)
        else:
            sig = strategy.evaluate_latest(raw_df.iloc[: i + 2], bid=bid_open, ask=ask_open)

        if sig.get("signal") == "HOLD":
            reason_str = str(sig.get("reason") or "")
            if sig.get("spread_blocked") or reason_str.startswith("SPREAD_TOO_HIGH"):
                blocked_spread_guard += 1
                record_block(exec_time, "SPREAD_TOO_HIGH", reason_str)
            continue

        # 4. Daily Trade Safeguard check
        dd_chk = daily_dd.can_trade(exec_dt)
        if not dd_chk["allowed"]:
            blocked_daily_safeguard += 1
            record_block(exec_time, "DAILY_SAFEGUARD_PAUSED", str(dd_chk["reason"]))
            continue

        # 5. Risk Management Model check (with open trades & open risk deduction)
        open_count = len(open_trades)
        open_risk_sum = sum(float(t["risk"]) for t in open_trades)
        rm_chk = risk_model.get_next_risk(open_trades_count=open_count, open_risk_amount=open_risk_sum)
        if not rm_chk["allowed"]:
            if not str(rm_chk["reason"]).startswith("MAX_OPEN_TRADES"):
                record_block(exec_time, "RISK_MODEL_BLOCKED", str(rm_chk["reason"]))
            continue

        # 6. Standalone Universal Position Sizer check ([target - tol, target], highest valid lot)
        entry_fill = float(sig["entry_price"])
        sl_price = float(sig["sl_price"])
        tp_price = float(sig["tp_price"])
        sizing = sizer.calculate(
            target_risk=float(rm_chk["risk_amount"]),
            entry_price=entry_fill,
            sl_price=sl_price,
            symbol_spec=symbol_spec,
        )
        if not sizing["matched"]:
            blocked_position_sizer += 1
            position_sizer_last_alert = str(sizing.get("message") or "RISK_RANGE_NOT_MATCHED")
            record_block(exec_time, str(sizing.get("alert_code") or "RISK_RANGE_NOT_MATCHED"), position_sizer_last_alert)
            continue

        lot_size = float(sizing["lot_size"])
        actual_risk = float(sizing["actual_risk"])
        spread_usd = round(((exec_spread / tick_size) * tick_value) * lot_size, 4) if tick_size > 0 else 0.0
        total_spread_paid_usd += spread_usd

        new_trade = {
            "entry_time": _format_iso_utc(exec_time),
            "direction": sig["signal"],
            "lot": lot_size,
            "entry": entry_fill,
            "sl": sl_price,
            "tp": tp_price,
            "spread_usd": spread_usd,
            "tier": str(rm_chk["tier"]),
            "risk": actual_risk,
        }

        # Check if exec_bar itself hits SL/TP after entry (conservative SL-first)
        same_bar_exit = _check_trade_exit_on_bar(new_trade, exec_high, exec_low, exec_spread, tick_size, tick_value)
        if same_bar_exit is not None:
            outcome, exit_price, pnl = same_bar_exit
            close_trade(new_trade, exec_time, exit_price, pnl, outcome)
        else:
            open_trades.append(new_trade)

    # Mark-to-market close any remaining open positions on the final bar so PnL & equity are reconciled
    if open_trades:
        last_bar = df.iloc[-1]
        last_time = last_bar["time"]
        last_close = float(last_bar["close"])
        last_spread = float(last_bar["spread_price"])
        for tr in open_trades:
            if tr["direction"] == "BUY":
                exit_px = last_close
                pnl = ((exit_px - tr["entry"]) / tick_size) * tick_value * tr["lot"]
            else:
                exit_px = last_close + last_spread
                pnl = ((tr["entry"] - exit_px) / tick_size) * tick_value * tr["lot"]
            close_trade(tr, last_time, exit_px, round(pnl, 2), "EOD_CLOSE")
        open_trades = []

    total_trades = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    losses = sum(1 for t in trades if t["pnl"] <= 0)
    win_rate_pct = round((100.0 * wins / total_trades), 2) if total_trades > 0 else 0.0
    gross_profit = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else 0.0)

    final_equity = round(allocated_capital + float(risk_model.locked_profit_total) + float(risk_model.realized_pnl), 2)
    net_pnl = round(final_equity - allocated_capital, 2)
    return_pct = round((100.0 * net_pnl / allocated_capital), 2) if allocated_capital > 0 else 0.0

    next_preview = risk_model.get_next_risk(open_trades_count=0, open_risk_amount=0.0)
    allocated_pct_of_main = (
        round((100.0 * allocated_capital / live_balance_usd), 2)
        if live_balance_usd and live_balance_usd > 0
        else None
    )

    summary = {
        "symbol": resolved_sym,
        "timeframe": timeframe,
        "date_from": date_from_str,
        "date_to": date_to_str,
        "bars_scanned": bars_scanned,
        "allocated_capital": round(allocated_capital, 2),
        "live_balance_usd": live_balance_usd,
        "allocated_pct_of_main": allocated_pct_of_main,
        "final_equity": final_equity,
        "net_pnl": net_pnl,
        "return_pct": return_pct,
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate_pct,
        "profit_factor": profit_factor,
        "max_drawdown_usd": round(max_drawdown_usd, 2),
        "total_spread_paid_usd": round(total_spread_paid_usd, 2),
        "blocked_daily_safeguard": blocked_daily_safeguard,
        "blocked_position_sizer": blocked_position_sizer,
        "blocked_spread_guard": blocked_spread_guard,
        "current_tier": str(next_preview.get("tier") or risk_model.get_tier(risk_model.current_balance)["step_name"]),
        "next_trade_risk": round(float(next_preview.get("risk_amount", 0.0)), 2),
        "halt_reason": risk_model.halt_reason,
        "cycles_completed": cycles_completed,
        "position_sizer_last_alert": position_sizer_last_alert,
        "auto_rollover": auto_rollover,
    }

    return {
        "summary": summary,
        "equity_curve": equity_curve,
        "trades": trades,
        "blocked_events": blocked_events,
    }
