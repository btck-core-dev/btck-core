#!/usr/bin/env python3
"""Non-value local stealth recognition benchmark; no node, chain or real keys."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import resource
import sys
import time
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from privacy.stealth_address import StealthKeyPair,_G,_point_add,_pubkey_to_bytes
from exchange_wallet.wallet import ExchangeWallet


async def measure(count):
    key=StealthKeyPair()
    wallet=SimpleNamespace(view=key.view_priv,public_owners={key.spend_pub_bytes:0})
    own=key.get_public_stealth_address()
    outputs=[];point=_G;expected=0
    started=time.monotonic()
    for index in range(count):
        if index%100==0:
            r,p=StealthKeyPair.generate_one_time_stealth_output(own);expected+=1
        else:
            r,p=_pubkey_to_bytes(point),_pubkey_to_bytes(_G)
        outputs.append({'R_ephem_hex':r.hex(),'P_onetime_hex':p.hex()})
        point=_point_add(point,_G)
    construction=time.monotonic()-started
    maximum_gap=0.0;last=time.monotonic();observed=0
    started=last
    for index,out in enumerate(outputs):
        observed+=ExchangeWallet._owner(wallet,out) is not None
        if index%32==31:
            now=time.monotonic();maximum_gap=max(maximum_gap,now-last);last=now
            await asyncio.sleep(0)
    duration=time.monotonic()-started;maximum_gap=max(maximum_gap,time.monotonic()-last)
    assert observed==expected,(observed,expected)
    rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform!='darwin':rss*=1024
    return {'result':'PASS','scope':'Synthetic local ownership recognition, one public owner, distinct valid curve outputs',
        'outputs':count,'expected_owned':expected,'observed_owned':observed,
        'construction_seconds':construction,'scan_seconds':duration,'outputs_per_second':count/duration,
        'max_32_output_batch_seconds':maximum_gap,'process_peak_rss_bytes':rss,
        'is_mainnet_replay':False,'is_network_or_full_node_benchmark':False,
        'private_keys_written':False,'addresses_written':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--outputs',type=int,default=10000)
    a=p.parse_args()
    if not 100<=a.outputs<=100000:raise ValueError('Use 100 to 100000 synthetic outputs')
    a.output.mkdir(mode=0o700,parents=False,exist_ok=False)
    os.umask(0o077)
    (a.output/'started.json').write_text(json.dumps({'outputs':a.outputs,'scope':'non-value ownership benchmark'}))
    try:
        report=asyncio.run(measure(a.outputs))
        (a.output/'metrics.json').write_text(json.dumps(report,indent=2)+'\n')
    except BaseException as error:
        (a.output/'failure.json').write_text(json.dumps({'error_type':type(error).__name__}))
        raise
    print(json.dumps(report))


if __name__=='__main__':main()
