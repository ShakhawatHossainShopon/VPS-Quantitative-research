import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from core.config import settings
from core.database import get_connection, prune_downtime_logs


class ModeUpdateRequest(BaseModel):
    mode: str = Field(..., description="SCHEDULED_11_20 or FULL_24_7")


class DowntimeLogCreate(BaseModel):
    started_at: str
    ended_at: Optional[str] = None
    duration_seconds: int = 0
    reason: str = "UNEXPECTED_OFFLINE"


def get_vps_state() -> Dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM vps_state WHERE id = 1").fetchone()
        if not row:
            return {
                "mode": settings.VPS_MODE,
                "status": "ONLINE",
                "last_sync_at": None,
                "last_sync_ok": False,
                "last_sync_error": None,
                "battery_percent": None,
                "ac_online": None,
                "charging": None,
                "conservation_mode": None,
                "uptime_seconds": 0,
                "account": None,
                "positions": [],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        data = dict(row)
        data["mode"] = settings.normalize_mode(data.get("mode", "SCHEDULED_12_20"))
        data["last_sync_ok"] = bool(data.get("last_sync_ok"))
        data["ac_online"] = None if data["ac_online"] is None else bool(data["ac_online"])
        data["charging"] = None if data["charging"] is None else bool(data["charging"])
        data["conservation_mode"] = (
            None if data["conservation_mode"] is None else bool(data["conservation_mode"])
        )
        data["account"] = json.loads(data["account_json"]) if data.get("account_json") else None
        data["positions"] = json.loads(data["positions_json"]) if data.get("positions_json") else []
        data.pop("account_json", None)
        data.pop("positions_json", None)
        return data


def upsert_vps_state(
    *,
    mode: Optional[str] = None,
    status: Optional[str] = None,
    last_sync_at: Optional[str] = None,
    last_sync_ok: Optional[bool] = None,
    last_sync_error: Optional[str] = None,
    battery_percent: Optional[int] = None,
    ac_online: Optional[bool] = None,
    charging: Optional[bool] = None,
    conservation_mode: Optional[bool] = None,
    uptime_seconds: Optional[int] = None,
    account: Optional[Dict[str, Any]] = None,
    positions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    current = get_vps_state()
    now_iso = datetime.now(timezone.utc).isoformat()

    new_mode = settings.normalize_mode(mode) if mode is not None else settings.normalize_mode(current["mode"])
    new_status = status if status is not None else current["status"]
    new_last_sync_at = last_sync_at if last_sync_at is not None else current["last_sync_at"]
    new_last_sync_ok = int(last_sync_ok) if last_sync_ok is not None else int(current["last_sync_ok"])
    new_last_sync_err = last_sync_error if last_sync_ok is not None else current["last_sync_error"]
    new_bat = battery_percent if battery_percent is not None else current["battery_percent"]
    new_ac = int(ac_online) if ac_online is not None else (None if current["ac_online"] is None else int(current["ac_online"]))
    new_chg = int(charging) if charging is not None else (None if current["charging"] is None else int(current["charging"]))
    new_cons = (
        int(conservation_mode)
        if conservation_mode is not None
        else (None if current["conservation_mode"] is None else int(current["conservation_mode"]))
    )
    new_up = uptime_seconds if uptime_seconds is not None else current.get("uptime_seconds", 0)
    new_acc = json.dumps(account) if account is not None else (json.dumps(current["account"]) if current["account"] is not None else None)
    new_pos = json.dumps(positions) if positions is not None else json.dumps(current["positions"])

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO vps_state (
                id, mode, status, last_sync_at, last_sync_ok, last_sync_error,
                battery_percent, ac_online, charging, conservation_mode, uptime_seconds,
                account_json, positions_json, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                mode=excluded.mode,
                status=excluded.status,
                last_sync_at=excluded.last_sync_at,
                last_sync_ok=excluded.last_sync_ok,
                last_sync_error=excluded.last_sync_error,
                battery_percent=excluded.battery_percent,
                ac_online=excluded.ac_online,
                charging=excluded.charging,
                conservation_mode=excluded.conservation_mode,
                uptime_seconds=excluded.uptime_seconds,
                account_json=excluded.account_json,
                positions_json=excluded.positions_json,
                updated_at=excluded.updated_at
            """,
            (
                new_mode,
                new_status,
                new_last_sync_at,
                new_last_sync_ok,
                new_last_sync_err,
                new_bat,
                new_ac,
                new_chg,
                new_cons,
                new_up,
                new_acc,
                new_pos,
                now_iso,
            ),
        )
    return get_vps_state()


def set_vps_mode(mode: str) -> Dict[str, Any]:
    norm = settings.normalize_mode(mode)
    if (mode or "").strip().upper() not in ("SCHEDULED_12_21", "SCHEDULED_12_20", "SCHEDULED_11_20", "FULL_24_7"):
        raise ValueError(f"Invalid mode '{mode}'. Expected one of {settings.VALID_MODES}")
    return upsert_vps_state(mode=norm)


def add_downtime_log(
    started_at: str,
    ended_at: Optional[str] = None,
    duration_seconds: int = 0,
    reason: str = "UNEXPECTED_OFFLINE",
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO downtime_logs (started_at, ended_at, duration_seconds, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (started_at, ended_at, int(duration_seconds), reason, now_iso),
        )
        prune_downtime_logs(conn, max_rows=10)


def get_downtime_logs(limit: int = 10) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, started_at, ended_at, duration_seconds, reason, created_at FROM downtime_logs ORDER BY id DESC LIMIT ?",
            (min(limit, 10),),
        ).fetchall()
        return [dict(r) for r in rows]


def get_sentinel_meta() -> Dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM sentinel_meta WHERE id = 1").fetchone()
        if not row:
            return {
                "last_active_ts": None,
                "outage_start_ts": None,
                "last_sleep_reason": None,
                "lid_state": "UNKNOWN",
                "sentinel_started_ts": None,
                "continuous_start_ts": None,
                "state_code": "ACTIVE",
                "updated_at": None,
            }
        data = dict(row)
        data.setdefault("lid_state", "UNKNOWN")
        data.setdefault("sentinel_started_ts", None)
        data.setdefault("continuous_start_ts", None)
        data.setdefault("state_code", "ACTIVE")
        return data


def update_sentinel_meta(
    *,
    last_active_ts: Any = ...,
    outage_start_ts: Any = ...,
    last_sleep_reason: Any = ...,
    lid_state: Any = ...,
    sentinel_started_ts: Any = ...,
    continuous_start_ts: Any = ...,
    state_code: Any = ...,
) -> Dict[str, Any]:
    cur = get_sentinel_meta()
    now_iso = datetime.now(timezone.utc).isoformat()
    new_active = cur["last_active_ts"] if last_active_ts is ... else last_active_ts
    new_outage = cur["outage_start_ts"] if outage_start_ts is ... else outage_start_ts
    new_reason = cur["last_sleep_reason"] if last_sleep_reason is ... else last_sleep_reason
    new_lid = cur.get("lid_state", "UNKNOWN") if lid_state is ... else lid_state
    new_sent_start = cur.get("sentinel_started_ts") if sentinel_started_ts is ... else sentinel_started_ts
    new_cont_start = cur.get("continuous_start_ts") if continuous_start_ts is ... else continuous_start_ts
    new_state_code = cur.get("state_code", "ACTIVE") if state_code is ... else state_code

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO sentinel_meta (
                id, last_active_ts, outage_start_ts, last_sleep_reason,
                lid_state, sentinel_started_ts, continuous_start_ts, state_code, updated_at
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                last_active_ts=excluded.last_active_ts,
                outage_start_ts=excluded.outage_start_ts,
                last_sleep_reason=excluded.last_sleep_reason,
                lid_state=excluded.lid_state,
                sentinel_started_ts=excluded.sentinel_started_ts,
                continuous_start_ts=excluded.continuous_start_ts,
                state_code=excluded.state_code,
                updated_at=excluded.updated_at
            """,
            (
                new_active,
                new_outage,
                new_reason,
                new_lid,
                new_sent_start,
                new_cont_start,
                new_state_code,
                now_iso,
            ),
        )
    return get_sentinel_meta()
