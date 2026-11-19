"""Retired in-memory exchange bridge. Use exchange_wallet.server instead.

The former adapter could lose keys and fabricate withdrawal TXIDs. It must
never accept deposits or withdrawals, even when a caller supplies a DAG.
The independent replacement requires an explicit private database, node,
network, authentication and confirmation policy.
"""


class ExchangeRPCAdapter:
    def __init__(self, dag):
        self.dag = dag

    def handle_rpc(self, method, params):
        return {"error": "Legacy exchange adapter is disabled; configure the persistent btck-wallet-rpc service",
                "code": -32000}
