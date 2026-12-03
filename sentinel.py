"""
MT5 Personal VPS — Autonomous 24/7 & Scheduled (11AM-8PM BDT) Sentinel
----------------------------------------------------------------------
Self-healing supervisor running independently via Windows Task Scheduler:
  1. Enforces Lenovo Battery Conservation Mode & AC/RTC Windows power locks.
  2. Computes & records any prior offline/downtime gap on boot/wake.
  3. Ordered launch & auto-heal: MetaTrader 5 (terminal64.exe) FIRST -> main.py SECOND.
  4. Honors remote vps_mode (SCHEDULED_11_20 vs FULL_24_7) in Bangladesh Time (UTC+6),
     entering S3 Deep Sleep at 20:00 BDT with a hardware RTC Wake Timer for 10:59 AM BDT.
  5. Power-Outage loop: 5s debounce -> S3 Deep Sleep with 5-minute RTC Wake Timer ->
     instant silent wake check -> auto-recover when AC returns or safe shutdown at <=15% battery.
"""

import ctypes
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

import psutil
import requests

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.config import settings
from core.database import init_db
from core.logger import get_logger
from models import vps_model
from services.power_service import power_service

logger = get_logger("sentinel")

BDT = timezone(timedelta(hours=6))
CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183
ERROR_NOT_SUPPORTED = 50
POWER_OUTAGE_WAKE_SECONDS = 300  # 5 minutes
CRITICAL_BATTERY_PERCENT = 15
LOCAL_HEALTH_URL = f"http://{settings.HOST}:{settings.PORT}/api/vps/health"


# ---------- Win32 Structs & Helpers ----------
class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", ctypes.c_uint32),
        ("Luid", LUID),
        ("Attributes", ctypes.c_uint32),
    ]


def get_win32_power_status() -> Tuple[int, int]:
    """Returns (ac_line_status, battery_percent). ac_line_status: 0=DC, 1=AC, 255=unknown."""
    status = SYSTEM_POWER_STATUS()
    ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    if not ok:
        bat = psutil.sensors_battery()
        if bat is None:
            return 1, 100
        return (1 if bat.power_plugged else 0), int(round(bat.percent))
    ac = status.ACLineStatus & 0xFF
    pct = status.BatteryLifePercent & 0xFF
    return ac, pct


def enable_shutdown_privilege() -> bool:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        h_token = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(h_token)):
            return False
        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES(PrivilegeCount=1, Luid=luid, Attributes=2)
            return bool(advapi32.AdjustTokenPrivileges(h_token, False, ctypes.byref(tp), 0, None, None))
        finally:
            kernel32.CloseHandle(h_token)
    except Exception as exc:
        logger.warning("Failed enabling SeShutdownPrivilege: %s", exc)
        return False


def enter_s3_with_rtc_wake(seconds: int, reason: str) -> bool:
    """
    Arms a Win32 hardware RTC waitable timer (fResume=True) and puts the laptop into S3 Deep Sleep.
    Blocks until the system wakes up, then cleanly closes the timer handle.
    """
    seconds = max(30, int(seconds))
    enable_shutdown_privilege()

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    powrprof = ctypes.WinDLL("powrprof", use_last_error=True)

    kernel32.CreateWaitableTimerW.restype = ctypes.c_void_p
    h_timer = kernel32.CreateWaitableTimerW(None, True, "MT5_VPS_SENTINEL_RTC_WAKE")
    if not h_timer:
        logger.error("CreateWaitableTimerW failed: err=%s", ctypes.get_last_error())
        return False

    try:
        due_time = ctypes.c_int64(-1 * seconds * 10_000_000)
        ctypes.set_last_error(0)
        armed = kernel32.SetWaitableTimer(h_timer, ctypes.byref(due_time), 0, None, None, True)
        err = ctypes.get_last_error()
        if not armed or err == ERROR_NOT_SUPPORTED:
            logger.error("SetWaitableTimer(fResume=True) failed: armed=%s err=%s; aborting sleep", armed, err)
            return False

        logger.info("Entering S3 Deep Sleep (%s) with hardware RTC wake in %ss", reason, seconds)
        ok = bool(powrprof.SetSuspendState(False, False, False))
        logger.info("Resumed from S3 Deep Sleep (%s): SetSuspendState=%s", reason, ok)
        return ok
    finally:
        kernel32.CloseHandle(h_timer)


def acquire_single_instance_mutex() -> Optional[int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\MT5_Personal_VPS_Sentinel_Mutex")
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


def run_hidden(cmd: list) -> None:
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
            check=False,
        )
    except Exception as exc:
        logger.warning("Command failed (%s): %s", cmd, exc)


def apply_power_locks() -> None:
    ok, msg = power_service.enable_conservation_mode()
    logger.info("Conservation Mode enforced: %s (%s)", ok, msg)
    run_hidden(["powercfg", "/change", "standby-timeout-ac", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setactive", "SCHEME_CURRENT"])


# ---------- Sentinel Supervisor Class ----------
class VpsSentinel:
    def __init__(self) -> None:
        self._backend_proc: Optional[subprocess.Popen] = None
        self._last_active_write = 0.0
        self._last_remote_mode_poll = 0.0
        self._session = requests.Session()

    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "X-VPS-Key": settings.VPS_API_KEY,
        }

    # --- Process Management ---
    def is_mt5_running(self) -> bool:
        for proc in psutil.process_iter(["name"]):
            try:
                if (proc.info.get("name") or "").lower() == "terminal64.exe":
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def is_backend_healthy(self) -> bool:
        try:
            r = self._session.get(LOCAL_HEALTH_URL, timeout=2)
            return r.status_code == 200
        except Exception:
            return False

    def is_backend_process_running(self) -> bool:
        if self._backend_proc is not None and self._backend_proc.poll() is None:
            return True
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name in ("python.exe", "pythonw.exe"):
                    cmdline = " ".join(proc.info.get("cmdline") or []).lower()
                    if "main.py" in cmdline and "mt5-vps" in cmdline:
                        return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def start_mt5(self) -> bool:
        if self.is_mt5_running():
            return True
        mt5_path = settings.MT5_PATH
        if not os.path.isfile(mt5_path):
            logger.error("MT5 executable not found at %s", mt5_path)
            return False
        logger.info("Launching MetaTrader 5 FIRST: %s", mt5_path)
        try:
            subprocess.Popen([mt5_path], cwd=str(Path(mt5_path).parent))
        except Exception as exc:
            logger.error("Failed launching MT5: %s", exc)
            return False

        for _ in range(25):
            if self.is_mt5_running():
                time.sleep(4)  # allow MT5 IPC & broker socket warm-up
                logger.info("MetaTrader 5 running and initialized")
                return True
            time.sleep(1)
        logger.warning("Timed out waiting for terminal64.exe to appear")
        return False

    def start_backend(self) -> bool:
        if self.is_backend_healthy():
            return True
        if self.is_backend_process_running():
            # Give existing starting process a moment
            for _ in range(8):
                if self.is_backend_healthy():
                    return True
                time.sleep(1)

        venv_pythonw = BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
        py_exec = str(venv_pythonw if venv_pythonw.exists() else (BASE_DIR / "venv" / "Scripts" / "python.exe"))
        main_py = str(BASE_DIR / "main.py")
        logger.info("Launching Python MVC backend SECOND: %s %s", py_exec, main_py)
        try:
            self._backend_proc = subprocess.Popen(
                [py_exec, main_py],
                cwd=str(BASE_DIR),
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.error("Failed launching main.py: %s", exc)
            return False

        for _ in range(15):
            if self.is_backend_healthy():
                logger.info("FastAPI backend healthy on %s", LOCAL_HEALTH_URL)
                return True
            if self._backend_proc.poll() is not None:
                logger.error("main.py exited prematurely with code %s", self._backend_proc.returncode)
                return False
            time.sleep(1)
        logger.warning("main.py started but health endpoint not yet ready")
        return False

    def stop_backend(self) -> None:
        if self._backend_proc is not None and self._backend_proc.poll() is None:
            try:
                self._backend_proc.terminate()
                self._backend_proc.wait(timeout=5)
            except Exception:
                try:
                    self._backend_proc.kill()
                except Exception:
                    pass
        self._backend_proc = None

        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name in ("python.exe", "pythonw.exe") and proc.pid != os.getpid():
                    cmdline = " ".join(proc.info.get("cmdline") or []).lower()
                    if "main.py" in cmdline and "mt5-vps" in cmdline:
                        proc.terminate()
                        try:
                            proc.wait(timeout=4)
                        except psutil.TimeoutExpired:
                            proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        logger.info("Stopped Python MVC backend (main.py)")

    def stop_mt5(self) -> None:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if (proc.info.get("name") or "").lower() == "terminal64.exe":
                    proc.terminate()
                    try:
                        proc.wait(timeout=6)
                    except psutil.TimeoutExpired:
                        proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        logger.info("Stopped MetaTrader 5 (terminal64.exe)")

    def ensure_ordered_stack(self) -> None:
        if not self.is_mt5_running():
            self.start_mt5()
        if not self.is_backend_healthy():
            if not self.is_backend_process_running():
                self.start_backend()

    # --- Remote Sync & Internet Helpers ---
    def wait_for_internet(self, max_seconds: int = 45) -> bool:
        deadline = time.time() + max_seconds
        while time.time() < deadline:
            try:
                r = self._session.get(f"{settings.API_BASE_URL}/vps/status", timeout=5)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(2)
        return False

    def push_sentinel_status(self, vps_status: str, extra: Optional[dict] = None) -> bool:
        if not settings.API_BASE_URL or not settings.VPS_API_KEY:
            return False
        local_state = vps_model.get_vps_state()
        power = power_service.get_power_telemetry()
        payload = {
            "vps_status": vps_status,
            "vps_mode": local_state["mode"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "power": power,
            "downtime_logs": vps_model.get_downtime_logs(limit=10),
        }
        if extra:
            payload.update(extra)
        try:
            resp = self._session.post(
                f"{settings.API_BASE_URL}/vps/sync",
                json=payload,
                headers=self._headers(),
                timeout=8,
            )
            logger.info("Pushed sentinel status '%s' -> HTTP %s", vps_status, resp.status_code)
            return resp.status_code == 200
        except Exception as exc:
            logger.warning("Best-effort push '%s' failed: %s", vps_status, exc)
            return False

    def sync_remote_mode_if_needed(self) -> str:
        local_mode = vps_model.get_vps_state()["mode"]
        if (time.time() - self._last_remote_mode_poll) >= 15:
            self._last_remote_mode_poll = time.time()
            try:
                r = self._session.get(f"{settings.API_BASE_URL}/vps/status", timeout=5)
                if r.status_code == 200:
                    remote_mode = ((r.json().get("data") or {}).get("vps_mode") or "").upper()
                    if remote_mode in settings.VALID_MODES and remote_mode != local_mode:
                        vps_model.set_vps_mode(remote_mode)
                        logger.info("Adopted remote vps_mode -> %s", remote_mode)
                        return remote_mode
            except Exception:
                pass
        return local_mode

    # --- Downtime Computation ---
    def record_prior_downtime_on_boot(self) -> None:
        meta = vps_model.get_sentinel_meta()
        now_ts = time.time()
        last_ts = meta.get("outage_start_ts") or meta.get("last_active_ts")
        if last_ts is not None:
            gap = int(now_ts - float(last_ts))
            if gap >= 60:
                reason = meta.get("last_sleep_reason") or "UNEXPECTED_OFFLINE"
                started_iso = datetime.fromtimestamp(float(last_ts), tz=timezone.utc).isoformat()
                ended_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
                vps_model.add_downtime_log(started_iso, ended_iso, gap, reason)
                logger.info("Recorded prior downtime on startup: %ss (%s)", gap, reason)
        vps_model.update_sentinel_meta(last_active_ts=now_ts, outage_start_ts=None, last_sleep_reason=None)

    # --- Schedule Window (11:00 AM - 8:00 PM BDT) ---
    def should_night_sleep(self, mode: str) -> Tuple[bool, Optional[datetime]]:
        if mode != "SCHEDULED_11_20":
            return False, None
        now_bdt = datetime.now(BDT)
        # Active window: 10:58 AM <= BDT < 20:00 PM (8:00 PM)
        if now_bdt.hour >= 20:
            next_wake = (now_bdt + timedelta(days=1)).replace(hour=10, minute=59, second=0, microsecond=0)
            return True, next_wake
        if now_bdt.hour < 10 or (now_bdt.hour == 10 and now_bdt.minute < 58):
            next_wake = now_bdt.replace(hour=10, minute=59, second=0, microsecond=0)
            return True, next_wake
        return False, None

    def handle_night_sleep(self, next_wake_bdt: datetime) -> None:
        now_bdt = datetime.now(BDT)
        sleep_seconds = max(60, int((next_wake_bdt - now_bdt).total_seconds()))
        logger.info(
            "Outside SCHEDULED_11_20 window (%s BDT). Entering NIGHT_SLEEP until %s BDT (%ss)",
            now_bdt.strftime("%H:%M"),
            next_wake_bdt.strftime("%Y-%m-%d %H:%M"),
            sleep_seconds,
        )
        self.push_sentinel_status("NIGHT_SLEEP", extra={"next_wake_iso": next_wake_bdt.isoformat()})
        self.stop_backend()
        self.stop_mt5()
        sleep_start = time.time()
        vps_model.update_sentinel_meta(last_active_ts=sleep_start, last_sleep_reason="NIGHT_SLEEP")

        enter_s3_with_rtc_wake(sleep_seconds, "NIGHT_SLEEP")

        # Woke up!
        wake_ts = time.time()
        apply_power_locks()
        gap = int(wake_ts - sleep_start)
        if gap >= 30:
            vps_model.add_downtime_log(
                datetime.fromtimestamp(sleep_start, tz=timezone.utc).isoformat(),
                datetime.fromtimestamp(wake_ts, tz=timezone.utc).isoformat(),
                gap,
                "NIGHT_SLEEP",
            )
        vps_model.update_sentinel_meta(last_active_ts=wake_ts, last_sleep_reason=None)
        self.wait_for_internet(max_seconds=45)

    # --- Power-Outage S3 + 5-Min RTC Wake Loop ---
    def handle_low_battery_shutdown(self) -> None:
        logger.critical("CRITICAL LOW BATTERY (<=%s%%) on DC! Initiating safe shutdown...", CRITICAL_BATTERY_PERCENT)
        vps_model.update_sentinel_meta(last_sleep_reason="LOW_BATTERY_SHUTDOWN")
        self.push_sentinel_status("LOW_BATTERY_SHUTDOWN", extra={"action_required": True})
        self.stop_backend()
        self.stop_mt5()
        run_hidden(["shutdown", "/s", "/t", "5", "/c", "MT5 Personal VPS: Critical low battery safe shutdown"])
        sys.exit(0)

    def handle_power_outage(self) -> None:
        # 5-second debounce to ignore brief flickers
        logger.warning("AC power drop detected; running 5-second debounce...")
        time.sleep(5)
        ac, pct = get_win32_power_status()
        if ac != 0:
            logger.info("AC power flicker resolved (AC=%s); staying online.", ac)
            return

        meta = vps_model.get_sentinel_meta()
        outage_start = meta.get("outage_start_ts") or time.time()
        vps_model.update_sentinel_meta(outage_start_ts=outage_start, last_sleep_reason="POWER_OUTAGE")
        logger.warning("Confirmed AC power outage (Battery=%s%%). Stopping services and entering S3 RTC loop.", pct)

        self.stop_backend()
        self.stop_mt5()

        while True:
            ac, pct = get_win32_power_status()
            if ac == 1:
                break
            if pct != 255 and pct <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()
            # Arm +5-minute RTC wake timer and enter S3 Deep Sleep
            slept = enter_s3_with_rtc_wake(POWER_OUTAGE_WAKE_SECONDS, f"POWER_OUTAGE(bat={pct}%)")
            if not slept:
                time.sleep(30)
            # Silent wake check within 1s
            ac_after, pct_after = get_win32_power_status()
            logger.info("Silent RTC wake power check: AC=%s, Battery=%s%%", ac_after, pct_after)
            if ac_after == 1:
                break
            if pct_after != 255 and pct_after <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()

        # Electricity returned!
        wake_ts = time.time()
        downtime_sec = max(0, int(wake_ts - float(outage_start)))
        logger.info("AC electricity RETURNED after %ss! Re-applying power locks & recovering stack...", downtime_sec)
        apply_power_locks()
        vps_model.add_downtime_log(
            datetime.fromtimestamp(float(outage_start), tz=timezone.utc).isoformat(),
            datetime.fromtimestamp(wake_ts, tz=timezone.utc).isoformat(),
            downtime_sec,
            "POWER_OUTAGE",
        )
        vps_model.update_sentinel_meta(last_active_ts=wake_ts, outage_start_ts=None, last_sleep_reason=None)

        inet_ok = self.wait_for_internet(max_seconds=45)
        logger.info("Post-outage Wi-Fi/internet check: %s", inet_ok)
        self.ensure_ordered_stack()
        self.push_sentinel_status("ONLINE")

    # --- Main Forever Loop ---
    def run_forever(self) -> None:
        init_db()
        apply_power_locks()
        self.record_prior_downtime_on_boot()
        self.wait_for_internet(max_seconds=20)
        self.sync_remote_mode_if_needed()

        logger.info("MT5 Personal VPS Sentinel active (PID=%s)", os.getpid())

        while True:
            try:
                # 1. Check AC Power every 2s
                ac, pct = get_win32_power_status()
                if ac == 0:
                    self.handle_power_outage()
                    continue

                # 2. Check Operating Mode & BDT Schedule Window
                mode = self.sync_remote_mode_if_needed()
                go_sleep, next_wake = self.should_night_sleep(mode)
                if go_sleep and next_wake is not None:
                    self.handle_night_sleep(next_wake)
                    continue

                # 3. Ensure Ordered Stack (MT5 FIRST -> main.py SECOND) & Auto-Heal
                self.ensure_ordered_stack()

                # 4. Update last_active_ts every 5 seconds
                now_ts = time.time()
                if (now_ts - self._last_active_write) >= 5.0:
                    vps_model.update_sentinel_meta(last_active_ts=now_ts, outage_start_ts=None)
                    self._last_active_write = now_ts

            except Exception as exc:
                logger.exception("Unhandled error in Sentinel loop: %s", exc)

            time.sleep(2)


def main() -> None:
    mutex = acquire_single_instance_mutex()
    if not mutex:
        logger.info("Another MT5 Personal VPS Sentinel instance is already running. Exiting.")
        return
    try:
        VpsSentinel().run_forever()
    finally:
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
