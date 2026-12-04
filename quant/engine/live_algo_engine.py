"""
Live Real Algo Client Execution Engine (`quant/engine/live_algo_engine.py`)
-------------------------------------------------------------------------
Executes live 4-pillar autonomous trading clients locally on MetaTrader 5 with:
  - Strict 1 Asset = 1 Active Algo Client enforcement
  - Total Capital Allocation Guard: sum(allocated_capital) <= Live MT5 Balance
  - Strict unique MT5 `magic_number` isolation (`810000 + client_id`)
  - Idempotent closed-deal reconciliation (`deal_ticket` PRIMARY KEY in data/vps.db)
  - Option A Pause/Stop (halts new entries; existing open trades managed by broker SL/TP)
  - Separate confirmed `FORCE_CLOSE_OPEN` closing ONLY this client's `magic_number`
  - Anti-duplicate closed-candle guard (`last_processed_bar_time`)
  - Auto-recovery from `DAILY_PAUSED` after `03:00 AM BDT` daily reset
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import MetaTrader5 as mt5
import pandas as pd

from core.database import get_connection
from core.logger import get_logger
from quant.daily_drawdown import create_daily_drawdown_model
from quant.daily_drawdown.daily_trade_safeguard import BDT_TZ, DailyTradeSafeguard
from quant.engine.backtest_engine import TIMEFRAME_MAP
from quant.position_sizing import create_position_sizer
from quant.risk_management_model import create_risk_model
from quant.risk_management_model.four_step_dynamic_risk_model import FourStepDynamicRiskModel
from quant.strategies import create_strategy
from services.mt5_service import mt5_service

logger = get_logger("quant.engine.live_algo_engine")

ACTIVE_STATUSES = ("RUNNING", "PAUSED", "DAILY_PAUSED", "TARGET_HALTED", "FLOOR_HALTED")
MAGIC_BASE = 810000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_json_loads(raw: Optional[str], fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def get_mt5_account_mode() -> str:
    """Return 'DEMO', 'REAL', 'CONTEST', or 'UNKNOWN' from live MT5 account_info()."""
    try:
        ok, _ = mt5_service.ensure_initialized()
        if not ok:
            return "UNKNOWN"
        acc = mt5.account_info()
        if acc is None:
            return "UNKNOWN"
        tm = int(getattr(acc, "trade_mode", -1))
        if tm == mt5.ACCOUNT_TRADE_MODE_DEMO:
            return "DEMO"
        if tm == mt5.ACCOUNT_TRADE_MODE_REAL:
            return "REAL"
        if tm == mt5.ACCOUNT_TRADE_MODE_CONTEST:
            return "CONTEST"
        return "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def _get_live_balance_usd() -> Tuple[Optional[float], bool]:
    """Return (balance_usd, is_cent) from live MT5 account_info()."""
    ok, _ = mt5_service.ensure_initialized()
    if not ok:
        return None, False
    acc = mt5.account_info()
    if acc is None:
        return None, False
    curr = (getattr(acc, "currency", "") or "").upper()
    is_cent = curr in ("USC", "CENT", "EUC", "GBC", "USX")
    raw_bal = float(getattr(acc, "balance", 0.0) or 0.0)
    return (round(raw_bal / 100.0, 2) if is_cent else round(raw_bal, 2)), is_cent


class LiveAlgoEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_tick_ts = time.time()
        self._mt5_was_disconnected = False
        self._was_sleep_gap = False
        self._init_tables()

    # ---------- Local SQLite Schema inside C:\mt5-vps\data\vps.db ----------
    def _init_tables(self) -> None:
        with get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_algo_clients (
                    client_id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    magic_number INTEGER NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'RUNNING',
                    started_at TEXT,
                    active_seconds INTEGER NOT NULL DEFAULT 0,
                    config_json TEXT NOT NULL,
                    risk_state_json TEXT NOT NULL,
                    dd_state_json TEXT NOT NULL,
                    last_processed_bar_time TEXT,
                    last_market_json TEXT,
                    last_sizing_json TEXT,
                    last_decision_json TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_algo_trades (
                    deal_ticket INTEGER PRIMARY KEY,
                    client_id INTEGER NOT NULL,
                    position_ticket INTEGER,
                    direction TEXT NOT NULL,
                    lot REAL NOT NULL,
                    entry_price REAL,
                    exit_price REAL,
                    sl_price REAL,
                    tp_price REAL,
                    pnl REAL NOT NULL,
                    risk_tier TEXT,
                    risk_amount REAL,
                    balance_after REAL,
                    opened_at TEXT,
                    closed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_algo_trades_client ON live_algo_trades(client_id, deal_ticket)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_algo_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL,
                    payload_json TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_algo_events_client ON live_algo_events(client_id, id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_algo_missed_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id INTEGER NOT NULL,
                    candle_time TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    signal_price REAL,
                    sl_price REAL,
                    tp_price REAL,
                    cause_code TEXT NOT NULL,
                    reason_detail TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(client_id, candle_time)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_algo_missed_client ON live_algo_missed_trades(client_id, id)"
            )
            # Safe idempotent migration for Step 14.1 rich live supervision cache column
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(live_algo_clients)").fetchall()}
            if "last_supervision_json" not in cols:
                conn.execute("ALTER TABLE live_algo_clients ADD COLUMN last_supervision_json TEXT")
        logger.info("LiveAlgoEngine SQLite tables initialized in vps.db")

    # ---------- Daemon Lifecycle ----------
    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._last_tick_ts = time.time()
            self._thread = threading.Thread(target=self._run_loop, name="live-algo-engine", daemon=True)
            self._thread.start()
            logger.info("LiveAlgoEngine daemon thread started (3s tick)")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("LiveAlgoEngine daemon thread stopped")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick_once()
            except Exception as exc:
                logger.exception("Unhandled error in LiveAlgoEngine loop: %s", exc)
            self._stop_event.wait(3.0)

    # ---------- Event Logging (Auto-pruned to latest 200 per client) ----------
    def _log_event(
        self,
        client_id: int,
        event_type: str,
        severity: str,
        message: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = _now_iso()
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO live_algo_events (client_id, event_type, severity, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(client_id),
                    str(event_type),
                    str(severity),
                    str(message),
                    json.dumps(payload) if payload is not None else None,
                    now,
                ),
            )
            conn.execute(
                """
                DELETE FROM live_algo_events
                WHERE client_id = ? AND id NOT IN (
                    SELECT id FROM live_algo_events WHERE client_id = ? ORDER BY id DESC LIMIT 200
                )
                """,
                (int(client_id), int(client_id)),
            )

    # ---------- Step 15: Missed Trades Audit & Read-Only Gap Scanner (ZERO Trading Logic Changes) ----------
    def _record_missed_trade(
        self,
        client_id: int,
        candle_time: str,
        direction: str,
        signal_price: Optional[float],
        sl_price: Optional[float],
        tp_price: Optional[float],
        cause_code: str,
        reason_detail: str,
    ) -> bool:
        """
        Idempotently record a missed BUY/SELL signal (UNIQUE(client_id, candle_time)).
        Auto-prunes to latest 200 rows per client. Returns True if a new row was inserted.
        """
        ct = str(candle_time or "").strip()
        d_up = str(direction or "").strip().upper()
        if not ct or d_up not in ("BUY", "SELL"):
            return False
        now = _now_iso()
        with get_connection() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO live_algo_missed_trades (
                    client_id, candle_time, direction, signal_price, sl_price, tp_price,
                    cause_code, reason_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(client_id),
                    ct,
                    d_up,
                    round(float(signal_price), 5) if signal_price is not None else None,
                    round(float(sl_price), 5) if sl_price is not None else None,
                    round(float(tp_price), 5) if tp_price is not None else None,
                    str(cause_code).strip().upper(),
                    str(reason_detail or "")[:400],
                    now,
                ),
            )
            inserted = cur.rowcount > 0
            if inserted:
                conn.execute(
                    """
                    DELETE FROM live_algo_missed_trades
                    WHERE client_id = ? AND id NOT IN (
                        SELECT id FROM live_algo_missed_trades WHERE client_id = ? ORDER BY id DESC LIMIT 200
                    )
                    """,
                    (int(client_id), int(client_id)),
                )
        return inserted

    def _scan_skipped_bars_readonly(
        self,
        client_id: int,
        df: pd.DataFrame,
        last_bar_time: Optional[str],
        current_closed_time: str,
        strategy: Any,
        cause_code: str,
        reason_detail: str,
    ) -> int:
        """
        Read-only Offline / Gap-Recovery Missed-Signal Scanner.
        Evaluates closed candles strictly between `last_bar_time` and `current_closed_time`
        using the untouched strategy and logs any missed BUY/SELL setups.
        NEVER opens any trade!
        """
        if not last_bar_time or not current_closed_time or df is None or len(df) < 60:
            return 0
        try:
            last_dt = pd.to_datetime(last_bar_time, utc=True)
            curr_dt = pd.to_datetime(current_closed_time, utc=True)
        except Exception:
            return 0
        if pd.isna(last_dt) or pd.isna(curr_dt) or curr_dt <= last_dt:
            return 0

        min_bars = max(int(strategy.cfg.get("slow_ema", 50)), int(strategy.cfg.get("atr_period", 14))) + 5
        times = df["time"]
        # Closed bars live in indices 0 .. len(df)-2; strictly skipped bars are last_dt < t < curr_dt
        skipped_indices = [
            idx
            for idx in range(min_bars - 2, len(df) - 2)
            if last_dt < times.iloc[idx] < curr_dt
        ]
        if not skipped_indices:
            return 0

        recorded = 0
        for idx in skipped_indices:
            # Slice so sub_df.iloc[-2] is EXACTLY df.iloc[idx] (the skipped closed candle)
            sub_df = df.iloc[: idx + 2]
            if len(sub_df) < min_bars:
                continue
            bar_close = float(df.iloc[idx]["close"])
            try:
                hist_sig = strategy.evaluate_latest(sub_df, bid=bar_close, ask=bar_close)
            except Exception:
                continue
            if hist_sig.get("signal") in ("BUY", "SELL"):
                bar_time_str = str((hist_sig.get("indicators") or {}).get("candle_time") or df.iloc[idx]["time"])
                if self._record_missed_trade(
                    client_id=client_id,
                    candle_time=bar_time_str,
                    direction=str(hist_sig["signal"]),
                    signal_price=hist_sig.get("entry_price"),
                    sl_price=hist_sig.get("sl_price"),
                    tp_price=hist_sig.get("tp_price"),
                    cause_code=cause_code,
                    reason_detail=reason_detail,
                ):
                    recorded += 1
        return recorded

    def _infer_spread_blocked_signal(
        self,
        sig: Dict[str, Any],
        strategy: Any,
        bid: float,
        ask: float,
        digits: int,
    ) -> Optional[Tuple[str, float, float, float]]:
        """Read-only helper to extract (direction, signal_price, sl_price, tp_price) when strategy skipped due to SPREAD_TOO_HIGH."""
        reason = str(sig.get("reason") or "")
        if not reason.startswith("SPREAD_TOO_HIGH"):
            return None
        ind = sig.get("indicators") or {}
        trend = str(ind.get("trend") or "").upper()
        if trend not in ("BULLISH", "BEARISH"):
            return None
        direction = "BUY" if trend == "BULLISH" else "SELL"
        entry = float(ask) if direction == "BUY" else float(bid)
        atr_val = float(ind.get("atr") or 0.0)
        sl_mult = float(strategy.cfg.get("atr_sl_multiplier", 1.5))
        rr = float(strategy.cfg.get("rr_ratio", 1.5))
        sl_dist = atr_val * sl_mult
        if sl_dist <= 0:
            return (direction, round(entry, digits), None, None)
        sl = entry - sl_dist if direction == "BUY" else entry + sl_dist
        tp = entry + sl_dist * rr if direction == "BUY" else entry - sl_dist * rr
        return (direction, round(entry, digits), round(sl, digits), round(tp, digits))

    # ---------- Model Restoration Helpers ----------
    def _load_risk_model(self, config: Dict[str, Any], risk_state: Dict[str, Any]) -> Any:
        rm_id = str(config.get("risk_model_id") or "four_step_dynamic_risk_model")
        if rm_id == "four_step_dynamic_risk_model" and risk_state:
            return FourStepDynamicRiskModel.from_dict(risk_state)
        return create_risk_model(rm_id, config.get("risk_config") or {})

    def _load_dd_model(self, config: Dict[str, Any], dd_state: Dict[str, Any]) -> Any:
        dd_id = str(config.get("daily_drawdown_id") or "daily_trade_safeguard")
        if dd_id == "daily_trade_safeguard" and dd_state:
            return DailyTradeSafeguard.from_dict(dd_state)
        return create_daily_drawdown_model(dd_id, config.get("daily_drawdown_config") or {})

    def _get_symbol_spec(self, symbol: str) -> Tuple[str, Any, Dict[str, Any]]:
        resolved_sym, info = mt5_service.resolve_symbol(symbol)
        if not info:
            raise ValueError(f"MT5 symbol '{symbol}' not available")
        mt5.symbol_select(resolved_sym, True)
        spec = {
            "symbol": resolved_sym,
            "tick_size": float(info.trade_tick_size),
            "tick_value": float(info.trade_tick_value),
            "volume_min": float(info.volume_min),
            "volume_max": float(info.volume_max),
            "volume_step": float(info.volume_step),
            "point": float(info.point),
            "digits": int(info.digits),
        }
        return resolved_sym, info, spec

    def _get_open_positions_for_magic(
        self, magic_number: int, is_cent: bool, symbol_spec: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], float, float]:
        """Return (positions_list, total_open_risk_usd, total_floating_pnl_usd) strictly for magic_number."""
        positions = mt5.positions_get() or ()
        matched: List[Dict[str, Any]] = []
        total_risk = 0.0
        total_float = 0.0

        for p in positions:
            if int(getattr(p, "magic", 0)) != int(magic_number):
                continue
            raw_pnl = float(p.profit) + float(p.swap)
            pnl_usd = round(raw_pnl / 100.0, 2) if is_cent else round(raw_pnl, 2)
            total_float += pnl_usd

            # Compute committed open risk from entry -> SL
            pos_risk = 0.0
            if float(p.sl) > 0:
                spec = symbol_spec
                if not spec or spec.get("symbol") != p.symbol:
                    si = mt5.symbol_info(p.symbol)
                    if si and si.trade_tick_size > 0 and si.trade_tick_value > 0:
                        spec = {"tick_size": float(si.trade_tick_size), "tick_value": float(si.trade_tick_value)}
                if spec and spec["tick_size"] > 0 and spec["tick_value"] > 0:
                    sl_dist = abs(float(p.price_open) - float(p.sl))
                    raw_risk = (sl_dist / spec["tick_size"]) * spec["tick_value"] * float(p.volume)
                    pos_risk = round(raw_risk / 100.0, 2) if is_cent else round(raw_risk, 2)
            total_risk += pos_risk

            matched.append(
                {
                    "ticket": int(p.ticket),
                    "symbol": p.symbol,
                    "direction": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                    "lot": float(p.volume),
                    "entry_price": float(p.price_open),
                    "current_price": float(p.price_current),
                    "sl": float(p.sl),
                    "tp": float(p.tp),
                    "open_risk_usd": pos_risk,
                    "floating_pnl": pnl_usd,
                    "opened_at": datetime.fromtimestamp(int(p.time), tz=timezone.utc).isoformat(),
                    "magic": int(p.magic),
                    "comment": str(p.comment or ""),
                }
            )
        return matched, round(total_risk, 2), round(total_float, 2)

    # ---------- Order Execution (Isolated by Unique Magic Number + Auto Filling + order_check) ----------
    def _send_algo_order(
        self,
        client_id: int,
        magic_number: int,
        symbol: str,
        direction: str,
        lot: float,
        sl: float,
        tp: float,
        tier_label: str,
    ) -> Dict[str, Any]:
        resolved_sym, sym_info = mt5_service.resolve_symbol(symbol)
        mt5.symbol_select(resolved_sym, True)
        tick = mt5.symbol_info_tick(resolved_sym)
        if tick is None or (tick.ask == 0 and tick.bid == 0):
            raise RuntimeError(f"No live MT5 tick available for {resolved_sym}")

        dir_up = direction.strip().upper()
        order_type = mt5.ORDER_TYPE_BUY if dir_up == "BUY" else mt5.ORDER_TYPE_SELL
        price = float(tick.ask) if dir_up == "BUY" else float(tick.bid)
        digits = int(sym_info.digits)
        tier_short = (tier_label or "BASE").replace(" ", "")[:16]
        comment = f"ALGO#{client_id}|{tier_short}"[:31]

        base_req: Dict[str, Any] = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": resolved_sym,
            "volume": float(lot),
            "type": order_type,
            "price": round(price, digits),
            "deviation": 30,
            "magic": int(magic_number),
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
        }
        if sl and float(sl) > 0:
            base_req["sl"] = round(float(sl), digits)
        if tp and float(tp) > 0:
            base_req["tp"] = round(float(tp), digits)

        last_err = "Unknown MT5 order error"
        for fill_mode in mt5_service._candidate_filling_modes(sym_info):
            req = dict(base_req)
            req["type_filling"] = fill_mode

            chk = mt5.order_check(req)
            if chk is not None and chk.retcode not in (0, mt5.TRADE_RETCODE_DONE):
                if chk.retcode == mt5.TRADE_RETCODE_INVALID_FILL:
                    continue
                last_err = f"order_check failed (retcode={chk.retcode}): {chk.comment}"
                # Some demo brokers return retcode != 0 on order_check for valid filling, only hard-fail on margin/stop errors
                if chk.retcode in (
                    mt5.TRADE_RETCODE_NO_MONEY,
                    mt5.TRADE_RETCODE_INVALID_STOPS,
                    mt5.TRADE_RETCODE_INVALID_VOLUME,
                    mt5.TRADE_RETCODE_MARKET_CLOSED,
                    mt5.TRADE_RETCODE_TRADE_DISABLED,
                ):
                    raise RuntimeError(last_err)

            res = mt5.order_send(req)
            if res is None:
                last_err = f"order_send returned None: {mt5.last_error()}"
                continue
            if res.retcode == mt5.TRADE_RETCODE_DONE:
                return {
                    "order_ticket": int(res.order),
                    "deal_ticket": int(res.deal),
                    "symbol": resolved_sym,
                    "direction": dir_up,
                    "lot": float(res.volume),
                    "price": float(res.price),
                    "sl": base_req.get("sl"),
                    "tp": base_req.get("tp"),
                    "magic": int(magic_number),
                    "comment": comment,
                }
            if res.retcode == mt5.TRADE_RETCODE_INVALID_FILL:
                last_err = f"Invalid filling mode {fill_mode}"
                continue
            raise RuntimeError(f"order_send rejected (retcode={res.retcode}): {res.comment}")

        raise RuntimeError(last_err)

    def _force_close_magic_positions(self, client_id: int, magic_number: int) -> List[Dict[str, Any]]:
        """Close ONLY open MT5 positions matching client's magic_number."""
        ok, err = mt5_service.ensure_initialized()
        if not ok:
            raise RuntimeError(err)

        positions = mt5.positions_get() or ()
        closed: List[Dict[str, Any]] = []
        for pos in positions:
            if int(getattr(pos, "magic", 0)) != int(magic_number):
                continue
            sym_info = mt5.symbol_info(pos.symbol)
            mt5.symbol_select(pos.symbol, True)
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                raise RuntimeError(f"No live tick to close position #{pos.ticket} ({pos.symbol})")

            is_buy = pos.type == mt5.POSITION_TYPE_BUY
            close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
            close_price = float(tick.bid) if is_buy else float(tick.ask)

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": int(pos.ticket),
                "symbol": pos.symbol,
                "volume": float(pos.volume),
                "type": close_type,
                "price": close_price,
                "deviation": 30,
                "magic": int(magic_number),
                "comment": f"ALGO#{client_id}|CLOSE"[:31],
                "type_time": mt5.ORDER_TIME_GTC,
            }
            res = mt5_service._send_with_auto_filling(req, sym_info)
            if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
                code = None if res is None else res.retcode
                msg = str(mt5.last_error()) if res is None else res.comment
                raise RuntimeError(f"Force close failed for #{pos.ticket} (retcode={code}): {msg}")

            closed.append(
                {
                    "position_ticket": int(pos.ticket),
                    "deal_ticket": int(res.deal),
                    "symbol": pos.symbol,
                    "lot": float(pos.volume),
                    "close_price": float(res.price),
                }
            )
        return closed

    # ---------- Idempotent Closed-Deal Reconciliation ----------
    def _reconcile_closed_deals(
        self,
        row: Dict[str, Any],
        risk_model: Any,
        dd_model: Any,
        is_cent: bool,
    ) -> Tuple[bool, Optional[str]]:
        """
        Reconcile unseen MT5 closing deals (DEAL_ENTRY_OUT) matching client.magic_number.
        Returns (changed, new_halt_status_if_any).
        """
        client_id = int(row["client_id"])
        magic = int(row["magic_number"])
        started_str = row.get("started_at")
        try:
            start_dt = datetime.fromisoformat(started_str.replace("Z", "+00:00")) - timedelta(days=1) if started_str else (datetime.now(timezone.utc) - timedelta(days=7))
        except Exception:
            start_dt = datetime.now(timezone.utc) - timedelta(days=7)
        end_dt = datetime.now(timezone.utc) + timedelta(days=1)

        deals = mt5.history_deals_get(start_dt, end_dt) or ()
        client_deals = [d for d in deals if int(getattr(d, "magic", 0)) == magic]
        if not client_deals:
            return False, None

        # Index entry deals by position_id to recover entry price, direction, opened_at
        entry_by_pos: Dict[int, Any] = {}
        out_deals: List[Any] = []
        for d in sorted(client_deals, key=lambda x: (int(x.time), int(x.ticket))):
            if int(d.entry) == mt5.DEAL_ENTRY_IN:
                entry_by_pos[int(d.position_id)] = d
            elif int(d.entry) in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY):
                out_deals.append(d)

        if not out_deals:
            return False, None

        with get_connection() as conn:
            seen_rows = conn.execute(
                "SELECT deal_ticket FROM live_algo_trades WHERE client_id = ?", (client_id,)
            ).fetchall()
            seen_tickets = {int(r["deal_ticket"]) for r in seen_rows}

        changed = False
        halt_status: Optional[str] = None

        for d in out_deals:
            deal_ticket = int(d.ticket)
            if deal_ticket in seen_tickets:
                continue

            raw_net = float(d.profit) + float(d.swap) + float(d.commission)
            net_pnl = round(raw_net / 100.0, 2) if is_cent else round(raw_net, 2)
            closed_dt = datetime.fromtimestamp(int(d.time), tz=timezone.utc)

            entry_d = entry_by_pos.get(int(d.position_id))
            if entry_d is not None:
                direction = "BUY" if int(entry_d.type) == mt5.DEAL_TYPE_BUY else "SELL"
                entry_price = float(entry_d.price)
                opened_at = datetime.fromtimestamp(int(entry_d.time), tz=timezone.utc).isoformat()
            else:
                direction = "SELL" if int(d.type) == mt5.DEAL_TYPE_BUY else "BUY"
                entry_price = float(d.price)
                opened_at = closed_dt.isoformat()

            pre_tier = risk_model.get_tier(risk_model.current_balance)["step_name"]
            pre_risk = risk_model.get_tier(risk_model.current_balance)["risk"]

            rm_res = risk_model.on_trade_closed(net_pnl)
            dd_res = dd_model.on_trade_closed(is_win=(net_pnl > 0), pnl=net_pnl, dt=closed_dt)
            bal_after = float(risk_model.current_balance)

            with get_connection() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO live_algo_trades (
                        deal_ticket, client_id, position_ticket, direction, lot,
                        entry_price, exit_price, sl_price, tp_price, pnl,
                        risk_tier, risk_amount, balance_after, opened_at, closed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        deal_ticket,
                        client_id,
                        int(d.position_id),
                        direction,
                        float(d.volume),
                        entry_price,
                        float(d.price),
                        None,
                        None,
                        net_pnl,
                        pre_tier,
                        float(pre_risk),
                        bal_after,
                        opened_at,
                        closed_dt.isoformat(),
                    ),
                )

            seen_tickets.add(deal_ticket)
            changed = True

            self._log_event(
                client_id,
                "TRADE_CLOSED",
                "success" if net_pnl > 0 else "warn",
                f"Closed {direction} {d.volume} lot (deal #{deal_ticket}): PnL {'+' if net_pnl >= 0 else ''}${net_pnl:.2f} | Balance ${bal_after:.2f}",
                {"deal_ticket": deal_ticket, "pnl": net_pnl, "balance_after": bal_after, "dd_reason": dd_res.get("reason")},
            )

            if rm_res.get("halted"):
                halt_reason = rm_res.get("halt_reason")
                if halt_reason == "PROFIT_TARGET_REACHED":
                    halt_status = "TARGET_HALTED"
                elif halt_reason == "TERMINAL_FLOOR_REACHED":
                    halt_status = "FLOOR_HALTED"
                self._log_event(
                    client_id,
                    "RISK_MODEL_HALTED",
                    "success" if halt_status == "TARGET_HALTED" else "error",
                    f"Risk Model halted ({halt_reason}) at balance ${bal_after:.2f}. Manual Rollover required.",
                )

        return changed, halt_status

    # ---------- Single Engine Tick ----------
    def tick_once(self) -> None:
        now_ts = time.time()
        raw_dt = now_ts - self._last_tick_ts
        self._last_tick_ts = now_ts
        # Never count sleep / offline wall-clock jumps as active running time
        if raw_dt > 20.0:
            dt_sec = 0
            self._was_sleep_gap = True
        else:
            dt_sec = max(0, min(15, int(round(raw_dt))))
            self._was_sleep_gap = False

        with self._lock:
            with get_connection() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM live_algo_clients ORDER BY client_id ASC").fetchall()]
            if not rows:
                return

            ok, _ = mt5_service.ensure_initialized()
            term = mt5.terminal_info() if ok else None
            mt5_connected = bool(ok and term and getattr(term, "connected", True) and mt5.account_info() is not None)
            if not mt5_connected:
                self._mt5_was_disconnected = True
                return
            trade_allowed = bool(term and getattr(term, "trade_allowed", False))
            _, is_cent = _get_live_balance_usd()

            for row in rows:
                try:
                    self._process_client_tick(row, dt_sec, trade_allowed, is_cent, mt5_connected=mt5_connected)
                except Exception as exc:
                    logger.warning("LiveAlgoEngine tick error on client #%s: %s", row["client_id"], exc)
            self._mt5_was_disconnected = False
            self._was_sleep_gap = False

    def _build_risk_overview(
        self,
        rm: Any,
        open_pos: List[Dict[str, Any]],
        open_risk: float,
        floating_pnl: float,
        live_bal: Optional[float],
    ) -> Dict[str, Any]:
        allocated = round(float(rm.allocated_capital), 2)
        cycle_bal = round(float(rm.current_balance), 2)
        realized_total = round(float(rm.locked_profit_total) + float(rm.realized_pnl), 2)
        valuation_bal = round(allocated + realized_total + float(floating_pnl), 2)
        effective_bal = round(cycle_bal - float(open_risk), 2)
        profit_target = round(float(rm.profit_target), 2)
        terminal_floor = round(float(rm.terminal_floor), 2)
        rr = float(rm.rr_ratio)

        tier = rm.get_tier(effective_bal)
        mode = str(tier.get("mode") or "Base Balance")
        step_name = str(tier.get("step_name") or f"Base ({allocated:,.0f})")

        active_tier_type = "base"
        active_step_num = 0
        if rm.halted or effective_bal >= profit_target:
            if rm.halt_reason == "PROFIT_TARGET_REACHED" or effective_bal >= profit_target:
                active_tier_type = "target"
            else:
                active_tier_type = "floor"
        elif effective_bal <= terminal_floor:
            active_tier_type = "floor"
        elif effective_bal == allocated:
            active_tier_type = "base"
            active_step_num = 1
        elif mode == "Profit Scaling":
            active_tier_type = "profit"
            for t in rm.profit_tiers:
                if t["min"] <= effective_bal < t["max"]:
                    active_step_num = int(t["step"])
                    break
        elif mode == "Drawdown Defense":
            active_tier_type = "dd"
            for t in rm.dd_tiers:
                if t["min"] < effective_bal <= t["max"]:
                    active_step_num = int(t["step"])
                    break

        next_info = rm.get_next_risk(open_trades_count=len(open_pos), open_risk_amount=open_risk)
        next_risk = round(float(next_info.get("risk_amount", 0.0)), 2)
        next_reward = round(next_risk * rr, 2)

        profit_tiers_out = [
            {
                "step": int(t["step"]),
                "min": round(float(t["min"]), 2),
                "max": round(float(t["max"]), 2),
                "cushion": round(float(t["cushion"]), 2),
                "risk": round(float(t["risk"]), 2),
                "reward": round(float(t["risk"]) * rr, 2),
                "is_active": (active_tier_type == "profit" and active_step_num == int(t["step"]))
                or (active_tier_type == "base" and int(t["step"]) == 1),
            }
            for t in rm.profit_tiers
        ]
        dd_tiers_out = [
            {
                "step": int(t["step"]),
                "max": round(float(t["max"]), 2),
                "min": round(float(t["min"]), 2),
                "cushion": round(float(t["cushion"]), 2),
                "risk": round(float(t["risk"]), 2),
                "reward": round(float(t["risk"]) * rr, 2),
                "is_active": (active_tier_type == "dd" and active_step_num == int(t["step"])),
            }
            for t in rm.dd_tiers
        ]

        return {
            "allocated_capital": allocated,
            "current_balance": valuation_bal,
            "cycle_balance": cycle_bal,
            "effective_balance": effective_bal,
            "open_risk_amount": round(float(open_risk), 2),
            "realized_pnl": realized_total,
            "floating_pnl": round(float(floating_pnl), 2),
            "locked_profit_total": round(float(rm.locked_profit_total), 2),
            "cycle_number": int(rm.cycle_number),
            "profit_target": profit_target,
            "terminal_floor": terminal_floor,
            "distance_to_target": round(max(0.0, profit_target - cycle_bal), 2),
            "distance_to_floor": round(max(0.0, cycle_bal - terminal_floor), 2),
            "pct_of_main_balance": round((100.0 * allocated / live_bal), 2) if live_bal and live_bal > 0 else None,
            "active_mode": mode,
            "active_step_name": step_name,
            "active_tier_type": active_tier_type,
            "active_step_number": active_step_num,
            "next_trade_risk": next_risk,
            "next_target_reward": next_reward,
            "rr_ratio": rr,
            "max_open_trades": int(rm.max_open_trades),
            "open_trades_count": len(open_pos),
            "halted": bool(rm.halted),
            "halt_reason": rm.halt_reason,
            "profit_tiers": profit_tiers_out,
            "dd_tiers": dd_tiers_out,
        }

    def _process_client_tick(
        self,
        row: Dict[str, Any],
        dt_sec: int,
        trade_allowed: bool,
        is_cent: bool,
        mt5_connected: bool = True,
    ) -> None:
        client_id = int(row["client_id"])
        status = str(row["status"])
        magic = int(row["magic_number"])
        cfg = _safe_json_loads(row["config_json"], {})
        risk_state = _safe_json_loads(row["risk_state_json"], {})
        dd_state = _safe_json_loads(row["dd_state_json"], {})

        risk_model = self._load_risk_model(cfg, risk_state)
        dd_model = self._load_dd_model(cfg, dd_state)
        strategy = create_strategy(str(cfg.get("strategy_id") or "ema_trend_pullback_atr"), cfg.get("strategy_config") or {})
        sizer = create_position_sizer(str(cfg.get("position_sizer_id") or "universal_position_sizer"), cfg.get("position_sizer_config") or {})

        # Step 15: Accurate active_seconds freeze — increment ONLY while RUNNING and MT5 is connected
        active_seconds = int(row.get("active_seconds") or 0)
        if status == "RUNNING" and mt5_connected and dt_sec > 0:
            active_seconds += dt_sec

        # 1. Reconcile closed deals (even when PAUSED/STOPPED so Option A natural SL/TP exits reconcile!)
        _, halt_status = self._reconcile_closed_deals(row, risk_model, dd_model, is_cent)
        if halt_status and status in ("RUNNING", "DAILY_PAUSED"):
            status = halt_status

        # 2. Fetch symbol spec + open positions for this magic_number
        resolved_sym, sym_info, symbol_spec = self._get_symbol_spec(str(row["symbol"]))
        open_pos, open_risk_usd, floating_pnl = self._get_open_positions_for_magic(magic, is_cent, symbol_spec)

        # 3. Refresh Live Market, Strategy Supervision & 90-bar Price Chart (non-STOPPED clients)
        tf = str(row["timeframe"]).upper()
        tf_const, tf_sec = TIMEFRAME_MAP.get(tf, (mt5.TIMEFRAME_M5, 300))
        rates = mt5.copy_rates_from_pos(resolved_sym, tf_const, 0, 240) if status != "STOPPED" else None
        tick = mt5.symbol_info_tick(resolved_sym) if status != "STOPPED" else None

        last_market = _safe_json_loads(row.get("last_market_json"), {})
        last_sizing = _safe_json_loads(row.get("last_sizing_json"), None)
        last_decision = _safe_json_loads(row.get("last_decision_json"), {})
        last_bar_time = row.get("last_processed_bar_time")
        last_supervision = _safe_json_loads(row.get("last_supervision_json"), {})

        sig: Optional[Dict[str, Any]] = None
        strat_sup: Optional[Dict[str, Any]] = None
        price_chart: Optional[Dict[str, Any]] = None
        bid = 0.0
        ask = 0.0
        digits = int(getattr(sym_info, "digits", 2) or 2)

        # Detect elapsed gap since this client's last persisted tick (for Offline / Sleep recovery scanner)
        row_gap_sec = 0.0
        try:
            if row.get("updated_at"):
                prev_upd = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                row_gap_sec = max(0.0, (datetime.now(timezone.utc) - prev_upd).total_seconds())
        except Exception:
            row_gap_sec = 0.0

        if rates is not None and len(rates) >= 60 and tick is not None:
            df = pd.DataFrame(rates)
            df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
            bid = float(tick.bid)
            ask = float(tick.ask)
            digits = int(sym_info.digits)
            sig = strategy.evaluate_latest(df, bid=bid, ask=ask)
            ind = sig.get("indicators") or {}
            atr_val = float(ind.get("atr") or 0.0)
            sl_mult = float(strategy.cfg.get("atr_sl_multiplier", 1.5))
            est_sl = atr_val * sl_mult
            spread_now = max(0.0, ask - bid)
            spread_pct = round((100.0 * spread_now / est_sl), 2) if est_sl > 0 else 0.0
            last_market = {
                "symbol": resolved_sym,
                "timeframe": tf,
                "candle_time": ind.get("candle_time") or "",
                "ema_fast": ind.get("ema_fast"),
                "ema_slow": ind.get("ema_slow"),
                "atr": ind.get("atr"),
                "trend": ind.get("trend"),
                "bid": bid,
                "ask": ask,
                "spread": round(spread_now, digits),
                "spread_pct_of_sl": spread_pct,
                "signal": sig.get("signal"),
                "reason": sig.get("reason"),
                "updated_at": _now_iso(),
            }
            if hasattr(strategy, "get_live_supervision"):
                sup_raw = strategy.get_live_supervision(
                    df,
                    bid=bid,
                    ask=ask,
                    digits=digits,
                    timeframe_seconds=tf_sec,
                    max_bars=90,
                )
                price_chart = sup_raw.pop("price_chart", None)
                now_unix = int(time.time())
                sup_raw["next_candle_close_unix"] = ((now_unix // tf_sec) + 1) * tf_sec
                sup_raw["timeframe"] = tf
                sup_raw["timeframe_seconds"] = tf_sec
                strat_sup = sup_raw

            # Step 15: Read-Only Offline / Gap-Recovery Missed-Signal Scanner (NEVER opens stale trades!)
            current_closed_time = str(ind.get("candle_time") or "")
            if last_bar_time and current_closed_time and current_closed_time != last_bar_time:
                if status == "PAUSED":
                    gap_cause = "CLIENT_PAUSED"
                    gap_detail = "Client was PAUSED while closed candle elapsed — signal skipped (no stale trade opened)"
                elif self._was_sleep_gap or row_gap_sec > max(float(tf_sec) * 1.5, 45.0):
                    gap_cause = "VPS_OFFLINE_OR_SLEEP"
                    gap_mins = max(1, int(round(row_gap_sec / 60.0)))
                    gap_detail = f"VPS was offline/sleeping (~{gap_mins}m gap) while candle closed — signal skipped (no stale trade opened)"
                elif self._mt5_was_disconnected or not trade_allowed:
                    gap_cause = "MT5_DISCONNECTED"
                    gap_detail = "MT5 was disconnected or AutoTrading disabled while candle closed — signal skipped"
                else:
                    gap_cause = "VPS_OFFLINE_OR_SLEEP"
                    gap_detail = "Missed closed candle across process restart/offline window — signal skipped (no stale trade opened)"
                missed_gap_count = self._scan_skipped_bars_readonly(
                    client_id=client_id,
                    df=df,
                    last_bar_time=last_bar_time,
                    current_closed_time=current_closed_time,
                    strategy=strategy,
                    cause_code=gap_cause,
                    reason_detail=gap_detail,
                )
                if missed_gap_count > 0:
                    self._log_event(
                        client_id,
                        f"MISSED_GAP_{gap_cause}",
                        "warn",
                        f"Audit recorded {missed_gap_count} missed historical signal(s) during {gap_cause} gap (read-only; no stale trade opened).",
                    )

        # 4. Auto-recover from DAILY_PAUSED once 03:00 AM BDT daily reset clears it
        dd_chk = dd_model.can_trade()
        if status == "DAILY_PAUSED" and dd_chk["allowed"]:
            status = "RUNNING"
            self._log_event(
                client_id,
                "DAILY_RESET_RESUMED",
                "info",
                f"Daily Safeguard reset ({dd_chk['trading_day']}) — Algo Client resumed RUNNING.",
            )

        # 5. Live Execution Pipeline (ONLY when RUNNING) + Step 15 Read-Only Live Skip Recorder
        candle_time_now = str((sig.get("indicators") or {}).get("candle_time") or "") if sig is not None else ""
        is_new_closed_bar = bool(candle_time_now and candle_time_now != last_bar_time)

        if status == "RUNNING":
            if not dd_chk["allowed"]:
                status = "DAILY_PAUSED"
                last_decision = {"action": "DAILY_PAUSED", "reason": dd_chk["reason"], "time": _now_iso()}
                self._log_event(client_id, "DAILY_SAFEGUARD_PAUSED", "warn", f"Daily Safeguard paused client: {dd_chk['reason']}")
                if is_new_closed_bar and sig is not None:
                    last_bar_time = candle_time_now
                    if sig.get("signal") in ("BUY", "SELL"):
                        self._record_missed_trade(
                            client_id, candle_time_now, sig["signal"],
                            sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                            "DAILY_SAFEGUARD_PAUSED", str(dd_chk["reason"]),
                        )
            else:
                rm_chk = risk_model.get_next_risk(open_trades_count=len(open_pos), open_risk_amount=open_risk_usd)
                if not rm_chk["allowed"]:
                    if risk_model.halted:
                        status = "TARGET_HALTED" if risk_model.halt_reason == "PROFIT_TARGET_REACHED" else "FLOOR_HALTED"
                    last_decision = {"action": "RISK_BLOCKED", "reason": rm_chk["reason"], "time": _now_iso()}
                    if is_new_closed_bar and sig is not None:
                        last_bar_time = candle_time_now
                        if sig.get("signal") in ("BUY", "SELL"):
                            rm_reason = str(rm_chk.get("reason") or "")
                            rm_cause = (
                                "MAX_OPEN_TRADES_REACHED"
                                if "MAX_OPEN" in rm_reason.upper()
                                else "RISK_HALTED"
                            )
                            self._record_missed_trade(
                                client_id, candle_time_now, sig["signal"],
                                sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                                rm_cause, rm_reason,
                            )
                elif sig is not None:
                    candle_time = candle_time_now
                    if candle_time and candle_time != last_bar_time:
                        # Strictly process each new closed candle ONCE (anti-duplicate guard)
                        last_bar_time = candle_time
                        if sig.get("signal") in ("BUY", "SELL"):
                            if not trade_allowed:
                                last_decision = {
                                    "action": "TRADE_DISABLED",
                                    "reason": "MT5 AutoTrading (Algo Trading) button is disabled in terminal",
                                    "time": _now_iso(),
                                }
                                self._log_event(client_id, "MT5_AUTOTRADING_OFF", "error", last_decision["reason"])
                                self._record_missed_trade(
                                    client_id, candle_time, sig["signal"],
                                    sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                                    "MT5_DISCONNECTED", last_decision["reason"],
                                )
                            else:
                                sizing = sizer.calculate(
                                    target_risk=float(rm_chk["risk_amount"]),
                                    entry_price=float(sig["entry_price"]),
                                    sl_price=float(sig["sl_price"]),
                                    symbol_spec=symbol_spec,
                                )
                                last_sizing = {**sizing, "time": _now_iso()}
                                if not sizing["matched"]:
                                    last_decision = {
                                        "action": "SIZER_BLOCKED",
                                        "reason": sizing["message"],
                                        "alert_code": sizing["alert_code"],
                                        "time": _now_iso(),
                                    }
                                    self._log_event(
                                        client_id,
                                        sizing["alert_code"],
                                        "warn",
                                        sizing["message"],
                                        last_sizing,
                                    )
                                    self._record_missed_trade(
                                        client_id, candle_time, sig["signal"],
                                        sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                                        "RISK_RANGE_NOT_MATCHED", str(sizing["message"]),
                                    )
                                else:
                                    try:
                                        order_res = self._send_algo_order(
                                            client_id=client_id,
                                            magic_number=magic,
                                            symbol=resolved_sym,
                                            direction=sig["signal"],
                                            lot=float(sizing["lot_size"]),
                                            sl=float(sig["sl_price"]),
                                            tp=float(sig["tp_price"]),
                                            tier_label=str(rm_chk["tier"]),
                                        )
                                        last_decision = {
                                            "action": f"EXECUTED_{sig['signal']}",
                                            "reason": f"Order #{order_res['order_ticket']} | {order_res['lot']} lot @ {order_res['price']} | Risk ${sizing['actual_risk']:.2f}",
                                            "order_ticket": order_res["order_ticket"],
                                            "time": _now_iso(),
                                        }
                                        self._log_event(
                                            client_id,
                                            "ORDER_EXECUTED",
                                            "success",
                                            last_decision["reason"],
                                            order_res,
                                        )
                                    except Exception as ord_exc:
                                        last_decision = {
                                            "action": "ORDER_ERROR",
                                            "reason": str(ord_exc),
                                            "time": _now_iso(),
                                        }
                                        self._log_event(client_id, "ORDER_ERROR", "error", str(ord_exc))
                                        self._record_missed_trade(
                                            client_id, candle_time, sig["signal"],
                                            sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                                            "MT5_DISCONNECTED", f"MT5 order execution error: {ord_exc}",
                                        )
                        else:
                            # Record raw setup skipped by strategy's untouched SPREAD_TOO_HIGH filter
                            sp_blocked = self._infer_spread_blocked_signal(sig, strategy, bid, ask, digits)
                            if sp_blocked is not None:
                                sp_dir, sp_px, sp_sl, sp_tp = sp_blocked
                                self._record_missed_trade(
                                    client_id, candle_time, sp_dir, sp_px, sp_sl, sp_tp,
                                    "SPREAD_TOO_HIGH", str(sig.get("reason") or "SPREAD_TOO_HIGH"),
                                )
                            last_decision = {
                                "action": "HOLD",
                                "reason": str(sig.get("reason") or "NO_PULLBACK_SETUP"),
                                "candle_time": candle_time,
                                "time": _now_iso(),
                            }
        elif status != "STOPPED" and is_new_closed_bar and sig is not None:
            # Non-running active states (PAUSED / DAILY_PAUSED / TARGET_HALTED / FLOOR_HALTED):
            # Advance processed bar marker and log any missed signal read-only so Resume never fires stale bars.
            last_bar_time = candle_time_now
            if sig.get("signal") in ("BUY", "SELL"):
                if status == "PAUSED":
                    st_cause, st_detail = "CLIENT_PAUSED", "Client is PAUSED (Option A) — signal skipped"
                elif status == "DAILY_PAUSED":
                    st_cause, st_detail = "DAILY_SAFEGUARD_PAUSED", str(dd_chk.get("reason") or "Daily Safeguard paused")
                else:
                    st_cause, st_detail = "RISK_HALTED", str(risk_model.halt_reason or status)
                self._record_missed_trade(
                    client_id, candle_time_now, sig["signal"],
                    sig.get("entry_price"), sig.get("sl_price"), sig.get("tp_price"),
                    st_cause, st_detail,
                )
            else:
                sp_blocked = self._infer_spread_blocked_signal(sig, strategy, bid, ask, digits)
                if sp_blocked is not None:
                    sp_dir, sp_px, sp_sl, sp_tp = sp_blocked
                    self._record_missed_trade(
                        client_id, candle_time_now, sp_dir, sp_px, sp_sl, sp_tp,
                        "SPREAD_TOO_HIGH", str(sig.get("reason") or "SPREAD_TOO_HIGH"),
                    )

        # 6. Build Real-Time Readiness Gates (YES/NO every tick using live ATR SL & UniversalPositionSizer!)
        rm_live_chk = risk_model.get_next_risk(open_trades_count=len(open_pos), open_risk_amount=open_risk_usd)
        dd_live_chk = dd_model.can_trade()
        live_sl_dist = float((strat_sup or {}).get("live_sl_dist") or 0.0)
        live_entry_ref = float(tick.ask) if tick is not None else float(last_market.get("ask") or 0.0)
        next_target_risk = float(rm_live_chk.get("risk_amount") or 0.0)
        if next_target_risk <= 0:
            next_target_risk = float(risk_model.get_tier(risk_model.current_balance).get("risk") or 0.0)

        if live_sl_dist > 0 and live_entry_ref > 0 and next_target_risk > 0:
            live_sz = sizer.calculate(
                target_risk=next_target_risk,
                entry_price=live_entry_ref,
                sl_price=live_entry_ref - live_sl_dist,
                symbol_spec=symbol_spec,
            )
            pos_band = {
                "in_band": bool(live_sz["matched"]),
                "label": "YES" if live_sz["matched"] else "NO",
                "target_risk": float(live_sz["target_risk"]),
                "min_allowed": float(live_sz["min_allowed_risk"]),
                "max_allowed": float(live_sz["max_allowed_risk"]),
                "lot_size": float(live_sz["lot_size"]),
                "closest_lot": float(live_sz.get("closest_lot", live_sz["lot_size"])),
                "actual_risk": float(live_sz["actual_risk"]),
                "alert_code": str(live_sz["alert_code"]),
                "message": str(live_sz["message"]),
            }
        else:
            pos_band = {
                "in_band": False,
                "label": "NO",
                "target_risk": next_target_risk,
                "min_allowed": max(0.0, round(next_target_risk - float(sizer.risk_tolerance), 2)),
                "max_allowed": next_target_risk,
                "lot_size": 0.0,
                "closest_lot": 0.0,
                "actual_risk": 0.0,
                "alert_code": "WAITING_MARKET_DATA",
                "message": "Waiting for live MT5 tick & ATR SL distance",
            }

        spread_chk = (strat_sup or {}).get("spread_check") or {
            "passed": False,
            "label": "NO",
            "detail": "Waiting for spread data",
        }
        engine_ok = (status == "RUNNING") and bool(trade_allowed)
        dd_ok = bool(dd_live_chk["allowed"])
        rm_ok = bool(rm_live_chk["allowed"])
        sz_ok = bool(pos_band["in_band"])
        sp_ok = bool(spread_chk.get("passed"))

        gates = [
            {
                "key": "engine",
                "name": "Engine & MT5",
                "passed": engine_ok,
                "label": "YES" if engine_ok else "NO",
                "detail": (
                    "RUNNING · MT5 Algo Trading Enabled"
                    if engine_ok
                    else (f"Status is {status}" if status != "RUNNING" else "MT5 AutoTrading Disabled")
                ),
            },
            {
                "key": "daily_safeguard",
                "name": "Daily Safeguard",
                "passed": dd_ok,
                "label": "YES" if dd_ok else "NO",
                "detail": (
                    f"{dd_live_chk['trades_today']}/{dd_model.cfg['max_trades_daily']}T · "
                    f"{dd_live_chk['losses_today']}/{dd_model.cfg['max_daily_losses']}L · "
                    f"WR {dd_live_chk['win_rate_pct']}% · {dd_live_chk['reason']}"
                ),
            },
            {
                "key": "risk_model",
                "name": "Risk Model & Open Cap",
                "passed": rm_ok,
                "label": "YES" if rm_ok else "NO",
                "detail": (
                    f"{rm_live_chk['tier']} · Open {len(open_pos)}/{risk_model.max_open_trades} · Next ${rm_live_chk['risk_amount']:.2f}"
                    if rm_ok
                    else str(rm_live_chk["reason"])
                ),
            },
            {
                "key": "position_sizing",
                "name": "Position Sizing Band",
                "passed": sz_ok,
                "label": "YES" if sz_ok else "NO",
                "detail": (
                    f"In ${pos_band['min_allowed']:.2f}–${pos_band['max_allowed']:.2f} ({pos_band['lot_size']} lot = ${pos_band['actual_risk']:.2f})"
                    if sz_ok
                    else f"{pos_band['alert_code']} — {pos_band['message']}"
                ),
            },
            {
                "key": "spread",
                "name": "Spread Condition",
                "passed": sp_ok,
                "label": "YES" if sp_ok else "NO",
                "detail": str(spread_chk.get("detail") or ""),
            },
        ]

        can_trade_now = engine_ok and dd_ok and rm_ok and sz_ok and sp_ok
        failed_gate = next((g for g in gates if not g["passed"]), None)
        master_reason = "All 5 live execution gates PASSED — ready on next signal" if can_trade_now else f"Blocked by {failed_gate['name']}: {failed_gate['detail']}"

        readiness_gates = {
            "can_trade_now": can_trade_now,
            "label": "YES" if can_trade_now else "NO",
            "master_reason": master_reason,
            "position_sizing_band": pos_band,
            "gates": gates,
        }

        last_supervision = {
            "strategy_supervision": strat_sup,
            "readiness_gates": readiness_gates,
            "price_chart": price_chart,
        }

        # Persist state
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE live_algo_clients
                SET status = ?, active_seconds = ?, risk_state_json = ?, dd_state_json = ?,
                    last_processed_bar_time = ?, last_market_json = ?, last_sizing_json = ?,
                    last_decision_json = ?, last_supervision_json = ?, updated_at = ?
                WHERE client_id = ?
                """,
                (
                    status,
                    active_seconds,
                    json.dumps(risk_model.to_dict()),
                    json.dumps(dd_model.to_dict()),
                    last_bar_time,
                    json.dumps(last_market),
                    json.dumps(last_sizing) if last_sizing is not None else None,
                    json.dumps(last_decision),
                    json.dumps(last_supervision),
                    _now_iso(),
                    client_id,
                ),
            )

    # ---------- Remote Command Handlers ----------
    def execute_command(self, cmd: Dict[str, Any]) -> Tuple[bool, str]:
        action = str(cmd.get("action") or "").upper()
        client_id = int(cmd.get("client_id") or 0)
        payload = cmd.get("payload") or {}

        with self._lock:
            if action == "CREATE_START":
                return self._cmd_create_start(client_id, payload)
            if action == "PAUSE":
                return self._cmd_set_status(client_id, "PAUSED", "Algo Client paused (Option A: existing open trades continue to broker SL/TP).")
            if action == "RESUME":
                return self._cmd_resume(client_id)
            if action == "STOP":
                return self._cmd_set_status(client_id, "STOPPED", "Algo Client stopped (Option A: no new entries; open trades remain managed by broker SL/TP).")
            if action == "FORCE_CLOSE_OPEN":
                return self._cmd_force_close(client_id)
            if action == "ROLLOVER":
                return self._cmd_rollover(client_id, payload)
            if action == "UPDATE_CONFIG":
                return self._cmd_update_config(client_id, payload)
            if action == "DELETE":
                return self._cmd_delete(client_id)
            return False, f"Unknown algo command action: {action}"

    def _get_other_active_used_capital(self, exclude_client_id: int) -> float:
        """
        Step 15.1 Conservation-of-Money Guard:
        Sum live `risk_model.current_balance` (`allocated_capital + realized_pnl`) across
        all other active (non-STOPPED) Algo Clients, NOT static starting capital.
        """
        with get_connection() as conn:
            other_rows = conn.execute(
                "SELECT config_json, risk_state_json FROM live_algo_clients WHERE status != 'STOPPED' AND client_id != ?",
                (int(exclude_client_id),),
            ).fetchall()
        used = 0.0
        for r in other_rows:
            cfg = _safe_json_loads(r["config_json"], {})
            rs = _safe_json_loads(r["risk_state_json"], {})
            try:
                rm = self._load_risk_model(cfg, rs)
                used += max(0.0, float(rm.current_balance))
            except Exception:
                used += max(0.0, float((rs.get("config") or {}).get("allocated_capital", 0.0)))
        return round(used, 2)

    def _cmd_create_start(self, client_id: int, payload: Dict[str, Any]) -> Tuple[bool, str]:
        if client_id <= 0:
            return False, "Invalid client_id"
        symbol_raw = str(payload.get("symbol") or "").strip()
        timeframe = str(payload.get("timeframe") or "M5").strip().upper()
        name = str(payload.get("name") or f"Algo #{client_id}").strip()
        if timeframe not in TIMEFRAME_MAP:
            return False, f"Unsupported timeframe '{timeframe}'"

        resolved_sym, _, _ = self._get_symbol_spec(symbol_raw)
        magic = MAGIC_BASE + client_id

        # Hard Guard 1: Strict 1 Asset = 1 Active Algo Client
        with get_connection() as conn:
            conflict = conn.execute(
                "SELECT client_id, name FROM live_algo_clients WHERE UPPER(symbol) = UPPER(?) AND status != 'STOPPED' AND client_id != ?",
                (resolved_sym, client_id),
            ).fetchone()
            if conflict:
                return False, f"Symbol {resolved_sym} already has an active Algo Client (#{conflict['client_id']} {conflict['name']})"

        # Hard Guard 2 (Step 15.1): sum(other active current_balance) + new_allocated <= Live MT5 Balance
        rm_cfg = payload.get("risk_config") or {}
        new_alloc = float(rm_cfg.get("allocated_capital", 2000.0))
        used_capital = self._get_other_active_used_capital(client_id)

        live_bal, _ = _get_live_balance_usd()
        if live_bal is not None and (used_capital + new_alloc) > (live_bal + 0.01):
            rem = round(max(0.0, live_bal - used_capital), 2)
            return (
                False,
                f"Total active capital (${used_capital + new_alloc:.2f}) exceeds Live MT5 Balance (${live_bal:.2f}). Remaining unallocated: ${rem:.2f}",
            )

        risk_model = create_risk_model(str(payload.get("risk_model_id") or "four_step_dynamic_risk_model"), rm_cfg)
        dd_model = create_daily_drawdown_model(str(payload.get("daily_drawdown_id") or "daily_trade_safeguard"), payload.get("daily_drawdown_config") or {})
        # Validate strategy & sizer configs upfront
        create_strategy(str(payload.get("strategy_id") or "ema_trend_pullback_atr"), payload.get("strategy_config") or {})
        create_position_sizer(str(payload.get("position_sizer_id") or "universal_position_sizer"), payload.get("position_sizer_config") or {})

        now = _now_iso()
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO live_algo_clients (
                    client_id, name, symbol, timeframe, magic_number, status,
                    started_at, active_seconds, config_json, risk_state_json, dd_state_json,
                    last_processed_bar_time, last_market_json, last_sizing_json, last_decision_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, 0, ?, ?, ?, NULL, '{}', NULL, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    name=excluded.name, symbol=excluded.symbol, timeframe=excluded.timeframe,
                    status='RUNNING', config_json=excluded.config_json,
                    risk_state_json=excluded.risk_state_json, dd_state_json=excluded.dd_state_json,
                    updated_at=excluded.updated_at
                """,
                (
                    client_id,
                    name,
                    resolved_sym,
                    timeframe,
                    magic,
                    now,
                    json.dumps(payload),
                    json.dumps(risk_model.to_dict()),
                    json.dumps(dd_model.to_dict()),
                    json.dumps({"action": "STARTED", "reason": "Algo Client created and started", "time": now}),
                    now,
                ),
            )
        self._log_event(
            client_id,
            "CLIENT_STARTED",
            "success",
            f"Started {name} on {resolved_sym} ({timeframe}) | Magic #{magic} | Allocated ${new_alloc:.2f}",
        )
        return True, f"Started Algo Client #{client_id} on {resolved_sym} (Magic {magic})"

    def _cmd_set_status(self, client_id: int, new_status: str, msg: str) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT client_id FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return False, f"Algo Client #{client_id} not found on laptop"
            conn.execute(
                "UPDATE live_algo_clients SET status = ?, updated_at = ? WHERE client_id = ?",
                (new_status, _now_iso(), client_id),
            )
        self._log_event(client_id, f"STATUS_{new_status}", "info", msg)
        return True, msg

    def _cmd_resume(self, client_id: int) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return False, f"Algo Client #{client_id} not found on laptop"
            r = dict(row)
            # Re-verify 1-Asset uniqueness when resuming from STOPPED
            conflict = conn.execute(
                "SELECT client_id, name FROM live_algo_clients WHERE UPPER(symbol) = UPPER(?) AND status != 'STOPPED' AND client_id != ?",
                (r["symbol"], client_id),
            ).fetchone()
            if conflict:
                return False, f"Cannot resume: {r['symbol']} already active on Algo #{conflict['client_id']}"

            rs = _safe_json_loads(r["risk_state_json"], {})
            if rs.get("halted"):
                return False, f"Client is halted ({rs.get('halt_reason')}). Use Manual Rollover instead."

            conn.execute(
                "UPDATE live_algo_clients SET status = 'RUNNING', updated_at = ? WHERE client_id = ?",
                (_now_iso(), client_id),
            )
        self._log_event(client_id, "STATUS_RUNNING", "success", "Algo Client resumed RUNNING.")
        return True, f"Resumed Algo Client #{client_id}"

    def _cmd_force_close(self, client_id: int) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return False, f"Algo Client #{client_id} not found on laptop"
            r = dict(row)

        closed = self._force_close_magic_positions(client_id, int(r["magic_number"]))
        if not closed:
            return True, f"No open MT5 positions found for Algo #{client_id} (Magic {r['magic_number']})"

        self._log_event(
            client_id,
            "FORCE_CLOSE_OPEN",
            "warn",
            f"Force-closed {len(closed)} open position(s) for Magic #{r['magic_number']}",
            {"closed": closed},
        )
        # Immediately reconcile deals after a brief broker settlement pause
        time.sleep(0.6)
        _, is_cent = _get_live_balance_usd()
        cfg = _safe_json_loads(r["config_json"], {})
        rm = self._load_risk_model(cfg, _safe_json_loads(r["risk_state_json"], {}))
        dd = self._load_dd_model(cfg, _safe_json_loads(r["dd_state_json"], {}))
        changed, halt_status = self._reconcile_closed_deals(r, rm, dd, is_cent)
        if changed:
            new_st = halt_status or r["status"]
            with get_connection() as conn:
                conn.execute(
                    "UPDATE live_algo_clients SET status = ?, risk_state_json = ?, dd_state_json = ?, updated_at = ? WHERE client_id = ?",
                    (new_st, json.dumps(rm.to_dict()), json.dumps(dd.to_dict()), _now_iso(), client_id),
                )
        return True, f"Force-closed {len(closed)} open trade(s) on MT5 for Algo #{client_id}"

    def _cmd_rollover(self, client_id: int, payload: Dict[str, Any]) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return False, f"Algo Client #{client_id} not found on laptop"
            r = dict(row)

        cfg = _safe_json_loads(r["config_json"], {})
        rm = self._load_risk_model(cfg, _safe_json_loads(r["risk_state_json"], {}))
        roll_res = rm.rollover()

        new_cap = payload.get("new_allocated_capital")
        if new_cap is not None and float(new_cap) > 0:
            rm.allocated_capital = float(new_cap)
            rm.cfg["allocated_capital"] = float(new_cap)
            cfg.setdefault("risk_config", {})["allocated_capital"] = float(new_cap)

        with get_connection() as conn:
            conn.execute(
                """
                UPDATE live_algo_clients
                SET status = 'RUNNING', config_json = ?, risk_state_json = ?, updated_at = ?
                WHERE client_id = ?
                """,
                (json.dumps(cfg), json.dumps(rm.to_dict()), _now_iso(), client_id),
            )
        msg = f"Manual Rollover complete -> Cycle #{roll_res['cycle']} | Balance ${rm.current_balance:.2f} | Locked Profit ${roll_res['locked_profit_total']:.2f}"
        self._log_event(client_id, "MANUAL_ROLLOVER", "success", msg, roll_res)
        return True, msg

    def _cmd_update_config(self, client_id: int, payload: Dict[str, Any]) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return False, f"Algo Client #{client_id} not found on laptop"
            r = dict(row)

        cfg = _safe_json_loads(r["config_json"], {})
        for k in ("risk_config", "daily_drawdown_config", "strategy_config", "position_sizer_config"):
            if k in payload and isinstance(payload[k], dict):
                cfg[k] = payload[k]

        # Rebuild models while preserving live realized_pnl / cycle / daily counters
        old_rs = _safe_json_loads(r["risk_state_json"], {})
        old_rs["config"] = create_risk_model(str(cfg.get("risk_model_id") or "four_step_dynamic_risk_model"), cfg.get("risk_config") or {}).cfg
        new_rm = self._load_risk_model(cfg, old_rs)

        old_dd = _safe_json_loads(r["dd_state_json"], {})
        old_dd["config"] = create_daily_drawdown_model(str(cfg.get("daily_drawdown_id") or "daily_trade_safeguard"), cfg.get("daily_drawdown_config") or {}).cfg
        new_dd = self._load_dd_model(cfg, old_dd)

        # Validate strategy & sizer too
        create_strategy(str(cfg.get("strategy_id") or "ema_trend_pullback_atr"), cfg.get("strategy_config") or {})
        create_position_sizer(str(cfg.get("position_sizer_id") or "universal_position_sizer"), cfg.get("position_sizer_config") or {})

        # Step 15.1 Hard Guard 2 on UPDATE_CONFIG: other active current_balance + this new valuation <= Live MT5 Balance
        if str(r.get("status") or "").upper() != "STOPPED":
            used_other = self._get_other_active_used_capital(client_id)
            live_bal, _ = _get_live_balance_usd()
            if live_bal is not None and (used_other + max(0.0, float(new_rm.current_balance))) > (live_bal + 0.01):
                rem = round(max(0.0, live_bal - used_other), 2)
                return (
                    False,
                    f"Updated valuation (${used_other + float(new_rm.current_balance):.2f}) exceeds Live MT5 Balance (${live_bal:.2f}). Max available for this client: ${rem:.2f}",
                )

        with get_connection() as conn:
            conn.execute(
                """
                UPDATE live_algo_clients
                SET config_json = ?, risk_state_json = ?, dd_state_json = ?, updated_at = ?
                WHERE client_id = ?
                """,
                (json.dumps(cfg), json.dumps(new_rm.to_dict()), json.dumps(new_dd.to_dict()), _now_iso(), client_id),
            )
        self._log_event(client_id, "CONFIG_UPDATED", "info", "Updated per-client Strategy / Risk / Daily Drawdown / Sizer configuration.")
        return True, f"Updated config for Algo Client #{client_id}"

    def _cmd_delete(self, client_id: int) -> Tuple[bool, str]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row:
                return True, f"Algo Client #{client_id} already removed from laptop"
            r = dict(row)

        if str(r["status"]).upper() != "STOPPED":
            return False, "Algo Client must be STOPPED before deletion"

        ok, _ = mt5_service.ensure_initialized()
        if ok:
            _, is_cent = _get_live_balance_usd()
            open_pos, _, _ = self._get_open_positions_for_magic(int(r["magic_number"]), is_cent)
            if len(open_pos) > 0:
                return False, f"Cannot delete: {len(open_pos)} open MT5 position(s) still active for Magic #{r['magic_number']}"

        with get_connection() as conn:
            conn.execute("DELETE FROM live_algo_missed_trades WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM live_algo_events WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM live_algo_trades WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM live_algo_clients WHERE client_id = ?", (client_id,))
        return True, f"Deleted Algo Client #{client_id}"

    # ---------- Controlled DEMO-Only Verification Order Helper (Refuses REAL accounts!) ----------
    def execute_demo_verification_order(self, client_id: int) -> Dict[str, Any]:
        """
        STRICTLY DEMO-ONLY helper for automated Step 14 end-to-end verification.
        Aborts immediately if MT5 account trade_mode != ACCOUNT_TRADE_MODE_DEMO.
        """
        with self._lock:
            ok, err = mt5_service.ensure_initialized()
            if not ok:
                raise RuntimeError(err)
            acc = mt5.account_info()
            if acc is None or int(getattr(acc, "trade_mode", -1)) != mt5.ACCOUNT_TRADE_MODE_DEMO:
                raise PermissionError("ABORTED: execute_demo_verification_order is strictly restricted to DEMO accounts")

            with get_connection() as conn:
                row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
                if not row:
                    raise ValueError(f"Algo Client #{client_id} not found")
                r = dict(row)

            resolved_sym, sym_info, spec = self._get_symbol_spec(str(r["symbol"]))
            tick = mt5.symbol_info_tick(resolved_sym)
            if tick is None:
                raise RuntimeError(f"No live tick for {resolved_sym}")

            entry = float(tick.ask)
            # Safe wide SL/TP on BTCUSDm so position stays open long enough to observe live telemetry before Force Close
            sl_dist = max(float(sym_info.point) * 20000, 250.0)
            sl = round(entry - sl_dist, int(sym_info.digits))
            tp = round(entry + sl_dist * 1.5, int(sym_info.digits))
            lot = float(spec["volume_min"])

            order_res = self._send_algo_order(
                client_id=client_id,
                magic_number=int(r["magic_number"]),
                symbol=resolved_sym,
                direction="BUY",
                lot=lot,
                sl=sl,
                tp=tp,
                tier_label="DemoCheck",
            )
            self._log_event(
                client_id,
                "DEMO_E2E_ORDER",
                "success",
                f"Demo E2E verification BUY {lot} {resolved_sym} @ {order_res['price']} (Order #{order_res['order_ticket']})",
                order_res,
            )
            return order_res

    # ---------- Telemetry Snapshot Builder (For Local API & Heartbeat Sync to trade.ponnostack.shop) ----------
    def build_client_snapshot(self, client_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            with get_connection() as conn:
                row = conn.execute("SELECT * FROM live_algo_clients WHERE client_id = ?", (client_id,)).fetchone()
                if not row:
                    return None
                r = dict(row)
                trades = [
                    dict(t)
                    for t in conn.execute(
                        "SELECT * FROM live_algo_trades WHERE client_id = ? ORDER BY deal_ticket ASC",
                        (client_id,),
                    ).fetchall()
                ]
                events = [
                    dict(e)
                    for e in conn.execute(
                        "SELECT id, event_type, severity, message, created_at FROM live_algo_events WHERE client_id = ? ORDER BY id DESC LIMIT 60",
                        (client_id,),
                    ).fetchall()
                ]
                missed_rows = [
                    dict(m)
                    for m in conn.execute(
                        """
                        SELECT id, candle_time, direction, signal_price, sl_price, tp_price,
                               cause_code, reason_detail, created_at
                        FROM live_algo_missed_trades
                        WHERE client_id = ?
                        ORDER BY id DESC
                        LIMIT 50
                        """,
                        (client_id,),
                    ).fetchall()
                ]
                missed_counts = conn.execute(
                    """
                    SELECT cause_code, COUNT(*) AS cnt
                    FROM live_algo_missed_trades
                    WHERE client_id = ?
                    GROUP BY cause_code
                    """,
                    (client_id,),
                ).fetchall()
                missed_by_cause: Dict[str, int] = {}
                missed_total = 0
                for mc in missed_counts:
                    c_code = str(mc["cause_code"])
                    c_cnt = int(mc["cnt"])
                    missed_by_cause[c_code] = c_cnt
                    missed_total += c_cnt

            cfg = _safe_json_loads(r["config_json"], {})
            rm = self._load_risk_model(cfg, _safe_json_loads(r["risk_state_json"], {}))
            dd = self._load_dd_model(cfg, _safe_json_loads(r["dd_state_json"], {}))
            sizer_cfg = cfg.get("position_sizer_config") or {"risk_tolerance": 2.0}
            tol = float(sizer_cfg.get("risk_tolerance", 2.0))

            live_bal, is_cent = _get_live_balance_usd()
            open_pos: List[Dict[str, Any]] = []
            open_risk = 0.0
            floating_pnl = 0.0
            try:
                ok, _ = mt5_service.ensure_initialized()
                if ok:
                    open_pos, open_risk, floating_pnl = self._get_open_positions_for_magic(int(r["magic_number"]), is_cent)
            except Exception:
                pass

            allocated = float(rm.allocated_capital)
            realized_total = round(float(rm.locked_profit_total) + float(rm.realized_pnl), 2)
            valuation_equity = round(allocated + realized_total + floating_pnl, 2)
            next_risk_info = rm.get_next_risk(open_trades_count=len(open_pos), open_risk_amount=open_risk)
            dd_status = dd.can_trade()

            total_trades = len(trades)
            wins = sum(1 for t in trades if float(t["pnl"]) > 0)
            losses = total_trades - wins
            wr_pct = round((100.0 * wins / total_trades), 2) if total_trades > 0 else 0.0

            # Build trade-by-trade equity curve
            eq_curve: List[Dict[str, Any]] = [
                {
                    "trade_no": 0,
                    "time": r.get("started_at") or r.get("updated_at"),
                    "equity": round(allocated, 2),
                    "pnl": 0.0,
                    "outcome": "START",
                    "direction": None,
                    "tier": f"Base ({allocated:,.0f})",
                    "risk": 0.0,
                    "lot": 0.0,
                }
            ]
            cum_pnl = 0.0
            for idx, tr in enumerate(trades, start=1):
                p = float(tr["pnl"])
                cum_pnl = round(cum_pnl + p, 2)
                eq_curve.append(
                    {
                        "trade_no": idx,
                        "time": tr["closed_at"],
                        "equity": round(allocated + cum_pnl, 2),
                        "pnl": round(p, 2),
                        "outcome": "WIN" if p > 0 else "LOSS",
                        "direction": tr["direction"],
                        "tier": tr.get("risk_tier") or "",
                        "risk": float(tr.get("risk_amount") or 0.0),
                        "lot": float(tr["lot"]),
                    }
                )

            nxt_risk_val = float(next_risk_info.get("risk_amount", 0.0))
            risk_overview = self._build_risk_overview(rm, open_pos, open_risk, floating_pnl, live_bal)
            sup_blob = _safe_json_loads(r.get("last_supervision_json"), {})
            price_chart = sup_blob.get("price_chart")
            if isinstance(price_chart, dict) and price_chart.get("times"):
                t_min = int(price_chart["times"][0])
                t_max = int(price_chart["times"][-1]) + int(price_chart.get("timeframe_seconds") or 300)
                markers: List[Dict[str, Any]] = []
                for tr in trades[-50:]:
                    try:
                        ts_iso = tr.get("opened_at") or tr.get("closed_at")
                        t_unix = int(datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).timestamp())
                    except Exception:
                        continue
                    if t_min <= t_unix <= t_max:
                        markers.append(
                            {
                                "time_unix": t_unix,
                                "price": float(tr.get("entry_price") or tr.get("exit_price") or 0.0),
                                "direction": tr["direction"],
                                "outcome": "WIN" if float(tr["pnl"]) > 0 else "LOSS",
                                "pnl": round(float(tr["pnl"]), 2),
                                "lot": float(tr["lot"]),
                                "deal_ticket": int(tr["deal_ticket"]),
                            }
                        )
                price_chart = {
                    **price_chart,
                    "open_levels": [
                        {
                            "ticket": p["ticket"],
                            "direction": p["direction"],
                            "entry": p["entry_price"],
                            "sl": p["sl"],
                            "tp": p["tp"],
                            "lot": p["lot"],
                        }
                        for p in open_pos
                    ],
                    "trade_markers": markers,
                }

            return {
                "client_id": int(r["client_id"]),
                "name": r["name"],
                "symbol": r["symbol"],
                "timeframe": r["timeframe"],
                "magic_number": int(r["magic_number"]),
                "status": r["status"],
                "started_at": r["started_at"],
                "active_seconds": int(r["active_seconds"] or 0),
                "allocated_capital": round(allocated, 2),
                "allocated_pct_of_main": round((100.0 * allocated / live_bal), 2) if live_bal and live_bal > 0 else None,
                "live_balance_usd": live_bal,
                "cycle_balance": round(float(rm.current_balance), 2),
                "locked_profit_total": round(float(rm.locked_profit_total), 2),
                "cycle_number": int(rm.cycle_number),
                "realized_pnl": realized_total,
                "floating_pnl": floating_pnl,
                "valuation_equity": valuation_equity,
                "net_pnl": round(realized_total + floating_pnl, 2),
                "return_pct": round((100.0 * (realized_total + floating_pnl) / allocated), 2) if allocated > 0 else 0.0,
                "current_tier": str(next_risk_info.get("tier") or rm.get_tier(rm.current_balance)["step_name"]),
                "next_trade_risk": round(nxt_risk_val, 2),
                "next_risk_band": [round(max(0.0, nxt_risk_val - tol), 2), round(nxt_risk_val, 2)],
                "risk_tolerance": tol,
                "risk_halted": bool(rm.halted),
                "halt_reason": rm.halt_reason,
                "open_trades_count": len(open_pos),
                "open_risk_amount": open_risk,
                "open_positions": open_pos,
                "daily_safeguard": {
                    **dd_status,
                    "max_trades_daily": int(dd.cfg["max_trades_daily"]),
                    "max_daily_losses": int(dd.cfg["max_daily_losses"]),
                    "min_trades_for_win_rate": int(dd.cfg["min_trades_for_win_rate"]),
                    "min_win_rate_pct": float(dd.cfg["min_win_rate_pct"]),
                    "reset_hour_bdt": int(dd.cfg["reset_hour_bdt"]),
                },
                "stats": {
                    "total_trades": total_trades,
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": wr_pct,
                },
                "market": _safe_json_loads(r.get("last_market_json"), {}),
                "last_sizing": _safe_json_loads(r.get("last_sizing_json"), None),
                "last_decision": _safe_json_loads(r.get("last_decision_json"), {}),
                "strategy_supervision": sup_blob.get("strategy_supervision"),
                "readiness_gates": sup_blob.get("readiness_gates"),
                "risk_overview": risk_overview,
                "price_chart": price_chart,
                "equity_curve": eq_curve[-200:],
                "trades": list(reversed(trades[-100:])),
                "events": events,
                "missed_trades_summary": {
                    "total": missed_total,
                    "by_cause": missed_by_cause,
                },
                "missed_trades": missed_rows,
                "updated_at": r["updated_at"],
            }

    def list_client_snapshots(self) -> List[Dict[str, Any]]:
        with self._lock:
            with get_connection() as conn:
                ids = [int(r["client_id"]) for r in conn.execute("SELECT client_id FROM live_algo_clients ORDER BY client_id DESC").fetchall()]
            out: List[Dict[str, Any]] = []
            for cid in ids:
                snap = self.build_client_snapshot(cid)
                if snap is not None:
                    out.append(snap)
            return out


live_algo_engine = LiveAlgoEngine()
