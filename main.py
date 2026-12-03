from contextlib import asynccontextmanager
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from core.config import settings
from core.database import init_db
from core.logger import get_logger
from core.router_registry import register_all_routes
from services.mt5_service import mt5_service
from services.power_service import power_service
from services.sync_service import sync_service

logger = get_logger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ok, msg = power_service.enable_conservation_mode()
    logger.info("Startup Conservation Mode check: %s (%s)", ok, msg)
    sync_service.start()
    try:
        yield
    finally:
        sync_service.stop()
        mt5_service.shutdown()


app = FastAPI(title="MT5 Personal VPS Backend", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Zero-touch auto-registration of every routes/*_route.py module
REGISTERED_ROUTES = register_all_routes(app)


@app.get("/")
def root():
    return {
        "success": True,
        "data": {"service": "mt5-vps", "registered_routes": REGISTERED_ROUTES},
        "message": "MT5 Personal VPS Backend running",
    }


if __name__ == "__main__":
    uvicorn.run("main:app", host=settings.HOST, port=settings.PORT, reload=False)
