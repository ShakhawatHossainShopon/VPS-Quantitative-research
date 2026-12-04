import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import requests
from core.config import settings
from core.log_buffer import backend_log_buffer
from core.logger import get_logger
from models import vps_model
from services.mt5_service import mt5_service
from services.power_service import power_service
from services.risk_model_service import risk_model_service
from services.strategy_service import strategy_service
from services.daily_drawdown_service import daily_drawdown_service
from services.position_sizer_service import position_sizer_service
from services.backtest_service import backtest_service
from quant.engine.live_algo_engine import get_mt5_account_mode, live_algo_engine

logger = get_logger("services.sync_service")


class SyncService:
    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tick_count = 0
        self._last_symbols_sync = 0.0
        self._last_catalog_sync = 0.0
        self._bt_lock = threading.Lock()
        self._active_backtest_ids = set()
        self._session = requests.Session()

    def start(self) -> None:
        live_algo_engine.start()
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="vps-sync-loop", daemon=True)
        self._thread.start()
        logger.info("Background SyncService started (interval=%ss, target=%s)", settings.SYNC_INTERVAL, settings.API_BASE_URL)

    def stop(self) -> None:
        live_algo_engine.stop()
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("Background SyncService stopped")

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-VPS-Key": settings.VPS_API_KEY,
        }

    def _build_minimal_mt5_connection(self, account: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not account:
            return {
                "connected": False,
                "login_masked": None,
                "server": None,
                "account_category": None,
                "is_cent": None,
                "account_unit": None,
                "symbol_suffix": None,
                "currency": None,
                "balance": None,
                "balance_usd": None,
            }
        return {
            "connected": bool(account.get("connected")),
            "login_masked": account.get("login_masked"),
            "server": account.get("server"),
            "account_category": account.get("account_category"),
            "is_cent": bool(account.get("is_cent")),
            "account_unit": account.get("account_unit"),
            "symbol_suffix": account.get("symbol_suffix"),
            "currency": account.get("currency"),
            "balance": account.get("balance"),
            "balance_usd": account.get("balance_usd"),
        }

    def sync_once(self) -> Dict[str, Any]:
        self._tick_count += 1
        now_iso = datetime.now(timezone.utc).isoformat()
        power = power_service.get_power_telemetry()
        system_health = power_service.get_system_health()
        local_state = vps_model.get_vps_state()
        meta = vps_model.get_sentinel_meta()

        account = None
        positions: List[Dict[str, Any]] = []
        symbols: Optional[List[Dict[str, Any]]] = None
        mt5_symbols_catalog: Optional[List[Dict[str, Any]]] = None
        mt5_error = None

        try:
            account = mt5_service.get_account_info()
            positions = mt5_service.get_positions()
            if self._tick_count == 1 or (time.time() - self._last_symbols_sync) >= 30:
                symbols = mt5_service.get_symbols(limit=120)
                self._last_symbols_sync = time.time()
            if self._tick_count == 1 or (time.time() - self._last_catalog_sync) >= 300:
                mt5_symbols_catalog = mt5_service.get_tradable_symbol_catalog(limit=150)
                self._last_catalog_sync = time.time()
        except Exception as exc:
            mt5_error = str(exc)
            logger.warning("MT5 telemetry error during sync: %s", exc)

        mt5_connection = self._build_minimal_mt5_connection(account)

        # Strict All-Systems-Ready check: ACTIVE only when Wi-Fi + MT5 Process + MT5 Broker are ALL connected
        mt5_proc_ok = bool(system_health.get("mt5_process_running"))
        mt5_broker_ok = bool(account and account.get("connected"))
        if mt5_proc_ok and mt5_broker_ok and not mt5_error:
            vps_status = "ONLINE"
            state_code = "ACTIVE"
            state_reason = "All Systems Connected (Wi-Fi + MT5 + Broker)"
        else:
            vps_status = "TRYING_ACTIVE"
            state_code = "TRYING_ACTIVE"
            if not mt5_proc_ok:
                state_reason = "MT5 Terminal Starting / Not Running"
            elif not mt5_broker_ok:
                state_reason = "MT5 Broker Disconnected / Reconnecting"
            else:
                state_reason = f"MT5 Sync Issue: {str(mt5_error)[:80]}"

        payload: Dict[str, Any] = {
            "vps_status": vps_status,
            "state_code": state_code,
            "state_reason": state_reason,
            "vps_mode": local_state["mode"],
            "timestamp": now_iso,
            "lid_state": meta.get("lid_state") or power.get("lid_state") or "UNKNOWN",
            "power": power,
            "system_health": system_health,
            "mt5_connection": mt5_connection,
            "account": account,
            "positions": positions,
            "mt5_error": mt5_error,
            "downtime_logs": vps_model.get_downtime_logs(limit=10),
        }
        if symbols is not None:
            payload["symbols"] = symbols
        if mt5_symbols_catalog is not None:
            payload["mt5_symbols"] = mt5_symbols_catalog
        try:
            payload["mt5_account_mode"] = get_mt5_account_mode()
            payload["algo_clients_live"] = live_algo_engine.list_client_snapshots()
        except Exception as exc:
            logger.warning("Failed collecting live algo_clients telemetry: %s", exc)
        try:
            payload["backend_logs"] = backend_log_buffer.get_sync_payload(limit=120)
        except Exception as exc:
            logger.warning("Failed collecting backend_logs telemetry: %s", exc)
        if self._tick_count == 1 or (self._tick_count % 10 == 0):
            try:
                payload["risk_models"] = risk_model_service.list_models()
            except Exception as exc:
                logger.warning("Failed collecting risk_models metadata: %s", exc)
            try:
                payload["strategies"] = strategy_service.list_models()
            except Exception as exc:
                logger.warning("Failed collecting strategies metadata: %s", exc)
            try:
                payload["daily_drawdown_models"] = daily_drawdown_service.list_models()
            except Exception as exc:
                logger.warning("Failed collecting daily_drawdown_models metadata: %s", exc)
            try:
                payload["position_sizers"] = position_sizer_service.list_models()
            except Exception as exc:
                logger.warning("Failed collecting position_sizers metadata: %s", exc)

        sync_ok = False
        sync_error = None
        pending_commands: List[Dict[str, Any]] = []
        pending_backtest_jobs: List[Dict[str, Any]] = []
        pending_algo_commands: List[Dict[str, Any]] = []

        if settings.API_BASE_URL and settings.VPS_API_KEY:
            try:
                resp = self._session.post(
                    f"{settings.API_BASE_URL}/vps/sync",
                    json=payload,
                    headers=self._headers(),
                    timeout=10,
                )
                if resp.status_code == 200:
                    body = resp.json()
                    if body.get("success"):
                        sync_ok = True
                        resp_data = body.get("data") or {}
                        pending_commands = resp_data.get("pending_commands") or []
                        pending_backtest_jobs = resp_data.get("pending_backtest_jobs") or []
                        pending_algo_commands = resp_data.get("pending_algo_commands") or []
                        remote_mode = resp_data.get("vps_mode")
                        if remote_mode:
                            norm_remote = settings.normalize_mode(remote_mode)
                            if norm_remote != settings.normalize_mode(local_state["mode"]):
                                vps_model.set_vps_mode(norm_remote)
                                logger.info("Synced remote mode change -> %s", norm_remote)
                    else:
                        sync_error = body.get("message") or "Remote sync rejected"
                else:
                    sync_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            except Exception as exc:
                sync_error = str(exc)
                logger.warning("Remote sync failed: %s", exc)
        else:
            sync_error = "API_BASE_URL or VPS_API_KEY not configured"

        vps_model.upsert_vps_state(
            status="ONLINE",
            last_sync_at=now_iso,
            last_sync_ok=sync_ok,
            last_sync_error=sync_error,
            battery_percent=power["battery_percent"],
            ac_online=power["ac_online"],
            charging=power["charging"],
            conservation_mode=power["conservation_mode"],
            uptime_seconds=power["uptime_seconds"],
            account=account,
            positions=positions,
        )

        for cmd in pending_commands:
            self._execute_remote_command(cmd)

        for job in pending_backtest_jobs:
            self._dispatch_backtest_job(job)

        for algo_cmd in pending_algo_commands:
            self._execute_algo_command(algo_cmd)

        return {
            "sync_ok": sync_ok,
            "sync_error": sync_error,
            "commands_executed": len(pending_commands),
            "backtest_jobs_dispatched": len(pending_backtest_jobs),
            "algo_commands_executed": len(pending_algo_commands),
        }

    def _execute_algo_command(self, cmd: Dict[str, Any]) -> None:
        cmd_id = cmd.get("id")
        ok = False
        msg = ""
        try:
            ok, msg = live_algo_engine.execute_command(cmd)
        except Exception as exc:
            ok = False
            msg = str(exc)
            logger.exception("Algo command #%s (%s) failed: %s", cmd_id, cmd.get("action"), exc)

        try:
            self._session.post(
                f"{settings.API_BASE_URL}/algo-clients/command-ack",
                json={
                    "command_id": cmd_id,
                    "status": "DONE" if ok else "FAILED",
                    "message": msg,
                },
                headers=self._headers(),
                timeout=10,
            )
            logger.info("Acked algo command #%s (%s) -> %s", cmd_id, cmd.get("action"), "DONE" if ok else "FAILED")
        except Exception as exc:
            logger.warning("Failed acking algo command #%s: %s", cmd_id, exc)

    def _dispatch_backtest_job(self, job: Dict[str, Any]) -> None:
        job_id = job.get("id")
        if not job_id:
            return
        with self._bt_lock:
            if job_id in self._active_backtest_ids:
                return
            self._active_backtest_ids.add(job_id)

        t = threading.Thread(
            target=self._run_backtest_job_worker,
            args=(job,),
            name=f"backtest-job-{job_id}",
            daemon=True,
        )
        t.start()

    def _run_backtest_job_worker(self, job: Dict[str, Any]) -> None:
        job_id = job.get("id")
        status = "FAILED"
        result_payload: Any = None
        error_msg: Optional[str] = None

        try:
            cfg = job.get("config") or {}
            run_cfg = {
                "symbol": job.get("symbol") or cfg.get("symbol"),
                "timeframe": job.get("timeframe") or cfg.get("timeframe"),
                "date_from": job.get("date_from") or cfg.get("date_from"),
                "date_to": job.get("date_to") or cfg.get("date_to"),
                "auto_rollover": bool(cfg.get("auto_rollover", False)),
                "strategy_id": cfg.get("strategy_id") or "ema_trend_pullback_atr",
                "strategy_config": cfg.get("strategy_config") or {},
                "risk_model_id": cfg.get("risk_model_id") or "four_step_dynamic_risk_model",
                "risk_config": cfg.get("risk_config") or {},
                "daily_drawdown_id": cfg.get("daily_drawdown_id") or "daily_trade_safeguard",
                "daily_drawdown_config": cfg.get("daily_drawdown_config") or {},
                "position_sizer_id": cfg.get("position_sizer_id") or "universal_position_sizer",
                "position_sizer_config": cfg.get("position_sizer_config") or {},
            }
            result_payload = backtest_service.run(run_cfg)
            status = "COMPLETED"
        except Exception as exc:
            error_msg = str(exc)
            logger.exception("Backtest job #%s failed: %s", job_id, exc)
        finally:
            try:
                requests.post(
                    f"{settings.API_BASE_URL}/backtest/report",
                    json={
                        "job_id": job_id,
                        "status": status,
                        "result": result_payload,
                        "error_message": error_msg,
                    },
                    headers=self._headers(),
                    timeout=20,
                )
                logger.info("Reported backtest job #%s -> %s", job_id, status)
            except Exception as rep_exc:
                logger.warning("Failed reporting backtest job #%s: %s", job_id, rep_exc)
            with self._bt_lock:
                self._active_backtest_ids.discard(job_id)

    def _execute_remote_command(self, cmd: Dict[str, Any]) -> None:
        cmd_id = cmd.get("id")
        action = (cmd.get("action") or "").upper()
        payload = cmd.get("payload") or {}
        ok = False
        result: Any = None
        message = ""

        try:
            if action == "SET_MODE":
                new_mode = payload.get("mode")
                state = vps_model.set_vps_mode(new_mode)
                ok = True
                result = {"mode": state["mode"]}
                message = f"Mode updated to {state['mode']}"
            elif action == "OPEN_TRADE":
                result = mt5_service.open_position(
                    symbol=payload["symbol"],
                    side=payload["side"],
                    volume=float(payload["volume"]),
                    sl=payload.get("sl"),
                    tp=payload.get("tp"),
                    comment=payload.get("comment") or "MT5-VPS",
                )
                ok = True
                message = f"Opened {result['side']} {result['volume']} {result['symbol']}"
            elif action == "CLOSE_TRADE":
                result = mt5_service.close_position(int(payload["ticket"]))
                ok = True
                message = f"Closed position #{result['ticket']}"
            elif action == "ENABLE_CONSERVATION":
                ok, message = power_service.enable_conservation_mode()
                result = {"conservation_mode": ok}
            else:
                message = f"Unsupported command action: {action}"
        except Exception as exc:
            ok = False
            message = str(exc)
            logger.error("Remote command #%s (%s) failed: %s", cmd_id, action, exc)

        try:
            self._session.post(
                f"{settings.API_BASE_URL}/vps/command-result",
                json={
                    "command_id": cmd_id,
                    "status": "COMPLETED" if ok else "FAILED",
                    "result": result,
                    "message": message,
                },
                headers=self._headers(),
                timeout=10,
            )
            logger.info("Reported command #%s (%s) -> %s", cmd_id, action, "COMPLETED" if ok else "FAILED")
        except Exception as exc:
            logger.warning("Failed reporting command #%s result: %s", cmd_id, exc)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.sync_once()
            except Exception as exc:
                logger.exception("Unhandled error in sync loop: %s", exc)
            self._stop_event.wait(settings.SYNC_INTERVAL)


sync_service = SyncService()
