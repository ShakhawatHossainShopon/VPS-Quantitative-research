import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import MetaTrader5 as mt5
from core.config import settings
from core.logger import get_logger

logger = get_logger("services.mt5_service")

POPULAR_BASES = [
    "XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF",
    "NZDUSD", "EURJPY", "GBPJPY", "EURGBP", "BTCUSD", "ETHUSD", "USOIL",
    "US30", "USTEC", "US500", "XAGUSD",
]


class MT5Service:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized = False

    def ensure_initialized(self) -> Tuple[bool, str]:
        with self._lock:
            if self._initialized and mt5.terminal_info() is not None:
                return True, "Connected"

            ok = mt5.initialize(path=settings.MT5_PATH)
            if not ok:
                err = mt5.last_error()
                self._initialized = False
                logger.error("MT5 initialize failed: %s", err)
                return False, f"MT5 initialize failed: {err}"

            self._initialized = True
            return True, "Initialized"

    def shutdown(self) -> None:
        with self._lock:
            if self._initialized:
                mt5.shutdown()
                self._initialized = False

    def _detect_suffix_and_cent(self, account_info: Any, symbols: Optional[Tuple[Any, ...]]) -> Tuple[bool, str]:
        """
        Dynamically detect Exness Standard (m), Standard Cent (c), or plain symbols
        without hardcoding any suffix.
        """
        currency = (getattr(account_info, "currency", "") or "").upper()
        cent_currencies = {"USC", "CENT", "EUC", "GBC", "USX"}

        c_hits = 0
        m_hits = 0
        plain_hits = 0

        if symbols:
            names = {s.name for s in symbols if getattr(s, "trade_mode", 0) != 0}
            if not names:
                names = {s.name for s in symbols}

            probe_bases = ("EURUSD", "XAUUSD", "GBPUSD", "USDJPY", "BTCUSD")
            for base in probe_bases:
                if f"{base}c" in names:
                    c_hits += 1
                if f"{base}m" in names:
                    m_hits += 1
                if base in names:
                    plain_hits += 1

            # Fallback suffix vote across all tradable symbols if standard pairs absent
            if c_hits == 0 and m_hits == 0 and plain_hits == 0:
                for n in list(names)[:100]:
                    if len(n) >= 7 and n.endswith("c") and n[:-1].isupper():
                        c_hits += 1
                    elif len(n) >= 7 and n.endswith("m") and n[:-1].isupper():
                        m_hits += 1

        if currency in cent_currencies or (c_hits > 0 and c_hits >= m_hits):
            return True, "c"
        if m_hits > 0 and m_hits >= plain_hits:
            return False, "m"
        return (currency in cent_currencies), ""

    def get_account_info(self) -> Dict[str, Any]:
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            term = mt5.terminal_info()
            acc = mt5.account_info()
            if acc is None:
                raise RuntimeError(f"MT5 account_info() returned None: {mt5.last_error()}")

            symbols = mt5.symbols_get()
            is_cent, symbol_suffix = self._detect_suffix_and_cent(acc, symbols)

            balance = round(float(acc.balance), 2)
            equity = round(float(acc.equity), 2)
            balance_usd = round(balance / 100.0, 2) if is_cent else balance
            equity_usd = round(equity / 100.0, 2) if is_cent else equity
            margin = round(float(acc.margin), 2)
            margin_free = round(float(acc.margin_free), 2)
            profit = round(float(acc.profit), 2)
            profit_usd = round(profit / 100.0, 2) if is_cent else profit

            login_str = str(acc.login)
            masked_login = ("*" * max(0, len(login_str) - 3)) + login_str[-3:] if len(login_str) > 3 else "***"

            return {
                "login_masked": masked_login,
                "name": getattr(acc, "name", ""),
                "server": acc.server,
                "company": acc.company,
                "currency": acc.currency,
                "leverage": int(acc.leverage),
                "trade_mode": int(acc.trade_mode),
                "is_demo": int(acc.trade_mode) == 0,
                "connected": bool(term.connected) if term else False,
                "trade_allowed": bool(term.trade_allowed) if term else False,
                "account_category": "cent" if is_cent else "standard",
                "is_cent": bool(is_cent),
                "account_unit": "Cent (USC)" if is_cent else "Dollar (USD)",
                "symbol_suffix": symbol_suffix,
                "balance": balance,
                "equity": equity,
                "balance_usd": balance_usd,
                "equity_usd": equity_usd,
                "margin": margin,
                "margin_free": margin_free,
                "profit": profit,
                "profit_usd": profit_usd,
                "positions_total": int(mt5.positions_total() or 0),
            }

    def resolve_symbol(self, name: str) -> Tuple[str, Any]:
        """
        Resolves EURUSD / EURUSDm / EURUSDc / XAUUSD / XAUUSDm / XAUUSDc
        to the active account's exact tradable broker symbol.
        """
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            raw = (name or "").strip()
            if not raw:
                raise ValueError("Symbol name cannot be empty")

            acc = mt5.account_info()
            symbols = mt5.symbols_get() or ()
            _, active_suffix = self._detect_suffix_and_cent(acc, symbols)

            # Strip trailing broker suffix ('m' or 'c') to get canonical base
            base = raw
            if len(raw) >= 4 and raw[-1] in ("m", "c") and raw[:-1].isupper():
                base = raw[:-1]
            elif len(raw) >= 4 and raw[-1].lower() in ("m", "c") and raw[:-1].isalpha():
                base = raw[:-1].upper()
            else:
                base = raw.upper()

            candidates = []
            if active_suffix:
                candidates.append(f"{base}{active_suffix}")
            candidates.extend([raw, base, f"{base}m", f"{base}c"])

            seen = set()
            for cand in candidates:
                if cand in seen:
                    continue
                seen.add(cand)
                info = mt5.symbol_info(cand)
                if info is not None and getattr(info, "trade_mode", 0) != 0:
                    mt5.symbol_select(cand, True)
                    return cand, info

            # Case-insensitive fallback across broker catalog
            lower_map = {s.name.lower(): s for s in symbols if getattr(s, "trade_mode", 0) != 0}
            for cand in candidates:
                hit = lower_map.get(cand.lower())
                if hit is not None:
                    mt5.symbol_select(hit.name, True)
                    return hit.name, mt5.symbol_info(hit.name)

            raise ValueError(f"Symbol '{name}' not tradable on active broker account (suffix='{active_suffix}')")

    def get_symbols(self, limit: int = 120) -> List[Dict[str, Any]]:
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            acc = mt5.account_info()
            all_syms = mt5.symbols_get() or ()
            _, active_suffix = self._detect_suffix_and_cent(acc, all_syms)

            tradable = [s for s in all_syms if getattr(s, "trade_mode", 0) != 0]
            if active_suffix:
                suffix_filtered = [s for s in tradable if s.name.endswith(active_suffix)]
                if suffix_filtered:
                    tradable = suffix_filtered

            popular_ordered = [f"{b}{active_suffix}" for b in POPULAR_BASES]
            pop_rank = {sym: idx for idx, sym in enumerate(popular_ordered)}

            tradable.sort(key=lambda s: (pop_rank.get(s.name, 9999), not s.visible, s.name))
            selected = tradable[:limit]

            result: List[Dict[str, Any]] = []
            for s in selected:
                tk = mt5.symbol_info_tick(s.name) if s.visible else None
                result.append(
                    {
                        "name": s.name,
                        "description": s.description,
                        "digits": int(s.digits),
                        "volume_min": float(s.volume_min),
                        "volume_max": float(s.volume_max),
                        "volume_step": float(s.volume_step),
                        "bid": float(tk.bid) if tk else float(s.bid),
                        "ask": float(tk.ask) if tk else float(s.ask),
                    }
                )
            return result

    def get_tradable_symbol_catalog(self, limit: int = 150) -> List[Dict[str, Any]]:
        """Lightweight tradable symbol catalog for web backtest picker (no per-symbol tick calls)."""
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            acc = mt5.account_info()
            all_syms = mt5.symbols_get() or ()
            _, active_suffix = self._detect_suffix_and_cent(acc, all_syms)

            tradable = [s for s in all_syms if getattr(s, "trade_mode", 0) != 0]
            if active_suffix:
                suffix_filtered = [s for s in tradable if s.name.endswith(active_suffix)]
                if suffix_filtered:
                    tradable = suffix_filtered

            def _cat_rank(path_str: str) -> Tuple[int, str]:
                pl = (path_str or "").lower()
                if "crypto" in pl:
                    return (0, "Crypto")
                if "forex" in pl:
                    return (1, "Forex")
                if "metal" in pl:
                    return (2, "Metals")
                if "indic" in pl or "index" in pl:
                    return (3, "Indices")
                if "energ" in pl or "oil" in pl:
                    return (4, "Energies")
                return (5, "Other")

            popular_ordered = [f"{b}{active_suffix}" for b in ["BTCUSD", "ETHUSD", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "XAUUSD", "US30", "USTEC", "US500", "USOIL"]]
            pop_rank = {sym: idx for idx, sym in enumerate(popular_ordered)}

            tradable.sort(key=lambda s: (pop_rank.get(s.name, 9999), _cat_rank(getattr(s, "path", ""))[0], not s.visible, s.name))
            selected = tradable[:limit]

            return [
                {
                    "name": s.name,
                    "description": getattr(s, "description", "") or "",
                    "path": getattr(s, "path", "") or "",
                    "category": _cat_rank(getattr(s, "path", ""))[1],
                }
                for s in selected
            ]

    def get_positions(self) -> List[Dict[str, Any]]:
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            acc = mt5.account_info()
            symbols = mt5.symbols_get() or ()
            is_cent, _ = self._detect_suffix_and_cent(acc, symbols)

            positions = mt5.positions_get()
            if positions is None:
                return []

            rows: List[Dict[str, Any]] = []
            for p in positions:
                profit = round(float(p.profit), 2)
                rows.append(
                    {
                        "ticket": int(p.ticket),
                        "symbol": p.symbol,
                        "type": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                        "volume": float(p.volume),
                        "price_open": float(p.price_open),
                        "price_current": float(p.price_current),
                        "sl": float(p.sl),
                        "tp": float(p.tp),
                        "profit": profit,
                        "profit_usd": round(profit / 100.0, 2) if is_cent else profit,
                        "swap": round(float(p.swap), 2),
                        "time": int(p.time),
                        "magic": int(p.magic),
                        "comment": p.comment,
                    }
                )
            return rows

    def _candidate_filling_modes(self, symbol_info: Any) -> List[int]:
        fm = int(getattr(symbol_info, "filling_mode", 0))
        modes: List[int] = []
        if fm & 1:
            modes.append(mt5.ORDER_FILLING_FOK)
        if fm & 2:
            modes.append(mt5.ORDER_FILLING_IOC)
        if mt5.ORDER_FILLING_IOC not in modes:
            modes.append(mt5.ORDER_FILLING_IOC)
        if mt5.ORDER_FILLING_FOK not in modes:
            modes.append(mt5.ORDER_FILLING_FOK)
        modes.append(mt5.ORDER_FILLING_RETURN)
        return modes

    def _send_with_auto_filling(self, request: Dict[str, Any], symbol_info: Any) -> Any:
        last_res = None
        for mode in self._candidate_filling_modes(symbol_info):
            req = dict(request)
            req["type_filling"] = mode
            res = mt5.order_send(req)
            last_res = res
            if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
                return res
            # 10030 = TRADE_RETCODE_INVALID_FILL -> try next filling mode
            if res is not None and res.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                return res
        return last_res

    def open_position(
        self,
        symbol: str,
        side: str,
        volume: float,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        comment: str = "MT5-VPS",
    ) -> Dict[str, Any]:
        with self._lock:
            resolved_sym, sym_info = self.resolve_symbol(symbol)
            side_up = (side or "").strip().upper()
            if side_up not in ("BUY", "SELL"):
                raise ValueError("side must be 'BUY' or 'SELL'")

            tick = mt5.symbol_info_tick(resolved_sym)
            if tick is None or (tick.ask == 0 and tick.bid == 0):
                time.sleep(0.5)
                tick = mt5.symbol_info_tick(resolved_sym)
            if tick is None or (tick.ask == 0 and tick.bid == 0):
                raise RuntimeError(f"No live market tick available for {resolved_sym}")

            order_type = mt5.ORDER_TYPE_BUY if side_up == "BUY" else mt5.ORDER_TYPE_SELL
            price = tick.ask if side_up == "BUY" else tick.bid

            req: Dict[str, Any] = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": resolved_sym,
                "volume": float(volume),
                "type": order_type,
                "price": float(price),
                "deviation": 20,
                "magic": 202604,
                "comment": (comment or "MT5-VPS")[:31],
                "type_time": mt5.ORDER_TIME_GTC,
            }
            if sl and float(sl) > 0:
                req["sl"] = float(sl)
            if tp and float(tp) > 0:
                req["tp"] = float(tp)

            res = self._send_with_auto_filling(req, sym_info)
            if res is None:
                raise RuntimeError(f"mt5.order_send returned None: {mt5.last_error()}")
            if res.retcode != mt5.TRADE_RETCODE_DONE:
                raise RuntimeError(f"Order rejected (retcode={res.retcode}): {res.comment}")

            return {
                "order": int(res.order),
                "deal": int(res.deal),
                "symbol": resolved_sym,
                "side": side_up,
                "volume": float(res.volume),
                "price": float(res.price),
                "retcode": int(res.retcode),
                "comment": res.comment,
            }

    def close_position(self, ticket: int) -> Dict[str, Any]:
        with self._lock:
            ok, msg = self.ensure_initialized()
            if not ok:
                raise RuntimeError(msg)

            pos_list = mt5.positions_get(ticket=int(ticket))
            if not pos_list:
                raise ValueError(f"Open position #{ticket} not found")

            pos = pos_list[0]
            sym_info = mt5.symbol_info(pos.symbol)
            mt5.symbol_select(pos.symbol, True)
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                raise RuntimeError(f"No live tick available for {pos.symbol}")

            is_buy = pos.type == mt5.POSITION_TYPE_BUY
            close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if is_buy else tick.ask

            req: Dict[str, Any] = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": int(pos.ticket),
                "symbol": pos.symbol,
                "volume": float(pos.volume),
                "type": close_type,
                "price": float(close_price),
                "deviation": 20,
                "magic": 202604,
                "comment": "MT5-VPS-CLOSE",
                "type_time": mt5.ORDER_TIME_GTC,
            }

            res = self._send_with_auto_filling(req, sym_info)
            if res is None:
                raise RuntimeError(f"Close order_send returned None: {mt5.last_error()}")
            if res.retcode != mt5.TRADE_RETCODE_DONE:
                raise RuntimeError(f"Close rejected (retcode={res.retcode}): {res.comment}")

            return {
                "ticket": int(pos.ticket),
                "deal": int(res.deal),
                "symbol": pos.symbol,
                "volume": float(pos.volume),
                "close_price": float(res.price),
                "retcode": int(res.retcode),
                "comment": res.comment,
            }


mt5_service = MT5Service()
