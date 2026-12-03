import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class Settings:
    BASE_DIR: Path = BASE_DIR
    DATA_DIR: Path = BASE_DIR / "data"
    LOG_DIR: Path = BASE_DIR / "logs"
    DB_PATH: Path = DATA_DIR / "vps.db"

    MT5_PATH: str = os.getenv("MT5_PATH", r"C:\Program Files\MetaTrader 5\terminal64.exe")
    API_BASE_URL: str = os.getenv("API_BASE_URL", "https://trade.ponnostack.shop/api").rstrip("/")
    VPS_API_KEY: str = os.getenv("VPS_API_KEY", "")
    SYNC_INTERVAL: int = max(1, int(os.getenv("SYNC_INTERVAL", "3")))
    HOST: str = os.getenv("HOST", "127.0.0.1")
    PORT: int = int(os.getenv("PORT", "5000"))

    VALID_MODES = ("SCHEDULED_12_21", "FULL_24_7")

    @classmethod
    def normalize_mode(cls, mode: str) -> str:
        m = (mode or "").strip().upper()
        if m in ("SCHEDULED_11_20", "SCHEDULED_12_20", "SCHEDULED_12_21"):
            return "SCHEDULED_12_21"
        if m == "FULL_24_7":
            return "FULL_24_7"
        return "SCHEDULED_12_21"

    VPS_MODE: str = normalize_mode.__func__(None, os.getenv("VPS_MODE", "SCHEDULED_12_21"))  # type: ignore


settings = Settings()
