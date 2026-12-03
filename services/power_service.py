import ctypes
import json
import re
import socket
import subprocess
import threading
import time
from typing import Any, Dict, Optional, Tuple
import psutil
from core.logger import get_logger
from models import vps_model

logger = get_logger("services.power_service")

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
IOCTL_LENOVO_CONSERVATION_SET = 0x831020F8
CONSERVATION_ON = 0x03
CREATE_NO_WINDOW = 0x08000000


class PowerService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._conservation_requested = False
        self._bat_health_cache: Dict[str, Any] = {
            "ts": 0.0,
            "designed_capacity_mwh": None,
            "full_charged_capacity_mwh": None,
            "battery_health_pct": None,
        }
        self._slow_sensors_cache: Dict[str, Any] = {
            "ts": 0.0,
            "cpu_temp_c": None,
            "wifi_ssid": None,
            "wifi_signal_pct": None,
            "net_latency_ms": None,
            "charge_rate_mw": 0,
            "wmi_charging": None,
        }

    def enable_conservation_mode(self) -> Tuple[bool, str]:
        """
        Enables Lenovo hardware Battery Conservation Mode (~55-62% cap)
        via \\.\\EnergyDrv IOCTL 0x831020F8 with uint32(0x03) and a 4-byte output buffer.
        """
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.CreateFileW(
                r"\\.\EnergyDrv",
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle == INVALID_HANDLE_VALUE or handle == 0:
                err = ctypes.get_last_error()
                return False, f"Cannot open \\\\.\\EnergyDrv (Win32Error={err})"

            try:
                in_buf = ctypes.c_uint32(CONSERVATION_ON)
                out_buf = ctypes.c_uint32(0)
                bytes_ret = ctypes.c_uint32(0)
                ok = kernel32.DeviceIoControl(
                    handle,
                    IOCTL_LENOVO_CONSERVATION_SET,
                    ctypes.byref(in_buf),
                    ctypes.sizeof(in_buf),
                    ctypes.byref(out_buf),
                    ctypes.sizeof(out_buf),
                    ctypes.byref(bytes_ret),
                    None,
                )
                if not ok:
                    err = ctypes.get_last_error()
                    return False, f"DeviceIoControl failed (Win32Error={err})"
                self._conservation_requested = True
                logger.info("Lenovo Battery Conservation Mode enabled via \\\\.\\EnergyDrv")
                return True, "Conservation mode enabled"
            finally:
                kernel32.CloseHandle(handle)
        except Exception as exc:
            logger.warning("Conservation mode IOCTL error: %s", exc)
            return False, str(exc)

    def _run_ps_json(self, ps_script: str, timeout: int = 8) -> Any:
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
            out = (res.stdout or "").strip()
            if out:
                return json.loads(out)
        except Exception as exc:
            logger.debug("PowerShell sensor query failed: %s", exc)
        return None

    def _refresh_battery_health(self) -> Dict[str, Any]:
        now = time.time()
        if (now - self._bat_health_cache["ts"]) < 600 and self._bat_health_cache["ts"] > 0:
            return self._bat_health_cache

        ps = (
            "$d = (Get-WmiObject -Namespace root\\wmi -Class BatteryStaticData -ErrorAction SilentlyContinue | Select-Object -First 1).DesignedCapacity; "
            "$f = (Get-WmiObject -Namespace root\\wmi -Class BatteryFullChargedCapacity -ErrorAction SilentlyContinue | Select-Object -First 1).FullChargedCapacity; "
            "@{ designed = $d; full = $f } | ConvertTo-Json -Compress"
        )
        data = self._run_ps_json(ps, timeout=8)
        designed = None
        full = None
        health_pct = None
        if isinstance(data, dict):
            try:
                if data.get("designed"):
                    designed = int(data["designed"])
                if data.get("full"):
                    full = int(data["full"])
                if designed and full and designed > 0:
                    health_pct = round((full / designed) * 100.0, 1)
            except Exception:
                pass

        self._bat_health_cache = {
            "ts": now,
            "designed_capacity_mwh": designed,
            "full_charged_capacity_mwh": full,
            "battery_health_pct": health_pct,
        }
        return self._bat_health_cache

    def _query_cpu_temp(self) -> Optional[float]:
        ps = (
            "$t = (Get-CimInstance -Namespace root\\wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction SilentlyContinue | Select-Object -First 1).CurrentTemperature; "
            "@{ raw = $t } | ConvertTo-Json -Compress"
        )
        data = self._run_ps_json(ps, timeout=6)
        if isinstance(data, dict) and data.get("raw"):
            try:
                temp_c = round((float(data["raw"]) / 10.0) - 273.15, 1)
                if 5.0 <= temp_c <= 115.0:
                    return temp_c
            except Exception:
                pass
        return None

    def _query_wifi(self) -> Tuple[Optional[str], Optional[int]]:
        try:
            res = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
            out = res.stdout or ""
            ssid = None
            signal_pct = None
            for line in out.splitlines():
                m_ssid = re.match(r"^\s*SSID\s*:\s*(.+)$", line)
                if m_ssid:
                    val = m_ssid.group(1).strip()
                    if val:
                        ssid = val
                m_sig = re.match(r"^\s*Signal\s*:\s*(\d+)\s*%", line)
                if m_sig:
                    signal_pct = int(m_sig.group(1))
            return ssid, signal_pct
        except Exception:
            return None, None

    def _query_net_latency(self) -> Optional[int]:
        for host, port in (("trade.ponnostack.shop", 443), ("1.1.1.1", 443)):
            t0 = time.perf_counter()
            try:
                with socket.create_connection((host, port), timeout=3):
                    return int(round((time.perf_counter() - t0) * 1000.0))
            except Exception:
                continue
        return None

    def _query_wmi_battery_rate(self) -> Tuple[int, Optional[bool]]:
        ps = (
            "$b = Get-CimInstance -Namespace root\\wmi -ClassName BatteryStatus -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "if ($b) { @{ cr = [int]$b.ChargeRate; chg = [bool]$b.Charging } | ConvertTo-Json -Compress }"
        )
        data = self._run_ps_json(ps, timeout=6)
        if isinstance(data, dict):
            try:
                return max(0, int(data.get("cr") or 0)), bool(data.get("chg"))
            except Exception:
                pass
        return 0, None

    def _refresh_slow_sensors(self) -> Dict[str, Any]:
        now = time.time()
        if (now - self._slow_sensors_cache["ts"]) < 15 and self._slow_sensors_cache["ts"] > 0:
            return self._slow_sensors_cache

        cpu_temp = self._query_cpu_temp()
        wifi_ssid, wifi_sig = self._query_wifi()
        net_lat = self._query_net_latency()
        charge_rate_mw, wmi_charging = self._query_wmi_battery_rate()

        self._slow_sensors_cache = {
            "ts": now,
            "cpu_temp_c": cpu_temp,
            "wifi_ssid": wifi_ssid,
            "wifi_signal_pct": wifi_sig,
            "net_latency_ms": net_lat,
            "charge_rate_mw": charge_rate_mw,
            "wmi_charging": wmi_charging,
        }
        return self._slow_sensors_cache

    def _get_mt5_process_info(self) -> Dict[str, Any]:
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                if (proc.info.get("name") or "").lower() == "terminal64.exe":
                    mem = proc.info.get("memory_info")
                    ram_mb = round(mem.rss / (1024 * 1024), 1) if mem else None
                    return {
                        "mt5_process_running": True,
                        "mt5_pid": int(proc.info["pid"]),
                        "mt5_ram_mb": ram_mb,
                    }
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return {
            "mt5_process_running": False,
            "mt5_pid": None,
            "mt5_ram_mb": None,
        }

    def get_power_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            bat = psutil.sensors_battery()
            boot_ts = psutil.boot_time()
            windows_uptime_sec = max(0, int(time.time() - boot_ts))

            battery_percent = int(round(bat.percent)) if bat else None
            ac_online = bool(bat.power_plugged) if bat else None

            charging = None
            if bat is not None:
                charging = bool(bat.power_plugged and (bat.secsleft not in (psutil.POWER_TIME_UNLIMITED,)))

            bh = self._refresh_battery_health()
            slow = self._refresh_slow_sensors()
            meta = vps_model.get_sentinel_meta()
            lid_state = meta.get("lid_state") or "UNKNOWN"
            cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)

            if slow.get("wmi_charging") is not None:
                charging = bool(slow["wmi_charging"])

            # Load-Calibrated Wall Power Estimator (Lenovo E40-70)
            if ac_online is False:
                estimated_watts = 0.0
            else:
                watts = 7.5 + (cpu_pct / 100.0) * 14.0
                if lid_state == "OPEN":
                    watts += 3.5
                if charging:
                    cr_mw = int(slow.get("charge_rate_mw") or 0)
                    watts += (cr_mw / 1000.0) if cr_mw > 0 else 15.0
                estimated_watts = round(watts, 1)

            return {
                "battery_percent": battery_percent,
                "ac_online": ac_online,
                "charging": charging,
                "conservation_mode": self._conservation_requested,
                "battery_health_pct": bh["battery_health_pct"],
                "designed_capacity_mwh": bh["designed_capacity_mwh"],
                "full_charged_capacity_mwh": bh["full_charged_capacity_mwh"],
                "lid_state": lid_state,
                "estimated_watts": estimated_watts,
                "power_source": "Load-Calibrated",
                "uptime_seconds": windows_uptime_sec,
                "cpu_percent": cpu_pct,
                "ram_percent": round(float(psutil.virtual_memory().percent), 1),
            }

    def get_system_health(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            vm = psutil.virtual_memory()
            disk = psutil.disk_usage("C:\\")
            boot_ts = psutil.boot_time()
            windows_uptime_sec = max(0, int(now - boot_ts))

            meta = vps_model.get_sentinel_meta()
            sent_start = meta.get("sentinel_started_ts")
            cont_start = meta.get("continuous_start_ts") or sent_start
            sentinel_uptime_sec = max(0, int(now - float(sent_start))) if sent_start else 0
            continuous_vps_uptime_sec = max(0, int(now - float(cont_start))) if cont_start else sentinel_uptime_sec

            slow = self._refresh_slow_sensors()
            mt5_proc = self._get_mt5_process_info()

            return {
                "cpu_percent": round(float(psutil.cpu_percent(interval=None)), 1),
                "ram_used_gb": round(vm.used / (1024 ** 3), 2),
                "ram_total_gb": round(vm.total / (1024 ** 3), 2),
                "ram_percent": round(float(vm.percent), 1),
                "disk_c_free_gb": round(disk.free / (1024 ** 3), 2),
                "disk_c_total_gb": round(disk.total / (1024 ** 3), 2),
                "disk_c_percent": round(float(disk.percent), 1),
                "cpu_temp_c": slow["cpu_temp_c"],
                "wifi_ssid": slow["wifi_ssid"],
                "wifi_signal_pct": slow["wifi_signal_pct"],
                "net_latency_ms": slow["net_latency_ms"],
                "windows_uptime_sec": windows_uptime_sec,
                "sentinel_uptime_sec": sentinel_uptime_sec,
                "continuous_vps_uptime_sec": continuous_vps_uptime_sec,
                "mt5_process_running": mt5_proc["mt5_process_running"],
                "mt5_pid": mt5_proc["mt5_pid"],
                "mt5_ram_mb": mt5_proc["mt5_ram_mb"],
            }


power_service = PowerService()
