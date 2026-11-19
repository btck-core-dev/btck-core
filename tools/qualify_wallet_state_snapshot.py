"""Bounded synthetic node-side state paging measurement; no real wallets/nodes."""
import argparse
import json
import os
from pathlib import Path
import resource
import struct
import sys
import time
import tracemalloc

from node.blockdag import BlockDAG
from node.utxo_set import UTXOEntry
from node.wallet_state import WalletStateSnapshots
from privacy.stealth_address import _G, _pubkey_to_bytes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--outputs', type=int, default=100000)
    args = parser.parse_args()
    if not 1 <= args.outputs <= 250000:
        parser.error('This isolated harness is bounded to 1..250000 synthetic outputs')
    os.umask(0o077)
    output = Path(args.output)
    output.mkdir(mode=0o700, parents=False)
    scope = 'Synthetic node-side state snapshots; excludes full-node state allocation and wallet ownership cryptography'
    with (output/'events.jsonl').open('x') as file:
        file.write(json.dumps({'status':'started','outputs':args.outputs,'scope':scope})+'\n')
    try:
        dag = BlockDAG(network='simnet')
        public = _pubkey_to_bytes(_G).hex()
        for index in range(args.outputs):
            dag.utxo_set.utxos[(f'{index:064x}',0)] = UTXOEntry(1,public,public,0,kind='standard')
        dag.issued_supply_sats = args.outputs
        snapshots = WalletStateSnapshots(dag)
        tracemalloc.start()
        started = time.perf_counter()
        page = snapshots.page({'request_id':'synthetic-measurement','limit':1000})
        captured = time.perf_counter()
        snapshot_id = page['snapshot_id']
        key_bytes = sys.getsizeof(snapshots.sessions[snapshot_id]['keys'])
        # One current-map spend must not remove the output from the frozen cut.
        dag.utxo_set.utxos.pop((f'{args.outputs-1:064x}',0))
        dag.issued_supply_sats -= 1
        count = 0
        total = 0
        max_payload = 0
        while True:
            count += len(page['outputs'])
            total += sum(item['amount_satk'] for item in page['outputs'])
            max_payload = max(max_payload,len(json.dumps(page,separators=(',',':')).encode()))
            if page['done']:
                break
            page = snapshots.page({'snapshot_id':snapshot_id,'offset':page['next_offset'],'limit':1000})
        elapsed = time.perf_counter()-started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert count == args.outputs and total == args.outputs
        assert dag.utxo_set.total_value_sats() == dag.issued_supply_sats
        result = {'scope':scope,'result':'PASS','outputs':count,'snapshot_total_satk':total,
                  'key_reference_bytes':key_bytes,'pointer_bytes':struct.calcsize('P'),
                  'capture_and_first_page_seconds':captured-started,'total_paging_seconds':elapsed,
                  'peak_traced_snapshot_allocations_bytes':peak,'max_serialized_page_bytes':max_payload,
                  'process_peak_rss_bytes':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*(1 if sys.platform=='darwin' else 1024),
                  'is_mainnet_replay':False,'is_wallet_scanning_benchmark':False}
        with (output/'metrics.json').open('x') as file:
            json.dump(result,file,indent=2)
        print(json.dumps(result))
    except BaseException as error:
        with (output/'failure.json').open('x') as file:
            json.dump({'status':'failed','type':type(error).__name__,'scope':scope},file)
        raise


if __name__ == '__main__':
    main()
