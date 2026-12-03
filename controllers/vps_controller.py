from datetime import datetime, timezone
from typing import Any, Dict
from models import vps_model
from models.vps_model import ModeUpdateRequest
from services.mt5_service import mt5_service
from services.power_service import power_service


def get_health() -> Dict[str, Any]:
    return {
        "success": True,
        "data": {
            "service": "mt5-vps",
            "status": "OK",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        "message": "Healthy",
    }


def get_status() -> Dict[str, Any]:
    state = vps_model.get_vps_state()
    power = power_service.get_power_telemetry()
    system_health = power_service.get_system_health()
    meta = vps_model.get_sentinel_meta()
    account = state.get("account")
    if account is None:
        try:
            account = mt5_service.get_account_info()
        except Exception:
            account = None

    return {
        "success": True,
        "data": {
            "vps_status": state.get("status", "ONLINE"),
            "state_code": meta.get("state_code", "ACTIVE"),
            "vps_mode": state.get("mode"),
            "lid_state": meta.get("lid_state", "UNKNOWN"),
            "last_sync_at": state.get("last_sync_at"),
            "last_sync_ok": state.get("last_sync_ok"),
            "last_sync_error": state.get("last_sync_error"),
            "power": power,
            "system_health": system_health,
            "account": account,
            "positions_count": len(state.get("positions") or []),
            "downtime_logs": vps_model.get_downtime_logs(limit=10),
        },
        "message": "VPS status retrieved",
    }


def update_mode(req: ModeUpdateRequest) -> Dict[str, Any]:
    try:
        state = vps_model.set_vps_mode(req.mode)
        return {"success": True, "data": {"mode": state["mode"]}, "message": f"VPS mode set to {state['mode']}"}
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def get_downtime() -> Dict[str, Any]:
    logs = vps_model.get_downtime_logs(limit=10)
    return {"success": True, "data": logs, "message": "Downtime logs retrieved"}


def enable_conservation() -> Dict[str, Any]:
    ok, msg = power_service.enable_conservation_mode()
    return {"success": ok, "data": {"conservation_mode": ok}, "message": msg}
