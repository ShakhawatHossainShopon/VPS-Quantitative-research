import ctypes
import time
from typing import Any, Dict, Tuple
import psutil
from core.logger import get_logger

logger = get_logger("services.power_service")

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
IOCTL_LENOVO_CONSERVATION_SET = 0x831020F8
CONSERVATION_ON = 0x03


class PowerService:
    def __init__(self) -> None:
        self._conservation_requested = False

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

    def get_power_telemetry(self) -> Dict[str, Any]:
        bat = psutil.sensors_battery()
        boot_ts = psutil.boot_time()
        uptime_seconds = max(0, int(time.time() - boot_ts))

        battery_percent = int(round(bat.percent)) if bat else None
        ac_online = bool(bat.power_plugged) if bat else None

        # On Lenovo E40-70 with conservation ON, AC is plugged in while percent sits ~55-65% and not actively charging
        charging = None
        if bat is not None:
            charging = bool(bat.power_plugged and (bat.secsleft not in (psutil.POWER_TIME_UNLIMITED,)))

        return {
            "battery_percent": battery_percent,
            "ac_online": ac_online,
            "charging": charging,
            "conservation_mode": self._conservation_requested,
            "uptime_seconds": uptime_seconds,
            "cpu_percent": round(float(psutil.cpu_percent(interval=None)), 1),
            "ram_percent": round(float(psutil.virtual_memory().percent), 1),
        }


power_service = PowerService()
