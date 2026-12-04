from fastapi import APIRouter
from controllers import algo_client_controller

router = APIRouter(prefix="/api/algo-clients", tags=["Algo Clients"])


@router.get("")
def list_all_algo_clients():
    return algo_client_controller.list_clients()


@router.get("/{client_id}")
def get_single_algo_client(client_id: int):
    return algo_client_controller.get_client(client_id)


@router.post("/{client_id}/demo-test-order")
def trigger_demo_test_order(client_id: int):
    return algo_client_controller.run_demo_test_order(client_id)
