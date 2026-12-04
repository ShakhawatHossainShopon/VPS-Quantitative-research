from typing import Any, Dict, List, Optional
from quant.engine.live_algo_engine import get_mt5_account_mode, live_algo_engine


class AlgoClientService:
    def list_clients(self) -> List[Dict[str, Any]]:
        return live_algo_engine.list_client_snapshots()

    def get_client(self, client_id: int) -> Optional[Dict[str, Any]]:
        return live_algo_engine.build_client_snapshot(client_id)

    def get_account_mode(self) -> str:
        return get_mt5_account_mode()

    def execute_demo_test_order(self, client_id: int) -> Dict[str, Any]:
        return live_algo_engine.execute_demo_verification_order(client_id)


algo_client_service = AlgoClientService()
