"""
MT5 Personal VPS — Autonomous 24/7 & Fixed (12PM-9PM BDT) Sentinel
------------------------------------------------------------------
Self-healing supervisor running independently via Windows Task Scheduler:
  1. Enforces Lenovo Battery Conservation Mode & AC/DC Windows power locks
     (LIDACTION=0 AC/DC, UNATTENDSLEEP=0 AC/DC, standby=0 AC/DC, RTCWAKE=1 AC/DC).
  2. Runs a lightweight Win32 RegisterPowerSettingNotification listener for
     GUID_LIDSWITCH_STATE_CHANGE and persists live lid_state (OPEN/CLOSED) in SQLite.
  3. Tracks sentinel_started_ts, continuous_start_ts, state_code, and prior downtime.
  4. Ordered launch & auto-heal: MetaTrader 5 (terminal64.exe) FIRST -> main.py SECOND.
  5. Honors remote vps_mode (SCHEDULED_12_21 vs FULL_24_7) in Bangladesh Time (UTC+6),
     entering S3 Deep Sleep at 21:00 BDT with a hardware RTC Wake Timer for 11:59 AM BDT.
  6. Power-Outage loop: 5s debounce -> clear ES_SYSTEM_REQUIRED -> S3 Deep Sleep with
     5-minute RTC Wake Timer -> anti-flash 30s cooldown if slept_sec < 15s ->
     on AC return (even with Lid CLOSED!): assert ES_SYSTEM_REQUIRED, force Wi-Fi
     reconnect (netsh wlan connect), poll TCP up to 60s, recover MT5 + main.py + sync!
"""

import ctypes
from ctypes import wintypes
import os
import re
import socket
import subprocess
import sys
import threading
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
SPURIOUS_WAKE_THRESHOLD_SEC = 15
ANTI_FLASH_COOLDOWN_SEC = 30
LOCAL_HEALTH_URL = f"http://{settings.HOST}:{settings.PORT}/api/vps/health"

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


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


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# {BA3E0F4D-B817-4094-A2D1-D56379E6A0F3}
GUID_LIDSWITCH_STATE_CHANGE = GUID(
    0xBA3E0F4D, 0xB817, 0x4094, (ctypes.c_ubyte * 8)(0xA2, 0xD1, 0xD5, 0x63, 0x79, 0xE6, 0xA0, 0xF3)
)


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 4),
    ]


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HANDLE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


def set_awake_execution_state(keep_awake: bool) -> None:
    """
    keep_awake=True:  Asserts ES_CONTINUOUS | ES_SYSTEM_REQUIRED so Windows NEVER enters
                      Unattended Sleep even when woken by RTC with the Lid CLOSED.
    keep_awake=False: Clears ES_SYSTEM_REQUIRED (ES_CONTINUOUS only) right before calling
                      SetSuspendState so Windows actually enters and stays in S3 Deep Sleep.
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if keep_awake else ES_CONTINUOUS
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        kernel32.SetThreadExecutionState(flags)
    except Exception as exc:
        logger.warning("SetThreadExecutionState(keep_awake=%s) error: %s", keep_awake, exc)


def start_lid_switch_listener() -> threading.Thread:
    """
    Runs a dedicated daemon thread listening for Win32 GUID_LIDSWITCH_STATE_CHANGE
    and persisting live lid_state ('OPEN' / 'CLOSED') into SQLite sentinel_meta.
    """
    def _listener_loop() -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = LRESULT
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.RegisterPowerSettingNotification.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), wintypes.DWORD]
            user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
            user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HANDLE

            def _wnd_proc(hwnd, msg, wparam, lparam):
                if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
                    try:
                        pbs = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                        val = int(pbs.Data[0])
                        lid_str = "OPEN" if val == 1 else "CLOSED"
                        vps_model.update_sentinel_meta(lid_state=lid_str)
                        logger.info("Win32 Lid Switch event received -> lid_state=%s", lid_str)
                    except Exception as exc:
                        logger.warning("Lid switch callback error: %s", exc)
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            proc_ref = WNDPROC(_wnd_proc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"MT5VpsLidListener_{os.getpid()}"
            wc = WNDCLASSW()
            wc.lpfnWndProc = proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            user32.RegisterClassW(ctypes.byref(wc))

            hwnd = user32.CreateWindowExW(0, cls_name, "MT5VpsLidListener", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                logger.warning("Lid listener CreateWindowExW failed: err=%s", ctypes.get_last_error())
                return

            hnotify = user32.RegisterPowerSettingNotification(
                hwnd, ctypes.byref(GUID_LIDSWITCH_STATE_CHANGE), DEVICE_NOTIFY_WINDOW_HANDLE
            )
            if not hnotify:
                logger.warning("RegisterPowerSettingNotification failed: err=%s", ctypes.get_last_error())
                user32.DestroyWindow(hwnd)
                return

            logger.info("Win32 GUID_LIDSWITCH_STATE_CHANGE listener registered cleanly")
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), hwnd, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            user32.UnregisterPowerSettingNotification(hnotify)
            user32.DestroyWindow(hwnd)
        except Exception as exc:
            logger.warning("Lid switch listener thread error: %s", exc)

    t = threading.Thread(target=_listener_loop, name="win32-lid-listener", daemon=True)
    t.start()
    return t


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


def enter_s3_with_rtc_wake(seconds: int, reason: str) -> Tuple[bool, float]:
    """
    Clears ES_SYSTEM_REQUIRED, arms a single Win32 hardware RTC waitable timer (fResume=True),
    and puts the laptop into S3 Deep Sleep.
    Returns (suspend_ok, slept_seconds).
    """
    seconds = max(30, int(seconds))
    enable_shutdown_privilege()
    set_awake_execution_state(False)  # Clear ES_SYSTEM_REQUIRED so Windows stays asleep!

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    powrprof = ctypes.WinDLL("powrprof", use_last_error=True)

    kernel32.CreateWaitableTimerW.restype = ctypes.c_void_p
    h_timer = kernel32.CreateWaitableTimerW(None, True, "MT5_VPS_SENTINEL_RTC_WAKE")
    if not h_timer:
        logger.error("CreateWaitableTimerW failed: err=%s", ctypes.get_last_error())
        return False, 0.0

    try:
        due_time = ctypes.c_int64(-1 * seconds * 10_000_000)
        ctypes.set_last_error(0)
        armed = kernel32.SetWaitableTimer(h_timer, ctypes.byref(due_time), 0, None, None, True)
        err = ctypes.get_last_error()
        if not armed or err == ERROR_NOT_SUPPORTED:
            logger.error("SetWaitableTimer(fResume=True) failed: armed=%s err=%s; aborting sleep", armed, err)
            return False, 0.0

        ac_now, pct_now = get_win32_power_status()
        lid_now = vps_model.get_sentinel_meta().get("lid_state", "UNKNOWN")
        sleep_start = time.time()
        logger.info(
            "Entering S3 Deep Sleep (%s) | AC=%s Bat=%s%% Lid=%s | RTC wake in %ss",
            reason, ac_now, pct_now, lid_now, seconds,
        )
        ok = bool(powrprof.SetSuspendState(False, False, False))
        slept_sec = max(0.0, time.time() - sleep_start)
        logger.info(
            "Resumed from S3 Deep Sleep (%s): SetSuspendState=%s, slept=%.1fs",
            reason, ok, slept_sec,
        )
        return ok, slept_sec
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


def run_hidden(cmd: list) -> str:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
            check=False,
        )
        return (res.stdout or "").strip()
    except Exception as exc:
        logger.warning("Command failed (%s): %s", cmd, exc)
        return ""


def apply_power_locks() -> None:
    ok, msg = power_service.enable_conservation_mode()
    logger.info("Conservation Mode enforced: %s (%s)", ok, msg)
    # Lock BOTH AC and DC so Windows NEVER fights sentinel.py for lid/idle/unattended sleep
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", "0"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "UNATTENDSLEEP", "0"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "UNATTENDSLEEP", "0"])
    run_hidden(["powercfg", "/change", "standby-timeout-ac", "0"])
    run_hidden(["powercfg", "/change", "standby-timeout-dc", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setactive", "SCHEME_CURRENT"])


# ---------- Sentinel Supervisor Class ----------
class VpsSentinel:
    def __init__(self) -> None:
        self._backend_proc: Optional[subprocess.Popen] = None
        self._last_active_write = 0.0
        self._last_remote_mode_poll = 0.0
        self._last_good_ssid: Optional[str] = None
        self._session = requests.Session()

    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "X-VPS-Key": settings.VPS_API_KEY,
        }

    # --- Wi-Fi Detection & Forced Reconnect ---
    def capture_current_ssid(self) -> Optional[str]:
        out = run_hidden(["netsh", "wlan", "show", "interfaces"])
        for line in out.splitlines():
            m = re.match(r"^\s*SSID\s*:\s*(.+)$", line)
            if m and m.group(1).strip():
                self._last_good_ssid = m.group(1).strip()
                return self._last_good_ssid
        if not self._last_good_ssid:
            prof = run_hidden(["netsh", "wlan", "show", "profiles"])
            for line in prof.splitlines():
                m = re.match(r"^\s*All User Profile\s*:\s*(.+)$", line)
                if m and m.group(1).strip():
                    self._last_good_ssid = m.group(1).strip()
                    break
        return self._last_good_ssid

    def force_wifi_reconnect(self) -> None:
        ssid = self._last_good_ssid or self.capture_current_ssid()
        if ssid:
            out = run_hidden(["netsh", "wlan", "connect", f"name={ssid}"])
            logger.info("Forced Wi-Fi reconnect (SSID=%s): %s", ssid, out or "sent")
        else:
            logger.warning("No saved Wi-Fi SSID found for forced reconnect")

    def is_tcp_online(self) -> bool:
        for host, port in (("trade.ponnostack.shop", 443), ("1.1.1.1", 443)):
            try:
                with socket.create_connection((host, port), timeout=3):
                    return True
            except Exception:
                continue
        return False

    def wait_for_internet(self, max_seconds: int = 60, force_reconnect: bool = False) -> bool:
        start = time.time()
        if force_reconnect and not self.is_tcp_online():
            self.force_wifi_reconnect()

        last_reconnect_try = start
        while (time.time() - start) < max_seconds:
            if self.is_tcp_online():
                try:
                    r = self._session.get(f"{settings.API_BASE_URL}/vps/status", timeout=5)
                    if r.status_code == 200:
                        self.capture_current_ssid()
                        return True
                except Exception:
                    pass
            if force_reconnect and (time.time() - last_reconnect_try) >= 15:
                self.force_wifi_reconnect()
                last_reconnect_try = time.time()
            time.sleep(3)
        return False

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
                time.sleep(4)
                logger.info("MetaTrader 5 running and initialized")
                return True
            time.sleep(1)
        logger.warning("Timed out waiting for terminal64.exe to appear")
        return False

    def start_backend(self) -> bool:
        if self.is_backend_healthy():
            return True
        if self.is_backend_process_running():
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

    # --- Remote Sync Helpers ---
    def push_sentinel_status(self, vps_status: str, state_code: str, state_reason: str = "", extra: Optional[dict] = None) -> bool:
        if not settings.API_BASE_URL or not settings.VPS_API_KEY:
            return False
        local_state = vps_model.get_vps_state()
        power = power_service.get_power_telemetry()
        system_health = power_service.get_system_health()
        meta = vps_model.get_sentinel_meta()
        payload = {
            "vps_status": vps_status,
            "state_code": state_code,
            "state_reason": state_reason or vps_status,
            "vps_mode": local_state["mode"],
            "lid_state": meta.get("lid_state") or "UNKNOWN",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "power": power,
            "system_health": system_health,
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
            logger.info("Pushed sentinel status '%s' (state_code=%s) -> HTTP %s", vps_status, state_code, resp.status_code)
            return resp.status_code == 200
        except Exception as exc:
            logger.warning("Best-effort push '%s' failed: %s", vps_status, exc)
            return False

    def sync_remote_mode_if_needed(self) -> str:
        local_mode = settings.normalize_mode(vps_model.get_vps_state()["mode"])
        if (time.time() - self._last_remote_mode_poll) >= 15:
            self._last_remote_mode_poll = time.time()
            try:
                r = self._session.get(f"{settings.API_BASE_URL}/vps/status", timeout=5)
                if r.status_code == 200:
                    remote_raw = ((r.json().get("data") or {}).get("vps_mode") or "").upper()
                    if remote_raw in ("SCHEDULED_12_21", "SCHEDULED_12_20", "SCHEDULED_11_20", "FULL_24_7"):
                        remote_mode = settings.normalize_mode(remote_raw)
                        if remote_mode != local_mode:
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
                reason = meta.get("last_sleep_reason") or "OFFLINE_GAP"
                started_iso = datetime.fromtimestamp(float(last_ts), tz=timezone.utc).isoformat()
                ended_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
                vps_model.add_downtime_log(started_iso, ended_iso, gap, reason)
                logger.info("Recorded prior downtime on startup: %ss (%s)", gap, reason)
        vps_model.update_sentinel_meta(
            last_active_ts=now_ts,
            outage_start_ts=None,
            last_sleep_reason=None,
            sentinel_started_ts=now_ts,
            continuous_start_ts=now_ts,
            state_code="ACTIVE",
        )

    # --- Anti-Flash Cooldown Helper ---
    def _anti_flash_cooldown(self, abort_on_ac_return: bool = True) -> bool:
        """
        Waits ANTI_FLASH_COOLDOWN_SEC (30s) after any spurious/aborted wake (<15s)
        so SetSuspendState can NEVER rapid-flash or beep.
        Returns True if AC returned during cooldown (when abort_on_ac_return=True).
        """
        logger.warning(
            "Spurious/short S3 wake (<%ss) detected — holding %ss anti-flash cooldown before retrying sleep",
            SPURIOUS_WAKE_THRESHOLD_SEC,
            ANTI_FLASH_COOLDOWN_SEC,
        )
        deadline = time.time() + ANTI_FLASH_COOLDOWN_SEC
        while time.time() < deadline:
            if abort_on_ac_return:
                ac, pct = get_win32_power_status()
                if ac == 1:
                    logger.info("AC returned during anti-flash cooldown! Aborting sleep retry.")
                    return True
                if pct != 255 and pct <= CRITICAL_BATTERY_PERCENT:
                    self.handle_low_battery_shutdown()
            time.sleep(2)
        return False

    # --- Schedule Window (Fixed 9 Hours: 12:00 PM - 9:00 PM BDT) ---
    def should_night_sleep(self, mode: str) -> Tuple[bool, Optional[datetime]]:
        if settings.normalize_mode(mode) != "SCHEDULED_12_21":
            return False, None
        now_bdt = datetime.now(BDT)
        if now_bdt.hour >= 21:
            next_wake = (now_bdt + timedelta(days=1)).replace(hour=11, minute=59, second=0, microsecond=0)
            return True, next_wake
        if now_bdt.hour < 11 or (now_bdt.hour == 11 and now_bdt.minute < 58):
            next_wake = now_bdt.replace(hour=11, minute=59, second=0, microsecond=0)
            return True, next_wake
        return False, None

    def handle_night_sleep(self, next_wake_bdt: datetime) -> None:
        self.capture_current_ssid()
        now_bdt = datetime.now(BDT)
        sleep_seconds = max(60, int((next_wake_bdt - now_bdt).total_seconds()))
        logger.info(
            "Outside SCHEDULED_12_21 window (%s BDT). Entering NIGHT_SLEEP until %s BDT (%ss)",
            now_bdt.strftime("%H:%M"),
            next_wake_bdt.strftime("%Y-%m-%d %H:%M"),
            sleep_seconds,
        )
        vps_model.update_sentinel_meta(state_code="NIGHT_SLEEP", last_sleep_reason="NIGHT_SLEEP")
        sleep_power = power_service.get_power_telemetry()
        sleep_power["estimated_watts"] = 0.8
        self.push_sentinel_status(
            "NIGHT_SLEEP",
            "NIGHT_SLEEP",
            "Scheduled Night Sleep (9 PM - 12 PM BDT)",
            extra={"next_wake_iso": next_wake_bdt.isoformat(), "power": sleep_power},
        )
        self.stop_backend()
        self.stop_mt5()
        sleep_start = time.time()
        vps_model.update_sentinel_meta(last_active_ts=sleep_start, last_sleep_reason="NIGHT_SLEEP")

        _, slept_sec = enter_s3_with_rtc_wake(sleep_seconds, "NIGHT_SLEEP")
        if slept_sec < SPURIOUS_WAKE_THRESHOLD_SEC:
            self._anti_flash_cooldown(abort_on_ac_return=False)

        # Woke up — immediately lock system awake (defeats Unattended Sleep even with Lid CLOSED!)
        set_awake_execution_state(True)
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
        vps_model.update_sentinel_meta(
            last_active_ts=wake_ts,
            last_sleep_reason=None,
            continuous_start_ts=wake_ts,
            state_code="ACTIVE",
        )
        self.wait_for_internet(max_seconds=60, force_reconnect=True)

    # --- Power-Outage S3 + 5-Min RTC Wake Loop (Zero Rapid Flashing!) ---
    def handle_low_battery_shutdown(self) -> None:
        logger.critical("CRITICAL LOW BATTERY (<=%s%%) on DC! Initiating safe shutdown...", CRITICAL_BATTERY_PERCENT)
        vps_model.update_sentinel_meta(last_sleep_reason="LOW_BATTERY_SHUTDOWN", state_code="LOW_BATTERY_SHUTDOWN")
        self.push_sentinel_status(
            "LOW_BATTERY_SHUTDOWN",
            "LOW_BATTERY_SHUTDOWN",
            "Critical Low Battery Shutdown (<=15%)",
            extra={"action_required": True},
        )
        self.stop_backend()
        self.stop_mt5()
        run_hidden(["shutdown", "/s", "/t", "5", "/c", "MT5 Personal VPS: Critical low battery safe shutdown"])
        sys.exit(0)

    def handle_power_outage(self) -> None:
        self.capture_current_ssid()
        logger.warning("AC power drop detected; running 5-second debounce...")
        time.sleep(5)
        ac, pct = get_win32_power_status()
        if ac != 0:
            logger.info("AC power flicker resolved (AC=%s); staying online.", ac)
            return

        meta = vps_model.get_sentinel_meta()
        outage_start = meta.get("outage_start_ts") or time.time()
        vps_model.update_sentinel_meta(
            outage_start_ts=outage_start,
            last_sleep_reason="POWER_CUT_SLEEP",
            state_code="POWER_CUT_SLEEP",
        )
        logger.warning("Confirmed AC power outage (Battery=%s%%). Pushing POWER_CUT_SLEEP and entering S3 RTC loop.", pct)

        self.push_sentinel_status("POWER_CUT_SLEEP", "POWER_CUT_SLEEP", "AC Power Cut (Battery S3 Sleep)")
        self.stop_backend()
        self.stop_mt5()

        while True:
            ac, pct = get_win32_power_status()
            if ac == 1:
                break
            if pct != 255 and pct <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()

            # Arm single +5-min RTC wake timer, clear ES_SYSTEM_REQUIRED, enter S3
            ok, slept_sec = enter_s3_with_rtc_wake(POWER_OUTAGE_WAKE_SECONDS, f"POWER_CUT_SLEEP(bat={pct}%)")

            ac_after, pct_after = get_win32_power_status()
            logger.info("Post-S3 power check: AC=%s, Battery=%s%%, slept=%.1fs", ac_after, pct_after, slept_sec)
            if ac_after == 1:
                break
            if pct_after != 255 and pct_after <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()

            # CRITICAL ANTI-FLASH GUARD: If sleep was aborted/spurious (<15s), wait 30s before retrying!
            if (not ok) or (slept_sec < SPURIOUS_WAKE_THRESHOLD_SEC):
                if self._anti_flash_cooldown(abort_on_ac_return=True):
                    break

        # ELECTRICITY RETURNED! Immediately defeat Unattended Sleep even if Lid is CLOSED!
        set_awake_execution_state(True)
        wake_ts = time.time()
        downtime_sec = max(0, int(wake_ts - float(outage_start)))
        lid_now = vps_model.get_sentinel_meta().get("lid_state", "UNKNOWN")
        logger.info(
            "AC electricity RETURNED after %ss (Lid=%s)! ES_SYSTEM_REQUIRED asserted; forcing Wi-Fi reconnect & recovering stack...",
            downtime_sec, lid_now,
        )
        apply_power_locks()
        vps_model.add_downtime_log(
            datetime.fromtimestamp(float(outage_start), tz=timezone.utc).isoformat(),
            datetime.fromtimestamp(wake_ts, tz=timezone.utc).isoformat(),
            downtime_sec,
            "POWER_CUT_SLEEP",
        )
        vps_model.update_sentinel_meta(
            last_active_ts=wake_ts,
            outage_start_ts=None,
            last_sleep_reason=None,
            continuous_start_ts=wake_ts,
            state_code="ACTIVE",
        )

        inet_ok = self.wait_for_internet(max_seconds=60, force_reconnect=True)
        logger.info("Post-outage Wi-Fi/internet recovery (Lid=%s): %s", lid_now, inet_ok)
        self.ensure_ordered_stack()
        sync_ok = self.push_sentinel_status("TRYING_ACTIVE", "TRYING_ACTIVE", "Recovering After AC Power Return")
        logger.info("Post-outage initial sync pushed (Lid=%s): %s", lid_now, sync_ok)

    # --- Main Forever Loop ---
    def run_forever(self) -> None:
        init_db()
        set_awake_execution_state(True)  # Keep Windows awake even when Lid is CLOSED!
        start_lid_switch_listener()
        apply_power_locks()
        self.capture_current_ssid()
        self.record_prior_downtime_on_boot()
        self.wait_for_internet(max_seconds=25, force_reconnect=True)
        self.sync_remote_mode_if_needed()

        logger.info("MT5 Personal VPS Sentinel active (PID=%s, SSID=%s)", os.getpid(), self._last_good_ssid)

        while True:
            try:
                ac, pct = get_win32_power_status()
                if ac == 0:
                    self.handle_power_outage()
                    continue

                # Ensure awake lock stays asserted while on AC
                set_awake_execution_state(True)

                mode = self.sync_remote_mode_if_needed()
                go_sleep, next_wake = self.should_night_sleep(mode)
                if go_sleep and next_wake is not None:
                    self.handle_night_sleep(next_wake)
                    continue

                self.ensure_ordered_stack()

                now_ts = time.time()
                if (now_ts - self._last_active_write) >= 5.0:
                    vps_model.update_sentinel_meta(last_active_ts=now_ts, outage_start_ts=None, state_code="ACTIVE")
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
        set_awake_execution_state(False)
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
