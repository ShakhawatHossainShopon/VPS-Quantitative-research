import logging
from logging.handlers import RotatingFileHandler
from core.config import settings
from core.log_buffer import attach_log_buffer


def get_logger(name: str = "mt5-vps") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        attach_log_buffer(logger)
        return logger

    settings.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = settings.LOG_DIR / "vps.log"

    logger.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    attach_log_buffer(logger)
    logger.propagate = False
    return logger
