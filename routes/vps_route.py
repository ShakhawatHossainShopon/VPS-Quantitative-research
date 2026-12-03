from fastapi import APIRouter
from controllers import vps_controller
from models.vps_model import ModeUpdateRequest

router = APIRouter(prefix="/api/vps", tags=["VPS"])


@router.get("/health")
def health():
    return vps_controller.get_health()


@router.get("/status")
def status():
    return vps_controller.get_status()


@router.post("/mode")
def mode(req: ModeUpdateRequest):
    return vps_controller.update_mode(req)


@router.get("/downtime")
def downtime():
    return vps_controller.get_downtime()


@router.post("/conservation/enable")
def enable_conservation():
    return vps_controller.enable_conservation()
