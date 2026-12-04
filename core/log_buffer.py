"""
Thread-safe Sanitized Backend Log Ring Buffer & Sentinel Tail Reader (`core/log_buffer.py`)
-------------------------------------------------------------------------------------------
Captures structured Python logging events (with exact `filename.py:lineno` and tracebacks)
plus external `sentinel` process lines from `logs/vps.log`, strictly bounded to 150 lines,
with mandatory automatic secret redaction before storing or syncing to `trade.ponnostack.shop`.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import traceback
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from core.config import settings

MAX_BUFFER_LINES = 150
_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*\|\s*([A-Z]+)\s*\|\s*([^|]+?)\s*\|\s*(.*)$"
)

# Regex scrubbers for credentials, tokens, API keys, and raw MT5 login IDs
_RE_BEARER = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}")
_RE_XVPS = re.compile(r"(?i)(X-VPS-Key\s*[:=]\s*)['\"]?[^\s,'\"]+['\"]?")
_RE_KV_SECRET = re.compile(
    r"(?i)\b(vps_api_key|api_key|password|passwd|pwd|secret|token|authorization)\b(\s*[:=]\s*)(['\"]?)([^'\"\s,;}{]+)\3"
)
_RE_MT5_LOGIN = re.compile(r"(?i)\b(mt5_login|login|account_id)\b(\s*[:=]\s*)(\d{5,})")


def _collect_runtime_secrets() -> List[str]:
    vals: List[str] = []
    for attr in ("VPS_API_KEY", "MT5_PASSWORD", "MT5_LOGIN"):
        raw = getattr(settings, attr, None)
        if raw is not None:
            s = str(raw).strip()
            if len(s) >= 5:
                vals.append(s)
    for k, v in os.environ.items():
        ku = k.upper()
        if any(tok in ku for tok in ("API_KEY", "SECRET", "PASSWORD", "TOKEN")) and v and len(v.strip()) >= 6:
            vals.append(v.strip())
    # Longest first so partial overlaps redact cleanly
    return sorted(set(vals), key=len, reverse=True)


def scrub_secrets(text: Optional[str]) -> str:
    """Mandatory secret scrubber: redacts API keys, passwords, tokens, and raw MT5 logins."""
    if not text:
        return ""
    out = str(text)
    for secret in _collect_runtime_secrets():
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = _RE_BEARER.sub(r"\1[REDACTED]", out)
    out = _RE_XVPS.sub(r"\1[REDACTED]", out)
    out = _RE_KV_SECRET.sub(r"\1\2[REDACTED]", out)
    out = _RE_MT5_LOGIN.sub(r"\1\2[REDACTED_LOGIN]", out)
    return out


def classify_source(logger_name: str, filename: str = "") -> str:
    low = f"{logger_name} {filename}".lower()
    if "sentinel" in low or "power_service" in low:
        return "SENTINEL"
    if "live_algo" in low or "algo_client" in low:
        return "LIVE_ALGO"
    if "backtest" in low:
        return "BACKTEST"
    if "mt5" in low:
        return "MT5"
    if "sync" in low:
        return "SYNC"
    return "API"


def _normalize_level(level: str) -> str:
    lv = str(level or "INFO").strip().upper()
    if lv == "WARN":
        return "WARNING"
    if lv in ("INFO", "WARNING", "ERROR", "CRITICAL"):
        return lv
    return "INFO"


class _RingBufferLogHandler(logging.Handler):
    def __init__(self, buf: "BackendLogBuffer") -> None:
        super().__init__(level=logging.INFO)
        self._buf = buf

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            tb_text: Optional[str] = None
            if record.exc_info:
                tb_text = "".join(traceback.format_exception(*record.exc_info)).strip()
            elif record.stack_info:
                tb_text = str(record.stack_info).strip()
            location = f"{record.filename}:{record.lineno}"
            source = classify_source(record.name, record.filename)
            ts_iso = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
            self._buf.record_entry(
                level=record.levelname,
                source=source,
                location=location,
                message=msg,
                traceback_text=tb_text,
                ts_iso=ts_iso,
            )
        except Exception:
            # Logging handler must never break application execution
            pass


class BackendLogBuffer:
    def __init__(self, maxlen: int = MAX_BUFFER_LINES) -> None:
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self._file_pos: Optional[int] = None
        self._file_bootstrapped = False
        self.handler = _RingBufferLogHandler(self)

    def record_entry(
        self,
        level: str,
        source: str,
        location: str,
        message: str,
        traceback_text: Optional[str] = None,
        ts_iso: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_msg = scrub_secrets(message)[:1200]
        clean_tb = scrub_secrets(traceback_text)[:4000] if traceback_text else None
        entry = {
            "seq": 0,
            "ts_iso": ts_iso or datetime.now(timezone.utc).isoformat(),
            "level": _normalize_level(level),
            "source": str(source or "API").upper(),
            "location": str(location or "unknown:0")[:120],
            "message": clean_msg,
            "traceback": clean_tb,
        }
        with self._lock:
            self._seq += 1
            entry["seq"] = self._seq
            self._entries.append(entry)
        return entry

    def _parse_file_line(self, line: str, only_external: bool) -> Optional[Dict[str, Any]]:
        m = _LOG_LINE_RE.match(line.strip())
        if not m:
            return None
        ts_local_str, lvl_raw, logger_name, msg = m.groups()
        lname = logger_name.strip()
        is_sentinel = "sentinel" in lname.lower()
        if only_external and not is_sentinel:
            return None
        try:
            # Local timestamp -> timezone-aware UTC ISO8601
            local_dt = datetime.strptime(ts_local_str, "%Y-%m-%d %H:%M:%S").astimezone()
            ts_iso = local_dt.astimezone(timezone.utc).isoformat()
        except Exception:
            ts_iso = datetime.now(timezone.utc).isoformat()
        src = classify_source(lname)
        loc = "sentinel.py:log" if is_sentinel else f"{lname}:log"
        return {
            "level": _normalize_level(lvl_raw),
            "source": src,
            "location": loc,
            "message": msg,
            "ts_iso": ts_iso,
        }

    def ingest_file_tail(self, log_path: Optional[Path] = None) -> None:
        """
        Bootstrap recent lines from `logs/vps.log` once on startup and continuously
        tail newly appended external `sentinel` process lines without duplicating in-process logs.
        """
        path = log_path or (settings.LOG_DIR / "vps.log")
        if not path.exists():
            return
        with self._lock:
            try:
                size = path.stat().st_size
                if not self._file_bootstrapped:
                    # Read last ~16 KB to seed startup/sentinel context without overwhelming buffer
                    start_pos = max(0, size - 16384)
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(start_pos)
                        if start_pos > 0:
                            fh.readline()  # align to full line boundary
                        lines = fh.readlines()[-50:]
                        self._file_pos = fh.tell()
                    self._file_bootstrapped = True
                    # Seed only if buffer is still sparse, or always seed sentinel lines
                    existing_count = len(self._entries)
                    for ln in lines:
                        parsed = self._parse_file_line(ln, only_external=(existing_count > 10))
                        if parsed:
                            self.record_entry(
                                level=parsed["level"],
                                source=parsed["source"],
                                location=parsed["location"],
                                message=parsed["message"],
                                ts_iso=parsed["ts_iso"],
                            )
                    return

                # Subsequent incremental tail: handle file truncation/rotation cleanly
                if self._file_pos is None or size < self._file_pos:
                    self._file_pos = 0
                if size == self._file_pos:
                    return
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(self._file_pos)
                    new_lines = fh.readlines()
                    self._file_pos = fh.tell()
                for ln in new_lines[-60:]:
                    parsed = self._parse_file_line(ln, only_external=True)
                    if parsed:
                        self.record_entry(
                            level=parsed["level"],
                            source=parsed["source"],
                            location=parsed["location"],
                            message=parsed["message"],
                            ts_iso=parsed["ts_iso"],
                        )
            except Exception:
                pass

    def get_sync_payload(self, limit: int = 120) -> Dict[str, Any]:
        """Return compact bounded snapshot for `POST /api/vps/sync`."""
        self.ingest_file_tail()
        now_utc = datetime.now(timezone.utc)
        cutoff_15m = now_utc - timedelta(minutes=15)

        with self._lock:
            all_entries = list(self._entries)

        error_count_total = 0
        error_count_15m = 0
        warning_count_total = 0
        last_error: Optional[Dict[str, Any]] = None

        for e in all_entries:
            lv = e["level"]
            if lv in ("ERROR", "CRITICAL"):
                error_count_total += 1
                last_error = e
                try:
                    dt = datetime.fromisoformat(str(e["ts_iso"]).replace("Z", "+00:00"))
                    if dt >= cutoff_15m:
                        error_count_15m += 1
                except Exception:
                    pass
            elif lv == "WARNING":
                warning_count_total += 1

        cap = max(1, min(150, int(limit)))
        return {
            "entries": all_entries[-cap:],
            "error_count_15m": error_count_15m,
            "error_count_total": error_count_total,
            "warning_count_total": warning_count_total,
            "last_error": last_error,
            "updated_at": now_utc.isoformat(),
        }


backend_log_buffer = BackendLogBuffer(maxlen=MAX_BUFFER_LINES)


def attach_log_buffer(logger_obj: logging.Logger) -> None:
    """Idempotently attach the sanitized ring-buffer handler to any logger."""
    if backend_log_buffer.handler not in logger_obj.handlers:
        logger_obj.addHandler(backend_log_buffer.handler)
