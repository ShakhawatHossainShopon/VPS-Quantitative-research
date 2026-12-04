from fastapi import APIRouter
from controllers import position_sizer_controller
from models.position_sizer_model import PositionSizerPreviewRequest

router = APIRouter(prefix="/api/position-sizers", tags=["Position Sizers"])


@router.get("")
def list_all_position_sizers():
    return position_sizer_controller.get_position_sizers()


@router.post("/preview")
def preview_sizing(req: PositionSizerPreviewRequest):
    return position_sizer_controller.preview_position_size(req)


@router.get("/{model_id}")
def get_single_position_sizer(model_id: str):
    return position_sizer_controller.get_position_sizer_by_id(model_id)
