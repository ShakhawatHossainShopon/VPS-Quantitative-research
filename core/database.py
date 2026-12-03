import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from core.config import settings
from core.logger import get_logger

logger = get_logger("core.database")
_db_lock = threading.RLock()


@contextmanager
def get_connection():
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _db_lock:
        conn = sqlite3.connect(str(settings.DB_PATH), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def prune_downtime_logs(conn: sqlite3.Connection, max_rows: int = 10) -> None:
    conn.execute(
        """
        DELETE FROM downtime_logs
        WHERE id NOT IN (
            SELECT id FROM downtime_logs ORDER BY id DESC LIMIT ?
        )
        """,
        (max_rows,),
    )


def init_db() -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    initial_mode = settings.VPS_MODE if settings.VPS_MODE in settings.VALID_MODES else "SCHEDULED_11_20"
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vps_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                mode TEXT NOT NULL DEFAULT 'SCHEDULED_11_20',
                status TEXT NOT NULL DEFAULT 'ONLINE',
                last_sync_at TEXT,
                last_sync_ok INTEGER NOT NULL DEFAULT 0,
                last_sync_error TEXT,
                battery_percent INTEGER,
                ac_online INTEGER,
                charging INTEGER,
                conservation_mode INTEGER,
                uptime_seconds INTEGER DEFAULT 0,
                account_json TEXT,
                positions_json TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS downtime_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT 'UNKNOWN',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sentinel_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_active_ts REAL,
                outage_start_ts REAL,
                last_sleep_reason TEXT,
                lid_state TEXT DEFAULT 'UNKNOWN',
                sentinel_started_ts REAL,
                continuous_start_ts REAL,
                state_code TEXT DEFAULT 'ACTIVE',
                updated_at TEXT NOT NULL
            )
            """
        )
        # Safe idempotent migration for existing vps.db files
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(sentinel_meta)").fetchall()
        }
        for col_name, col_def in (
            ("lid_state", "TEXT DEFAULT 'UNKNOWN'"),
            ("sentinel_started_ts", "REAL"),
            ("continuous_start_ts", "REAL"),
            ("state_code", "TEXT DEFAULT 'ACTIVE'"),
        ):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE sentinel_meta ADD COLUMN {col_name} {col_def}")
        conn.execute(
            """
            INSERT OR IGNORE INTO vps_state (id, mode, status, updated_at)
            VALUES (1, ?, 'ONLINE', ?)
            """,
            (initial_mode, now_iso),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO sentinel_meta (id, last_active_ts, outage_start_ts, last_sleep_reason, lid_state, state_code, updated_at)
            VALUES (1, NULL, NULL, NULL, 'UNKNOWN', 'ACTIVE', ?)
            """,
            (now_iso,),
        )
        prune_downtime_logs(conn, max_rows=10)
    logger.info("SQLite WAL database initialized at %s", settings.DB_PATH)
