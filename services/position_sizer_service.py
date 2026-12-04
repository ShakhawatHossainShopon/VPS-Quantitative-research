from typing import Any, Dict, List, Optional
import MetaTrader5 as mt5
from quant.position_sizing import create_position_sizer, list_position_sizers
from services.mt5_service import mt5_service


class PositionSizerService:
    def list_models(self) -> List[Dict[str, Any]]:
        return list_position_sizers()

    def get_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in list_position_sizers():
            if m["model_id"] == model_id:
                return m
        return None

    def instantiate(self, model_id: str = "universal_position_sizer", config: Optional[Dict[str, Any]] = None) -> Any:
        return create_position_sizer(model_id, config)

    def preview(
        self,
        symbol: str,
        target_risk: float,
        sl_distance: float,
        tolerance: Optional[float] = None,
        model_id: str = "universal_position_sizer",
    ) -> Dict[str, Any]:
        """Read-only live MT5 position sizing preview (never places orders)."""
        ok, err = mt5_service.ensure_initialized()
        if not ok:
            raise RuntimeError(err)
        resolved_sym, info = mt5_service.resolve_symbol(symbol)
        if not info:
            raise ValueError(f"MT5 symbol '{symbol}' not found")
        mt5.symbol_select(resolved_sym, True)
        tick = mt5.symbol_info_tick(resolved_sym)
        if not tick:
            raise RuntimeError(f"Unable to read live tick for '{resolved_sym}'")

        entry_price = float(tick.ask)
        sl_price = round(entry_price - float(sl_distance), int(info.digits))
        symbol_spec = {
            "symbol": resolved_sym,
            "tick_size": float(info.trade_tick_size),
            "tick_value": float(info.trade_tick_value),
            "volume_min": float(info.volume_min),
            "volume_max": float(info.volume_max),
            "volume_step": float(info.volume_step),
            "digits": int(info.digits),
        }
        sizer = self.instantiate(model_id)
        result = sizer.calculate(
            target_risk=float(target_risk),
            entry_price=entry_price,
            sl_price=sl_price,
            symbol_spec=symbol_spec,
            tolerance=tolerance,
        )
        return {
            "symbol": resolved_sym,
            "entry_price": entry_price,
            "sl_price": sl_price,
            "sl_distance": float(sl_distance),
            **result,
        }


position_sizer_service = PositionSizerService()
