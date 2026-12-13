#!/usr/bin/env python3
"""Fail-closed node-backed BTC-K wallet CLI.

Every usable network identity is embedded at build time. Public MAINNET wallet
packages carry the approved checkpoint-bound identity in an authenticated
adjacent sidecar and reject nodes advertising any other identity.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
from dataclasses import asdict
import getpass
import hashlib
import json
import multiprocessing
import os
import sys
import time
import zlib
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

WALLET_VERSION = "3.2.7-dev"
RECOVERY_SCHEME = "bip39-btck-dksap-v1"
DEFAULT_SYNC_URL = "https://wallet.bitcoin-k.com/api/wallet/sync"
DEFAULT_TIP_URL = "https://wallet.bitcoin-k.com/api/wallet/tip"
DEFAULT_BROADCAST_URL = "https://wallet.bitcoin-k.com/api/wallet/broadcast"

APPROVED_NETWORKS = {
    "mainnet": {
        "name": "mainnet",
        "chain_id": "btck-mainnet-v1",
        "genesis_hash": "b9249be0f1b57021a9cfef8241a499c6e975a91e24d6a3fc22ce850000000000",
        "consensus_fingerprint": "a050895ab227f67bffd2d495468b3d2f9763ff5a352b8c3fdf7392f6d78ec792",
    },
    "devnet": {
        "name": "devnet",
        "chain_id": "btck-devnet-v3",
        "genesis_hash": "00afe7ba34ab52100a7e086f8bf16cee97dfaa80eaf7bc157a8d933d6ed6fa2a",
        "consensus_fingerprint": "68766c59bc22f49956588e2f8a53d6670caa9e8b2801aa6bbb517beb394ddcab",
    },
    "testnet": {
        "name": "testnet",
        "chain_id": "btck-testnet-v3",
        "genesis_hash": "773ef89465a3f3e9eafa7a759740f7ee9f9046039b351af80f54518296f5b747",
        "consensus_fingerprint": "69d8e3337eba35f0ff5ff921a66b0b2506c0d38f4acc6c900de3276846972a97",
    },
}


def _load_packaged_identity() -> None:
    """Override build identity from the authenticated adjacent sidecar."""
    global WALLET_VERSION
    candidates = []
    configured = os.getenv("BTCK_WALLET_IDENTITY_FILE")
    if configured:
        candidates.append(Path(configured))
    if getattr(sys, "frozen", False):
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            candidates.append(Path(bundle_root) / "network_identity.json")
        candidates.append(Path(sys.executable).resolve().parent / "network_identity.json")
    else:
        candidates.append(Path(sys.argv[0]).resolve().parent / "network_identity.json")
        candidates.append(Path(__file__).resolve().parent / "network_identity.json")
    for path in candidates:
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        required = ("version", "name", "chain_id", "genesis_hash", "consensus_fingerprint")
        if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
            raise RuntimeError(f"Malformed wallet network identity: {path}")
        if payload["name"] != "mainnet":
            raise RuntimeError("Packaged wallet identity must be MAINNET")
        if len(payload["genesis_hash"]) != 64 or len(payload["consensus_fingerprint"]) != 64:
            raise RuntimeError("Packaged wallet identity hashes must be 32-byte hex")
        WALLET_VERSION = payload["version"]
        APPROVED_NETWORKS["mainnet"] = {
            key: payload[key] for key in ("name", "chain_id", "genesis_hash", "consensus_fingerprint")
        }
        break


_load_packaged_identity()

from privacy.private_files import is_private_path, restrict_private_path
from privacy.stealth_address import StealthKeyPair
from privacy.bip39 import WORDLIST, derive_btck_stealth_wallet, generate_mnemonic, mnemonic_to_seed, validate_mnemonic
from privacy.wallet_crypto import WALLET_FORMAT, decrypt_wallet_payload, encrypt_wallet_payload
from privacy.wallet_engine import SATK_PER_COIN, StealthWallet, UTXO, transaction_from_dict, transaction_to_dict


_SYNC_SCAN_KEYPAIR = None


def _sync_scan_worker_init(view_priv: int, spend_pub: bytes) -> None:
    global _SYNC_SCAN_KEYPAIR
    _SYNC_SCAN_KEYPAIR = StealthKeyPair(
        view_priv_scalar=view_priv, spend_pub_bytes=spend_pub,
    )


def _sync_scan_owned_chunk(outputs: list[dict]) -> list[dict]:
    if _SYNC_SCAN_KEYPAIR is None:
        raise RuntimeError("wallet scan worker was not initialized")
    return [
        output for output in outputs
        if _SYNC_SCAN_KEYPAIR.is_my_stealth_output(
            bytes.fromhex(output["R_ephem_hex"]),
            bytes.fromhex(output["P_onetime_hex"]),
        )
    ]


class CLIError(RuntimeError):
    pass


class BroadcastStatusUnknown(CLIError):
    """The relay may have accepted the transaction, but no answer was received."""


def rpc_call(args, method: str, params: dict | None = None):
    from wallet_node_connection import configuration, WalletNodeSession
    from node.rpc_client import RPCError
    urls, files = configuration(args)
    if urls:
        name = getattr(args,'node_network',None) or os.getenv('BTCK_WALLET_NODE_NETWORK','mainnet')
        if name not in APPROVED_NETWORKS:
            raise CLIError('Choose an approved wallet node network')
        try:
            with WalletNodeSession(urls,files,APPROVED_NETWORKS[name],timeout=args.timeout) as session:
                return session.call(method,params)
        except RPCError as error:
            raise CLIError(str(error)) from error
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    headers = {"Content-Type": "application/json"}
    token = args.rpc_token or os.getenv("BTCK_RPC_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(args.rpc_url, data=payload, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=args.timeout) as response:
            result = json.loads(response.read().decode())
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CLIError(f"Node RPC request failed: {exc}") from exc
    if "error" in result:
        raise CLIError(result["error"].get("message", "Node RPC error"))
    return result.get("result")


def broadcast_signed_package(args, package: dict) -> dict:
    """Submit only a network-bound signed package to the public relay."""
    from wallet_node_connection import configuration, WalletNodeSession
    from node.rpc_client import RPCError, RPCTransportError
    urls, files = configuration(args)
    if urls:
        identity = validate_network_identity(package.get('network', {}))
        tx = transaction_from_dict(package['transaction'])
        if package.get('format') != 'btck-signed-transfer-v1':
            raise CLIError('Expected a network-bound native signed package')
        try:
            with WalletNodeSession(urls, files, identity,
                    timeout=float(getattr(args,'timeout',20)), require_relay=True) as session:
                state = getattr(args, '_accepted_node_cursor', None)
                if state is not None:
                    session.bind(state)
                result = session.call('submitTransaction', {'transaction':package['transaction']})
        except (RPCTransportError, OSError) as error:
            raise BroadcastStatusUnknown('Node submission result is unknown; retain the original signed transaction') from error
        except (RPCError, ValueError, TypeError, KeyError) as error:
            raise BroadcastStatusUnknown('Node response is uncertain; retain the original signed transaction') from error
        if not isinstance(result,dict) or result.get('accepted') is not True or result.get('txid') != tx.txid:
            raise BroadcastStatusUnknown('Node did not return a matching acceptance; retain the original signed transaction')
        return result
    broadcast_url = str(getattr(args, "broadcast_url", DEFAULT_BROADCAST_URL))
    parsed = urlparse(broadcast_url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise CLIError("Wallet broadcast requires HTTPS (plain HTTP is allowed only on loopback)")
    request = Request(
        broadcast_url,
        data=json.dumps(package, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": f"BTC-K-Wallet/{WALLET_VERSION}"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=float(getattr(args, "timeout", 10.0))) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("message", str(exc))
        except Exception:
            detail = str(exc)
        raise CLIError(f"Transaction relay rejected the package: {detail}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise BroadcastStatusUnknown(
            "Transaction submission status is unknown because the relay response was not received; "
            "synchronize the wallet before attempting another payment"
        ) from exc
    if not isinstance(result, dict) or not result.get("accepted"):
        raise CLIError("Transaction relay did not accept the signed package")
    return result


def make_signed_package(tx, network: dict, package_id: str | None = None) -> dict:
    raw = transaction_to_dict(tx)
    return {
        "format": "btck-signed-transfer-v1",
        "package_id": package_id or hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "network": validate_network_identity(network),
        "transaction": raw,
    }


def amount_to_satk(value: str) -> int:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise CLIError("Amount must be a decimal number") from exc
    satk = amount * SATK_PER_COIN
    if amount <= 0 or satk != satk.to_integral_value():
        raise CLIError("Amount must be positive with no more than 8 decimal places")
    return int(satk)


def validate_network_identity(network: dict) -> dict:
    if not isinstance(network, dict):
        raise CLIError("Network identity must be an object")
    actual = {
        key: network.get(key)
        for key in ("name", "chain_id", "genesis_hash", "consensus_fingerprint")
    }
    expected = APPROVED_NETWORKS.get(str(actual["name"]))
    if expected is None or actual != expected:
        raise CLIError("Network identity is unknown or not approved by this wallet release")
    return actual


def read_json(path: str, description: str) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CLIError(f"Cannot read {description}: {exc}") from exc
    if not isinstance(payload, dict):
        raise CLIError(f"{description.capitalize()} must contain a JSON object")
    return payload


def write_private_json(path: Path, payload: dict) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise CLIError(f"Refusing to overwrite existing file: {path}") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        restrict_private_path(path, descriptor=handle.fileno())
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def _wallet_from_mnemonic(mnemonic: str, name: str, account_index: int = 0) -> StealthWallet:
    normalized = " ".join(mnemonic.strip().lower().split())
    if not validate_mnemonic(normalized):
        raise CLIError("Mnemonic is not a valid BIP-39 recovery phrase")
    _view, _spend, keypair = derive_btck_stealth_wallet(
        mnemonic_to_seed(normalized), account_index=account_index,
    )
    return StealthWallet(keypair=keypair, name=name)


def _encrypted_recoverable_wallet(
    wallet: StealthWallet,
    password: str,
    *,
    word_count: int,
    account_index: int = 0,
) -> dict:
    envelope = wallet.export_encrypted(password)
    envelope["recovery"] = {
        "scheme": RECOVERY_SCHEME,
        "word_count": int(word_count),
        "account_index": int(account_index),
        "mnemonic_stored": False,
    }
    return envelope


def _read_mnemonic_file(path: str) -> str:
    mnemonic_path = Path(path)
    try:
        if not is_private_path(mnemonic_path):
            raise CLIError("Mnemonic file must not be accessible by group or other users")
        return mnemonic_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CLIError(f"Cannot read mnemonic file: {exc}") from exc


def _prompt_visible_mnemonic(word_count: int) -> str:
    valid_words = set(WORDLIST)
    print("Recovery words will be visible while you type. Ensure nobody can see or record your screen.")
    words = []
    for index in range(word_count):
        while True:
            word = input(f"Enter recovery word {index + 1:02d}/{word_count}: ").strip().lower()
            if word in valid_words:
                words.append(word)
                break
            print("That word is not in the English BIP-39 word list. Check the spelling and try again.")
    return " ".join(words)


def _prompt_mnemonic(args, *, word_count: int) -> str:
    if getattr(args, "mnemonic_file", None):
        return _read_mnemonic_file(args.mnemonic_file)
    return _prompt_visible_mnemonic(word_count)


def _print_recovery_sheet(name: str, address: str, mnemonic: str) -> None:
    words = mnemonic.split()
    print("\n" + "=" * 72)
    print(f"WRITE DOWN NOW — {name}")
    print(f"Address: {address}")
    for offset in range(0, len(words), 4):
        print("  " + "   ".join(
            f"{index + 1:02d}. {words[index]}"
            for index in range(offset, min(offset + 4, len(words)))
        ))
    print("The recovery words are NOT stored in the wallet file and will not be shown again.")
    print("=" * 72)


def _confirm_recovery(
    wallet: StealthWallet,
    account_index: int = 0,
    word_count: int = 24,
) -> None:
    print("Re-enter every recovery word in order to verify your written backup.")
    repeated = _prompt_visible_mnemonic(word_count)
    recovered = _wallet_from_mnemonic(repeated, wallet.name, account_index=account_index)
    if not secrets_compare(wallet.address, recovered.address):
        raise CLIError("The recovery phrase does not restore this wallet; do not fund it")
    print("Full recovery verification passed.")


def wallet_password(args, *, confirm: bool = False) -> str:
    if args.password_file:
        try:
            password_path = Path(args.password_file)
            if not is_private_path(password_path):
                raise CLIError("Password file must not be accessible by group or other users")
            password = password_path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise CLIError(f"Cannot read password file: {exc}") from exc
    else:
        password = getpass.getpass("Wallet password: ")
        if confirm:
            repeated = getpass.getpass("Confirm wallet password: ")
            if not secrets_compare(password, repeated):
                raise CLIError("Wallet passwords do not match")
    if len(password) < 10:
        raise CLIError("Wallet password must contain at least 10 characters")
    return password


def secrets_compare(left: str, right: str) -> bool:
    import hmac
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def load_wallet(path: str, args) -> StealthWallet:
    wallet_path = Path(path)
    if not wallet_path.is_file():
        raise CLIError(f"Wallet file not found: {wallet_path}")
    raw = read_json(str(wallet_path), "wallet file")
    if raw.get("format") == WALLET_FORMAT:
        password = wallet_password(args)
    elif getattr(args, "allow_legacy_plaintext", False):
        password = None
    else:
        raise CLIError("Legacy plaintext wallet refused; run migrate-encrypt on an offline host")
    wallet = StealthWallet.load_from_json(str(wallet_path), password=password)
    wallet._source_path = wallet_path
    wallet._unlock_password = password
    return wallet


def _sync_cache_path(wallet: StealthWallet) -> Path | None:
    source = getattr(wallet, "_source_path", None)
    return Path(str(source) + ".sync.json") if source else None


def _sync_cache_matches(wallet):
    path=_sync_cache_path(wallet)
    expected=getattr(wallet,'_cache_generation',None)
    if path is None:return True
    if not path.exists():return expected is None
    private,public=decrypt_wallet_payload(read_json(str(path),'wallet sync cache'),wallet._unlock_password)
    return (public.get('wallet_address')==wallet.address
            and hasattr(wallet,'_cache_generation') and private.get('generation')==expected)


def _load_sync_cache(wallet: StealthWallet) -> dict:
    from wallet_payment_journal import operation_lock
    with operation_lock(wallet):
        path = _sync_cache_path(wallet)
        password = getattr(wallet, "_unlock_password", None)
        if path is None or password is None or not path.exists():
            return {"next_height": 0, "anchor_hash": "", "network": None}
        try:
            envelope = read_json(str(path), "wallet sync cache")
            private, public = decrypt_wallet_payload(envelope, password)
            cache_format = public.get("format")
            if cache_format not in {"btck-wallet-sync-cache-v1", "btck-wallet-sync-cache-v2"}:
                raise ValueError("unsupported cache format")
            if public.get("wallet_address") != wallet.address:
                raise ValueError("cache belongs to a different wallet")
            if cache_format == "btck-wallet-sync-cache-v2":
                if private.get("utxos_codec") != "zlib-json-rows-v1":
                    raise ValueError("unsupported UTXO cache codec")
                compressed = base64.b64decode(private.get("utxos_zlib_b64", ""), validate=True)
                decompressor = zlib.decompressobj()
                raw = decompressor.decompress(compressed, 512 * 1024 * 1024 + 1)
                if len(raw) > 512 * 1024 * 1024 or decompressor.unconsumed_tail:
                    raise ValueError("UTXO cache exceeds the safe decoding limit")
                raw += decompressor.flush()
                rows = json.loads(raw.decode("utf-8"))
                if not isinstance(rows, list) or len(rows) > 5_000_000:
                    raise ValueError("UTXO cache contains an invalid output list")
                wallet.utxos = [
                    UTXO(
                        txid=str(row[0]), vout=int(row[1]), amount_satk=int(row[2]),
                        R_ephem_hex=str(row[3]), P_onetime_hex=str(row[4]),
                        block_height=int(row[5]), is_coinbase=bool(row[6]),
                        timelock_until_height=int(row[7]), kind=str(row[8]), spent=bool(row[9]),
                    )
                    for row in rows
                    if isinstance(row, list) and len(row) == 10
                ]
                if len(wallet.utxos) != len(rows):
                    raise ValueError("UTXO cache contains a malformed output row")
            else:
                wallet.utxos = [UTXO(**item) for item in private.get("utxos", [])]
            wallet._cache_generation=private.get('generation')
            state = {
                "next_height": int(private.get("next_height", 0)),
                "anchor_hash": str(private.get("anchor_hash", "")),
                "network": private.get("network"),
            }
            undo=private.get('undo',[])
            if not isinstance(undo,list) or len(undo)>2048:
                raise ValueError('invalid encrypted reorganization history')
            if undo:
                state['_undo']=undo
            return state
        except (OSError, TypeError, ValueError, KeyError) as exc:
            raise CLIError(f"Encrypted wallet sync cache is unreadable: {exc}") from exc

def _save_sync_cache(wallet: StealthWallet, state: dict) -> None:
    from wallet_payment_journal import operation_lock
    with operation_lock(wallet):
        path = _sync_cache_path(wallet)
        password = getattr(wallet, "_unlock_password", None)
        if path is None or password is None:
            return
        if not _sync_cache_matches(wallet):
            raise CLIError('Wallet cache changed in another session; synchronize before saving stale state')
        generation=uuid.uuid4().hex
        rows = [
            [
                utxo.txid, utxo.vout, utxo.amount_satk,
                utxo.R_ephem_hex, utxo.P_onetime_hex, utxo.block_height,
                utxo.is_coinbase, utxo.timelock_until_height, utxo.kind, utxo.spent,
            ]
            for utxo in wallet.utxos
        ]
        compressed = zlib.compress(
            json.dumps(rows, separators=(",", ":")).encode("utf-8"), level=6,
        )
        private = {
            "next_height": int(state["next_height"]),
            "anchor_hash": str(state["anchor_hash"]),
            "network": state["network"],
            "generation":generation,
            "utxos_codec": "zlib-json-rows-v1",
            "utxos_zlib_b64": base64.b64encode(compressed).decode("ascii"),
            "undo": state.get('_undo',[]),
        }
        public = {"format": "btck-wallet-sync-cache-v2", "wallet_address": wallet.address}
        envelope = encrypt_wallet_payload(private, public, password)
        temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            restrict_private_path(temporary, descriptor=handle.fileno())
            json.dump(envelope, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        wallet._cache_generation=generation
        if os.name != 'nt':
            directory=os.open(path.parent,os.O_RDONLY)
            try:os.fsync(directory)
            finally:os.close(directory)
        # Failed/partial temporary files are retained, never silently erased.

def persist_current_wallet_state(wallet: StealthWallet) -> None:
    from wallet_payment_journal import operation_lock
    with operation_lock(wallet):
        """Persist in-memory spent flags without advancing the chain cursor."""
        if not _sync_cache_matches(wallet):
            raise CLIError('Wallet cache changed in another session; stale in-memory state cannot overwrite it')
        current_utxos = wallet.utxos
        try:
            state = _load_sync_cache(wallet)
        finally:
            wallet.utxos = current_utxos
        if state.get("network") is not None:
            _save_sync_cache(wallet, state)

def _fetch_sync_page(args, state: dict) -> dict:
    if getattr(args, '_node_session', None) is not None:
        return _fetch_sync_page_remote(args,state)
    cache=getattr(args,'public_ledger_cache',None)
    tip=getattr(args,'verified_sync_tip',None)
    limit=int(getattr(args,'sync_page_size',250))
    if cache is not None and tip is not None:
        try:
            page=cache.get(int(state['next_height']),limit,str(state['anchor_hash']),tip)
            if page is not None:
                return page
        except Exception:
            # A disposable public cache must never block wallet recovery.
            args.public_ledger_cache=None
            cache=None
    page=_fetch_sync_page_remote(args,state)
    if cache is not None:
        try:
            cache.put(page,limit,str(state['anchor_hash']))
        except Exception:
            args.public_ledger_cache=None
    return page


def _fetch_sync_page_remote(args, state: dict) -> dict:
    session = getattr(args, '_node_session', None)
    if session is not None:
        from node.rpc_client import RPCError
        try:
            session.bind(state)
            return session.call('getWalletSyncPage', {'from_height':int(state['next_height']),
                'anchor_hash':str(state['anchor_hash']),
                'limit':int(getattr(args,'sync_page_size',250)), 'unspent_only':False})
        except RPCError as error:
            raise CLIError(str(error)) from error
    sync_url = str(getattr(args, "sync_url", DEFAULT_SYNC_URL))
    parsed = urlparse(sync_url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise CLIError("Wallet sync requires HTTPS (plain HTTP is allowed only on loopback)")
    query = urlencode({
        "from_height": int(state["next_height"]),
        "limit": int(getattr(args, "sync_page_size", 250)),
        "anchor_hash": str(state["anchor_hash"]),
    })
    request = Request(f"{sync_url}?{query}", headers={"User-Agent": f"BTC-K-Wallet/{WALLET_VERSION}"})
    try:
        with urlopen(request, timeout=float(getattr(args, "timeout", 10.0))) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", str(exc))
        except Exception:
            detail = str(exc)
        raise CLIError(f"Wallet sync request failed: {detail}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CLIError(f"Wallet sync request failed: {exc}") from exc
    if not isinstance(result, dict) or result.get("format") != "btck-wallet-sync-v1":
        raise CLIError("Wallet sync endpoint returned an invalid response")
    return result


def fetch_wallet_tip(url: str = DEFAULT_TIP_URL, timeout: float = 5.0) -> dict:
    """Fetch and authenticate the edge-cached public chain cursor."""
    from wallet_node_connection import configuration, WalletNodeSession
    from node.rpc_client import RPCError
    urls, files = configuration()
    if urls and url == DEFAULT_TIP_URL:
        name = os.getenv('BTCK_WALLET_NODE_NETWORK','mainnet')
        if name not in APPROVED_NETWORKS:
            raise CLIError('Choose an approved wallet node network')
        try:
            with WalletNodeSession(urls,files,APPROVED_NETWORKS[name],timeout=timeout) as session:
                return session.tip()
        except RPCError as error:
            raise CLIError(str(error)) from error
    parsed = urlparse(str(url))
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise CLIError("Wallet tip checks require HTTPS (plain HTTP is allowed only on loopback)")
    request = Request(str(url), headers={"User-Agent": f"BTC-K-Wallet/{WALLET_VERSION}"})
    try:
        with urlopen(request, timeout=float(timeout)) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", str(exc))
        except Exception:
            detail = str(exc)
        raise CLIError(f"Wallet tip request failed: {detail}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CLIError(f"Wallet tip request failed: {exc}") from exc
    if not isinstance(result, dict) or result.get("format") != "btck-wallet-tip-v1":
        raise CLIError("Wallet tip endpoint returned an invalid response")
    network = validate_network_identity(result.get("network", {}))
    tip_height = int(result.get("tip_height", -1))
    tip_hash = str(result.get("tip_hash", ""))
    if tip_height < 0 or len(tip_hash) != 64:
        raise CLIError("Wallet tip endpoint returned an invalid chain cursor")
    return {
        "tip_height": tip_height,
        "tip_hash": tip_hash,
        "observed_at": float(result.get("observed_at", 0.0) or 0.0),
        "network": network,
    }


def _rewind_wallet_suffix(state,utxo_map,count=64):
    """Undo a bounded local suffix, restoring owned spends as well as credits.

    Records live only in the wallet's encrypted cache, never the public cache.
    Validate the whole rollback chain before mutating any in-memory balance.
    """
    undo=list(state.get('_undo',[]))
    selected=undo[-max(1,count):]
    expected_height=int(state['next_height'])-1
    expected_hash=str(state['anchor_hash'])
    if not selected:
        raise CLIError('No local suffix is available for rollback')
    restored=[]
    for change in reversed(selected):
        if change['height']!=expected_height or change['hash']!=expected_hash:
            raise CLIError('Encrypted rollback cursor is discontinuous')
        expected_height-=1
        expected_hash=change['previous_hash']
        restored.append((change,[UTXO(**item) for item in change['spent']]))
    for change,spent in restored:
        for txid,vout in change['created']:
            utxo_map.pop((str(txid),int(vout)),None)
        for item in spent:
            utxo_map[(item.txid,item.vout)]=item
    return {**state,'next_height':expected_height+1,'anchor_hash':expected_hash,
            '_undo':undo[:-len(selected)]}


def _checkpoint_scan_state(args, wallet, state, *, private_changed=False, force=False):
    if not getattr(args, 'live_session_cache', False):
        _save_sync_cache(wallet, state)
        return
    # State belongs to this unlocked wallet object, never a global/shared cache.
    # Cursor-only updates can be replayed from the older encrypted checkpoint
    # after a crash. Ownership changes and rewinds must persist immediately.
    wallet._live_sync_state = state
    dirty = getattr(wallet, '_live_sync_dirty', False) or private_changed or force
    if dirty or time.monotonic()-getattr(wallet, '_live_sync_saved_at', 0) >= 30:
        wallet._live_sync_dirty = True
        _save_sync_cache(wallet, state)
        wallet._live_sync_saved_at = time.monotonic()
        wallet._live_sync_dirty = False


def scan_wallet(args, wallet: StealthWallet, progress_callback=None, **options):
    from wallet_payment_journal import operation_lock
    with operation_lock(wallet):
        from wallet_node_connection import configuration, WalletNodeSession
        from node.rpc_client import RPCError
        urls, files = configuration(args)
        if not urls:
            return _scan_wallet_history(args, wallet, progress_callback, **options)
        name = getattr(args, 'node_network', None) or os.getenv('BTCK_WALLET_NODE_NETWORK','mainnet')
        if name not in APPROVED_NETWORKS:
            raise CLIError('Choose an approved wallet node network')
        identity = APPROVED_NETWORKS[name]
        try:
            with WalletNodeSession(urls, files, identity, timeout=float(getattr(args,'timeout',20))) as session:
                args._node_session = session
                return _scan_wallet_history(args, wallet, progress_callback, **options)
        except RPCError as error:
            raise CLIError(str(error)) from error
        finally:
            args._node_session = None

def _scan_wallet_history(args, wallet: StealthWallet, progress_callback=None, *,
                allow_full_rescan=True, max_pages=None):
    live_session = getattr(args, 'live_session_cache', False)
    state = getattr(wallet, '_live_sync_state', None) if live_session else None
    if state is not None and not _sync_cache_matches(wallet):
        state=None
        wallet._live_sync_state=None
    if state is None:
        state = _load_sync_cache(wallet)
        if live_session:
            wallet._live_sync_state = state
            wallet._live_sync_saved_at = time.monotonic() if state.get('network') else 0
    if not allow_full_rescan and int(state['next_height']) <= 0:
        raise CLIError('A verified encrypted checkpoint is required; full rescan is disabled')
    reset_attempted = False
    pages = 0
    rewinds = 0
    workers = max(1, min(int(getattr(args, "sync_workers", 1)), os.cpu_count() or 1))
    executor = None
    if workers > 1:
        executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_sync_scan_worker_init,
            initargs=(wallet.keypair.view_priv, wallet.keypair.spend_pub_bytes),
        )
    utxo_map = {(item.txid, item.vout): item for item in wallet.utxos}
    try:
        while True:
            if max_pages is not None and pages >= max_pages:
                raise CLIError('Bounded incremental catch-up is incomplete; payment remains held')
            pages += 1
            print(
                f"Syncing chain data from height {state['next_height']}...",
                file=sys.stderr, flush=True,
            )
            try:
                page = _fetch_sync_page(args, state)
            except CLIError as exc:
                cursor_changed = (int(state['next_height'])>0 and
                    ('stale' in str(exc).lower() or 'outside the canonical' in str(exc).lower()))
                if cursor_changed and state.get('_undo') and rewinds<32:
                    state=_rewind_wallet_suffix(state,utxo_map)
                    wallet.utxos=list(utxo_map.values())
                    from wallet_payment_journal import PaymentJournal
                    if PaymentJournal.exists(wallet):
                        with PaymentJournal(wallet) as journal:
                            journal.rewind(state['next_height'])
                            journal.mask_pending()
                    shared=getattr(args,'public_ledger_cache',None)
                    if shared is not None:
                        shared.discard_from(state['next_height'])
                    _checkpoint_scan_state(args,wallet,state,force=True)
                    rewinds+=1
                    print(f"Chain suffix changed; resuming from height {state['next_height']} (history retained).",
                          file=sys.stderr,flush=True)
                    continue
                if (
                    not reset_attempted
                    and cursor_changed
                    and not state.get('_undo')
                ):
                    if not allow_full_rescan:
                        raise CLIError('Checkpoint needs operator recovery; full rescan is disabled') from exc
                    print("Chain cursor changed; safely resyncing from genesis...", file=sys.stderr, flush=True)
                    from wallet_payment_journal import PaymentJournal
                    if PaymentJournal.exists(wallet):
                        with PaymentJournal(wallet) as journal:journal.rewind(0)
                    wallet.utxos = []
                    utxo_map = {}
                    state = {"next_height": 0, "anchor_hash": "", "network": None}
                    shared=getattr(args,'public_ledger_cache',None)
                    if shared is not None:
                        shared.clear()
                    _checkpoint_scan_state(args,wallet,state,force=True)
                    reset_attempted = True
                    continue
                raise
            network = validate_network_identity(page.get("network", {}))
            if state["network"] is not None and state["network"] != network:
                raise CLIError("Wallet sync cache network identity does not match the endpoint")
            if int(page.get("from_height", -1)) != int(state["next_height"]):
                raise CLIError("Wallet sync endpoint returned a discontinuous page")

            all_created = [
                output for block in page.get("blocks", [])
                for output in block.get("created", [])
            ]
            if executor is None:
                global _SYNC_SCAN_KEYPAIR
                _SYNC_SCAN_KEYPAIR = wallet.keypair
                owned = _sync_scan_owned_chunk(all_created)
            else:
                chunks = [all_created[offset:offset + 256] for offset in range(0, len(all_created), 256)]
                owned = [
                    output
                    for matched in executor.map(_sync_scan_owned_chunk, chunks)
                    for output in matched
                ]
            owned_map = {(str(item["txid"]), int(item.get("vout", 0))): item for item in owned}

            expected_height = int(state["next_height"])
            previous_hash = str(state["anchor_hash"])
            undo=list(state.get('_undo',[]))
            private_changed = False
            for block in page.get("blocks", []):
                if int(block.get("height", -1)) != expected_height:
                    raise CLIError("Wallet sync endpoint returned non-contiguous block heights")
                block_hash = str(block.get("hash", ""))
                if len(block_hash) != 64:
                    raise CLIError("Wallet sync endpoint returned an invalid block hash")
                change={'height':expected_height,'hash':block_hash,'previous_hash':previous_hash,
                        'created':[],'spent':[]}
                for output in block.get("created", []):
                    outpoint = (str(output["txid"]), int(output.get("vout", 0)))
                    if outpoint not in owned_map or outpoint in utxo_map:
                        continue
                    utxo_map[outpoint] = UTXO(
                        txid=outpoint[0], vout=outpoint[1],
                        amount_satk=int(output["amount_satk"]),
                        R_ephem_hex=str(output["R_ephem_hex"]),
                        P_onetime_hex=str(output["P_onetime_hex"]),
                        block_height=int(output.get("height", 0)),
                        is_coinbase=bool(output.get("is_coinbase", False)),
                        timelock_until_height=int(output.get("timelock_until_height", 0) or 0),
                        kind=str(output.get("kind", "standard")),
                    )
                    change['created'].append(list(outpoint))
                    private_changed = True
                created_here = {tuple(point) for point in change['created']}
                for item in block.get("spent", []):
                    removed=utxo_map.pop((str(item["txid"]), int(item["vout"])), None)
                    if removed is not None and (removed.txid,removed.vout) not in created_here:
                        change['spent'].append(asdict(removed))
                        private_changed = True
                undo.append(change)
                if len(undo)>2048:
                    del undo[0]
                expected_height += 1
                previous_hash = block_hash

            if int(page.get("next_height", -1)) != expected_height:
                raise CLIError("Wallet sync endpoint returned an invalid next-height cursor")
            if str(page.get("anchor_hash", "")) != previous_hash:
                raise CLIError("Wallet sync endpoint returned an invalid anchor hash")

            wallet.utxos = list(utxo_map.values())
            state = {
                "next_height": int(page["next_height"]),
                "anchor_hash": str(page["anchor_hash"]),
                "network": network,
                "_undo":undo,
            }
            from wallet_payment_journal import PaymentJournal
            if PaymentJournal.exists(wallet):
                with PaymentJournal(wallet) as journal:
                    journal.observe(page)
                    journal.mask_pending()
            _checkpoint_scan_state(args,wallet,state,private_changed=private_changed)
            args._accepted_node_cursor = dict(state)
            tip_height = int(page["tip_height"])
            completed = min(state["next_height"], tip_height + 1)
            percent = 100.0 if tip_height < 0 else completed * 100.0 / (tip_height + 1)
            print(
                f"Sync progress: {completed}/{tip_height + 1} ({percent:.1f}%); "
                f"{len(wallet.utxos)} unspent outputs identified",
                file=sys.stderr, flush=True,
            )
            if progress_callback is not None:
                progress_callback({
                    "completed": completed,
                    "total": tip_height + 1,
                    "percent": percent,
                    "tracked_outputs": len(wallet.utxos),
                    "tracked_satk": wallet.get_balance_satk(),
                    "spendable_satk": wallet.get_spendable_balance_satk(
                        max(0, completed - 1)
                    ),
                })
            if page.get("done"):
                return {"selected_height": tip_height,"selected_hash":str(state['anchor_hash'])}, network
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)


def cmd_new(args):
    words = int(getattr(args, "words", 24))
    mnemonic = generate_mnemonic(256 if words == 24 else 128)
    wallet = _wallet_from_mnemonic(mnemonic, args.name)
    output = Path(args.output or f"{args.name}_wallet.json")
    write_private_json(
        output,
        _encrypted_recoverable_wallet(
            wallet, wallet_password(args, confirm=True), word_count=words,
        ),
    )
    print(f"Encrypted wallet created: {output} (mode 600)")
    print(f"Address: {wallet.address}")
    _print_recovery_sheet(args.name, wallet.address, mnemonic)
    if not getattr(args, "skip_immediate_recovery_check", False):
        _confirm_recovery(wallet, word_count=words)


def cmd_restore(args):
    mnemonic = " ".join(
        _prompt_mnemonic(args, word_count=int(args.words)).strip().lower().split()
    )
    words = len(mnemonic.split())
    wallet = _wallet_from_mnemonic(mnemonic, args.name, account_index=args.account_index)
    output = Path(args.output)
    write_private_json(
        output,
        _encrypted_recoverable_wallet(
            wallet,
            wallet_password(args, confirm=True),
            word_count=words,
            account_index=args.account_index,
        ),
    )
    print(f"Wallet restored to: {output} (mode 600)")
    print(f"Address: {wallet.address}")


def cmd_verify_recovery(args):
    wallet = load_wallet(args.wallet, args)
    raw = read_json(args.wallet, "wallet file")
    recovery = raw.get("recovery", {})
    if recovery.get("scheme") != RECOVERY_SCHEME:
        raise CLIError("Wallet does not declare the supported mnemonic recovery scheme")
    account_index = int(recovery.get("account_index", 0))
    recovered = _wallet_from_mnemonic(
        _prompt_mnemonic(
            args, word_count=int(recovery.get("word_count", 24)),
        ),
        wallet.name,
        account_index=account_index,
    )
    if not secrets_compare(wallet.address, recovered.address):
        raise CLIError("Recovery phrase does not reproduce this wallet address")
    print("Recovery verified: mnemonic and encrypted wallet produce the same address.")
    print(f"Address: {wallet.address}")


def cmd_eco_output(args):
    wallet = load_wallet(args.wallet, args)
    r_ephem, p_onetime = StealthKeyPair.generate_one_time_stealth_output(wallet.address)
    if not wallet.keypair.is_my_stealth_output(r_ephem, p_onetime):
        raise CLIError("Internal error: generated ecosystem output is not recoverable by this wallet")
    payload = {
        "format": "btck-mainnet-eco-output-v1",
        "wallet_address": wallet.address,
        "eco_fund_output": [r_ephem.hex(), p_onetime.hex()],
        "field_order": ["R_ephem", "P_onetime"],
    }
    write_private_json(Path(args.out), payload)
    print(f"Verified public ecosystem output written: {args.out}")
    print(json.dumps(payload, indent=2))


def cmd_init_mainnet_wallets(args):
    destination = Path(args.output_dir).expanduser()
    existed = destination.exists()
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not existed:
        restrict_private_path(destination, directory=True)
    if not is_private_path(destination):
        raise CLIError("Output directory must not be accessible by group or other users")
    roles = (
        ("personal", "BTC-K Mainnet Personal / Mining"),
        ("pool_treasury", "BTC-K Mainnet Pool Treasury"),
        ("eco_fund", "BTC-K Mainnet Ecosystem Fund"),
    )
    targets = {role: destination / f"{role}_wallet.json" for role, _name in roles}
    targets["public"] = destination / "mainnet_wallet_public.json"
    if targets["public"].exists():
        raise CLIError(
            "Mainnet public wallet parameters already exist; refusing to overwrite the established identities"
        )
    existing_wallets = [targets[role] for role, _name in roles if targets[role].exists()]
    if existing_wallets and not getattr(args, "resume", False):
        raise CLIError(
            "An incomplete wallet setup was found; use --resume to verify the existing wallets and continue"
        )

    created: dict[str, tuple[StealthWallet, str]] = {}
    word_count = int(args.words)
    for role, name in roles:
        if targets[role].exists():
            print(f"\nExisting wallet found: {name}")
            existing_wallet = load_wallet(str(targets[role]), args)
            raw = read_json(str(targets[role]), "wallet file")
            recovery = raw.get("recovery", {})
            if recovery.get("scheme") != RECOVERY_SCHEME:
                raise CLIError(f"Existing {role} wallet has no supported recovery metadata")
            existing_word_count = int(recovery.get("word_count", word_count))
            existing_account_index = int(recovery.get("account_index", 0))
            _confirm_recovery(
                existing_wallet,
                account_index=existing_account_index,
                word_count=existing_word_count,
            )
            created[role] = (existing_wallet, "")
            continue
        print(f"\nCreate password for {name} (minimum 10 characters).")
        password = wallet_password(args, confirm=True)
        mnemonic = generate_mnemonic(256 if word_count == 24 else 128)
        wallet = _wallet_from_mnemonic(mnemonic, name)
        write_private_json(
            targets[role],
            _encrypted_recoverable_wallet(
                wallet, password, word_count=word_count,
            ),
        )
        restored = StealthWallet.load_from_json(str(targets[role]), password=password)
        if restored.address != wallet.address:
            raise CLIError(f"Encrypted round-trip verification failed for {role}")
        created[role] = (wallet, mnemonic)
        _print_recovery_sheet(name, wallet.address, mnemonic)
        if not getattr(args, "skip_immediate_recovery_check", False):
            _confirm_recovery(wallet, word_count=word_count)

    eco_wallet = created["eco_fund"][0]
    r_ephem, p_onetime = StealthKeyPair.generate_one_time_stealth_output(eco_wallet.address)
    if not eco_wallet.keypair.is_my_stealth_output(r_ephem, p_onetime):
        raise CLIError("Generated ecosystem output failed ownership verification")
    public = {
        "format": "btck-mainnet-wallet-public-v1",
        "personal_address": created["personal"][0].address,
        "pool_treasury_address": created["pool_treasury"][0].address,
        "eco_fund_address": eco_wallet.address,
        "eco_fund_output": [r_ephem.hex(), p_onetime.hex()],
        "eco_fund_output_order": ["R_ephem", "P_onetime"],
    }
    write_private_json(targets["public"], public)
    print(f"\nThree encrypted wallets and verified public parameters created in: {destination}")
    print("Before funding or genesis, run verify-recovery separately for all three wallets.")


def cmd_info(args):
    wallet = load_wallet(args.wallet, args)
    print(f"Name: {wallet.name}")
    print(f"Address: {wallet.address}")
    print(f"Spend public key: {wallet.keypair.spend_pub_bytes.hex()}")
    print(f"View public key: {wallet.keypair.view_pub_bytes.hex()}")
    if args.show_private:
        if not args.i_understand:
            raise CLIError("Printing secrets requires --i-understand-private-key-risk")
        print(f"Spend private key: {wallet.keypair.spend_priv:064x}")
        print(f"View private key: {wallet.keypair.view_priv:064x}")


def cmd_balance(args):
    wallet = load_wallet(args.wallet, args)
    snapshot, _network = scan_wallet(args, wallet)
    print(f"Network height: {snapshot['selected_height']}")
    print(f"Address: {wallet.address}")
    height = int(snapshot["selected_height"])
    spendable_satk = wallet.get_spendable_balance_satk(height)
    print(f"Tracked outputs: {len(wallet.utxos)}")
    tracked_satk = wallet.get_balance_satk()
    if args.unit == "satk":
        print(f"Tracked balance: {tracked_satk:,} SatK")
        print(f"Spendable balance: {spendable_satk:,} SatK")
    else:
        print(f"Tracked balance: {tracked_satk / SATK_PER_COIN:.8f} BTC-K")
        print(f"Spendable balance: {spendable_satk / SATK_PER_COIN:.8f} BTC-K")
    print("Display unit only; 1 BTC-K = 100,000,000 SatK.")


def send_wallet_payment(args,wallet,destination,amount,fee,height,network,*,request_id=None):
    from wallet_payment_journal import PaymentJournal,operation_lock,PaymentHeld
    request_id = uuid.uuid4().hex if request_id is None else request_id
    policy = {'destination':destination,'amount_satk':amount,'fee_satk':fee,
              'network':validate_network_identity(network)}
    try:
        with operation_lock(wallet),PaymentJournal(wallet,create=True) as journal:
            previous_spent=[u.spent for u in wallet.utxos]
            def prepare():
                if not _sync_cache_matches(wallet):
                    raise CLIError('Wallet state changed in another session; synchronize before signing')
                return make_signed_package(wallet.create_and_sign_transfer(destination,amount,fee,
                    current_height=height),network)
            try:
                record=journal.prepare(request_id,policy,prepare)
            except BaseException:
                for u,prior in zip(wallet.utxos,previous_spent):u.spent=prior
                raise
            if record['status']=='confirmed':
                return {'accepted':True,'txid':record['txid'],'status':'confirmed','request_id':request_id}
            journal.mask_pending()
            # Exact signed bytes, business identity and reservation are durable
            # before either this marker or the first network write.
            journal.attempt(record)
            try:
                result=broadcast_signed_package(args,record['package'])
                if not isinstance(result,dict) or result.get('accepted') is not True or result.get('txid')!=record['txid']:
                    raise ValueError('Unmatched payment acknowledgement')
                persist_current_wallet_state(wallet)
                return {**result,'request_id':request_id}
            except Exception as error:
                raise BroadcastStatusUnknown('Payment '+request_id+' / '+record['txid']+
                    ' remains pending; retry this SAME saved request without signing again') from error
    except PaymentHeld as error:
        raise CLIError(str(error)) from error


def cmd_transfer(args):
    from wallet_payment_journal import operation_lock
    if args.offline:
        raise CLIError('Legacy --offline is disabled; use export-watch, prepare, sign and broadcast')
    wallet=load_wallet(args.wallet,args)
    with operation_lock(wallet):
        snapshot,network=scan_wallet(args,wallet)
        result=send_wallet_payment(args,wallet,args.to,amount_to_satk(args.amount),amount_to_satk(args.fee),
            int(snapshot['selected_height']),network,request_id=getattr(args,'request_id',None))
    print('Payment request: '+result['request_id'])
    print('Transaction: '+result['txid'])
    print('Status: '+result['status'])


def retry_wallet_payment(args,wallet,request_id,height,network):
    from wallet_payment_journal import operation_lock,PaymentJournal
    with operation_lock(wallet),PaymentJournal(wallet) as journal:
        record=journal.get(request_id)
        if record is None:raise CLIError('Unknown saved payment request ID')
        policy=record['policy']
        return send_wallet_payment(args,wallet,policy['destination'],policy['amount_satk'],policy['fee_satk'],
            height,network,request_id=request_id)


def cmd_backup_payments(args):
    from wallet_payment_journal import operation_lock,PaymentJournal
    wallet=load_wallet(args.wallet,args)
    with operation_lock(wallet),PaymentJournal(wallet) as journal:journal.backup(args.out)
    print('Consistent encrypted payment-journal backup created; retain it with the encrypted wallet backup.')


def cmd_retry_transfer(args):
    from wallet_payment_journal import operation_lock,PaymentJournal
    wallet=load_wallet(args.wallet,args)
    with operation_lock(wallet):
        with PaymentJournal(wallet) as journal:
            record=journal.get(args.request_id)
            if record is None:raise CLIError('Unknown saved payment request ID')
        snapshot,network=scan_wallet(args,wallet)
        policy=record['policy']
        result=send_wallet_payment(args,wallet,policy['destination'],policy['amount_satk'],policy['fee_satk'],
            snapshot['selected_height'],network,request_id=args.request_id)
    print(json.dumps(result,indent=2))




def cmd_migrate_encrypt(args):
    raw = read_json(args.wallet, "wallet file")
    if raw.get("format") == WALLET_FORMAT:
        raise CLIError("Wallet is already encrypted")
    wallet = StealthWallet.load_from_json(args.wallet)
    output = Path(args.out)
    write_private_json(output, wallet.export_encrypted(wallet_password(args, confirm=True)))
    print(f"Encrypted wallet written: {output} (original was not modified)")


def cmd_export_watch(args):
    wallet = load_wallet(args.wallet, args)
    payload = {
        "format": "btck-watch-wallet-v1",
        "name": wallet.name,
        "address": wallet.address,
        "spend_pub_hex": wallet.keypair.spend_pub_bytes.hex(),
        "view_priv_hex": f"{wallet.keypair.view_priv:064x}",
        "view_pub_hex": wallet.keypair.view_pub_bytes.hex(),
    }
    write_private_json(Path(args.out), payload)
    print(f"Watch-only wallet written: {args.out} (contains the private view key, never the spend key)")


def _load_watch_wallet(path: str) -> StealthWallet:
    raw = read_json(path, "watch-only wallet")
    if raw.get("format") != "btck-watch-wallet-v1":
        raise CLIError("Unsupported watch-only wallet format")
    try:
        keypair = StealthKeyPair(
            spend_priv_scalar=None,
            view_priv_scalar=int(raw["view_priv_hex"], 16),
            spend_pub_bytes=bytes.fromhex(raw["spend_pub_hex"]),
        )
        wallet = StealthWallet(keypair=keypair, name=raw.get("name", "watch-only"))
    except (KeyError, TypeError, ValueError) as exc:
        raise CLIError(f"Malformed watch-only wallet: {exc}") from exc
    if wallet.address != raw.get("address"):
        raise CLIError("Watch-only wallet address does not match its keys")
    return wallet


def _package_id(payload: dict) -> str:
    unsigned = {key: value for key, value in payload.items() if key != "package_id"}
    encoded = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def cmd_prepare(args):
    wallet = _load_watch_wallet(args.watch_wallet)
    snapshot, network = scan_wallet(args, wallet)
    amount_satk = amount_to_satk(args.amount)
    fee_satk = amount_to_satk(args.fee)
    needed = amount_satk + fee_satk
    selected = []
    selected_total = 0
    for utxo in wallet.utxos:
        if not wallet.is_utxo_spendable(utxo, int(snapshot["selected_height"])):
            continue
        selected.append({
            "txid": utxo.txid,
            "vout": utxo.vout,
            "amount_satk": utxo.amount_satk,
            "R_ephem_hex": utxo.R_ephem_hex,
            "P_onetime_hex": utxo.P_onetime_hex,
            "block_height": utxo.block_height,
            "is_coinbase": utxo.is_coinbase,
            "timelock_until_height": utxo.timelock_until_height,
            "kind": utxo.kind,
        })
        selected_total += utxo.amount_satk
        if selected_total >= needed:
            break
    if selected_total < needed:
        raise CLIError(f"Insufficient balance: have {selected_total} SatK, need {needed} SatK")
    package = {
        "format": "btck-unsigned-transfer-v1",
        "created_at": int(time.time()),
        "network": network,
        "selected_height": int(snapshot["selected_height"]),
        "sender_address": wallet.address,
        "recipient_address": args.to,
        "amount_satk": amount_satk,
        "fee_satk": fee_satk,
        "inputs": selected,
    }
    package["package_id"] = _package_id(package)
    write_private_json(Path(args.out), package)
    print(f"Unsigned transfer package written: {args.out}")
    print(f"Package ID: {package['package_id']}")


def cmd_sign(args):
    package = read_json(args.package, "unsigned transfer package")
    if package.get("format") != "btck-unsigned-transfer-v1" or package.get("package_id") != _package_id(package):
        raise CLIError("Unsigned transfer package format or digest is invalid")
    validate_network_identity(package.get("network"))
    print(f"Package ID: {package['package_id']}")
    print(f"Network: {package.get('network')}")
    print(f"Recipient: {package.get('recipient_address')}")
    print(f"Amount: {package.get('amount_satk')} SatK")
    print(f"Fee: {package.get('fee_satk')} SatK")
    print(f"Inputs: {len(package.get('inputs', []))}")
    if args.approve_package_id != package["package_id"]:
        raise CLIError("Review the package details, then pass its exact ID with --approve-package-id")
    wallet = load_wallet(args.wallet, args)
    if package.get("sender_address") != wallet.address:
        raise CLIError("Unsigned transfer package belongs to another wallet")
    inputs = []
    seen = set()
    for raw in package.get("inputs", []):
        outpoint = (str(raw["txid"]), int(raw["vout"]))
        if outpoint in seen:
            raise CLIError("Unsigned transfer package contains duplicate inputs")
        seen.add(outpoint)
        R = bytes.fromhex(raw["R_ephem_hex"])
        P = bytes.fromhex(raw["P_onetime_hex"])
        if not wallet.keypair.is_my_stealth_output(R, P):
            raise CLIError(f"Input {outpoint} does not belong to this wallet")
        inputs.append(UTXO(
            txid=outpoint[0], vout=outpoint[1], amount_satk=int(raw["amount_satk"]),
            R_ephem_hex=raw["R_ephem_hex"], P_onetime_hex=raw["P_onetime_hex"],
            block_height=int(raw.get("block_height", 0)),
            is_coinbase=bool(raw.get("is_coinbase", False)),
            timelock_until_height=int(raw.get("timelock_until_height", 0) or 0),
            kind=str(raw.get("kind", "standard")),
        ))
    if not inputs:
        raise CLIError("Unsigned transfer package has no inputs")
    amount_satk = int(package["amount_satk"])
    fee_satk = int(package["fee_satk"])
    if amount_satk <= 0 or fee_satk < 0:
        raise CLIError("Unsigned transfer amount or fee is invalid")
    wallet.utxos = inputs
    tx = wallet.create_and_sign_transfer(package["recipient_address"], amount_satk, fee_satk)
    if {(item.prev_txid, item.prev_vout) for item in tx.inputs} != seen:
        raise CLIError("Signer did not consume exactly the reviewed package inputs")
    signed = {
        "format": "btck-signed-transfer-v1",
        "package_id": package["package_id"],
        "network": package["network"],
        "transaction": transaction_to_dict(tx),
    }
    write_private_json(Path(args.out), signed)
    print(f"Signed transaction written without network access: {args.out}")
    print(f"Transaction ID: {tx.txid}")


def cmd_broadcast(args):
    payload = read_json(args.transaction, "signed transaction")
    if payload.get("format") != "btck-signed-transfer-v1":
        raise CLIError("Unbound raw transaction refused; broadcast a signed transfer package")
    validate_network_identity(payload.get("network", {}))
    tx = transaction_from_dict(payload["transaction"])
    payload = {**payload, "transaction": transaction_to_dict(tx)}
    result = broadcast_signed_package(args, payload)
    print(json.dumps(result, indent=2))


def cmd_status(args):
    result = rpc_call(args, "getTransaction", {"txid": args.txid})
    print(json.dumps(result, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(description="BTC-K node-backed wallet CLI")
    parser.add_argument("--version", action="version", version=f"BTC-K Wallet {WALLET_VERSION}")
    parser.add_argument("--node-url", action="append", help="Replaceable loopback/tunnel node; repeat for failover")
    parser.add_argument("--node-token-file", action="append", help="Private token file per node, in URL order")
    parser.add_argument("--node-network", choices=tuple(APPROVED_NETWORKS), default=None)
    parser.add_argument("--rpc-url", default=os.getenv("BTCK_RPC_URL", "http://127.0.0.1:16110/rpc"))
    parser.add_argument(
        "--broadcast-url",
        default=os.getenv("BTCK_BROADCAST_URL", DEFAULT_BROADCAST_URL),
        help="HTTPS endpoint accepting network-bound signed transaction packages",
    )
    parser.add_argument("--rpc-token", help="RPC bearer token (prefer BTCK_RPC_TOKEN environment variable)")
    parser.add_argument(
        "--sync-url",
        default=os.getenv("BTCK_SYNC_URL", DEFAULT_SYNC_URL),
        help="Public HTTPS endpoint used for secret-free incremental chain synchronization",
    )
    parser.add_argument("--sync-page-size", type=int, default=250)
    parser.add_argument(
        "--sync-workers", type=int, default=1,
        help="Local CPU processes used for privacy-preserving stealth-output scanning",
    )
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--password-file", help="Read wallet password from a permission-restricted file")
    parser.add_argument(
        "--allow-legacy-plaintext", action="store_true",
        help="Explicitly allow an old plaintext wallet (migration/emergency DEVNET use only)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    new = commands.add_parser("new", help="Create a recoverable encrypted wallet")
    new.add_argument("--name", default="my_wallet")
    new.add_argument("-o", "--output")
    new.add_argument("--words", type=int, choices=(12, 24), default=24)
    new.add_argument(
        "--skip-immediate-recovery-check", action="store_true",
        help="automation only; create without immediately re-entering the words",
    )
    new.set_defaults(func=cmd_new)

    restore = commands.add_parser("restore", help="Restore an encrypted wallet from BIP-39 words")
    restore.add_argument("--name", default="restored_wallet")
    restore.add_argument("-o", "--output", required=True)
    restore.add_argument("--account-index", type=int, default=0)
    restore.add_argument("--words", type=int, choices=(12, 24), default=24)
    restore.add_argument("--mnemonic-file", help="Read words from a mode-600 file instead of visible word-by-word input")
    restore.set_defaults(func=cmd_restore)

    verify = commands.add_parser("verify-recovery", help="Prove recovery words reproduce a wallet address")
    verify.add_argument("wallet")
    verify.add_argument("--mnemonic-file", help="Read words from a mode-600 file instead of visible word-by-word input")
    verify.set_defaults(func=cmd_verify_recovery)

    eco_output = commands.add_parser(
        "eco-output", help="Create a verified public (R_ephem, P_onetime) ecosystem output",
    )
    eco_output.add_argument("wallet")
    eco_output.add_argument("--out", required=True)
    eco_output.set_defaults(func=cmd_eco_output)

    init_wallets = commands.add_parser(
        "init-mainnet-wallets", help="Create independent personal, pool and ecosystem wallets",
    )
    init_wallets.add_argument("--output-dir", required=True)
    init_wallets.add_argument("--words", type=int, choices=(12, 24), default=24)
    init_wallets.add_argument(
        "--resume", action="store_true",
        help="verify existing partial wallet files and continue without overwriting",
    )
    init_wallets.add_argument(
        "--skip-immediate-recovery-check", action="store_true",
        help="automation only; create without immediately re-entering each phrase",
    )
    init_wallets.set_defaults(func=cmd_init_mainnet_wallets)

    info = commands.add_parser("info", help="Show wallet information")
    info.add_argument("wallet")
    info.add_argument("--show-private", action="store_true")
    info.add_argument("--i-understand-private-key-risk", dest="i_understand", action="store_true")
    info.set_defaults(func=cmd_info)

    balance = commands.add_parser("balance", help="Scan the node UTXO set locally")
    balance.add_argument("wallet")
    balance.add_argument("--unit", choices=("btck", "satk"), default="btck")
    balance.set_defaults(func=cmd_balance)

    transfer = commands.add_parser("transfer", help="Create, sign and submit a transfer")
    transfer.add_argument("wallet")
    transfer.add_argument("--request-id", help="Stable payment business ID; reuse to retry original signed bytes")
    transfer.add_argument("--to", required=True)
    transfer.add_argument("--amount", required=True, help="BTC-K decimal amount")
    transfer.add_argument("--fee", default="0.0001", help="BTC-K decimal fee")
    transfer.add_argument("--offline", action="store_true", help="Save without broadcasting")
    transfer.add_argument("--out")
    transfer.set_defaults(func=cmd_transfer)

    backup=commands.add_parser('backup-payments',help='Create a consistent encrypted payment-journal backup')
    backup.add_argument('wallet')
    backup.add_argument('--out',required=True)
    backup.set_defaults(func=cmd_backup_payments)

    retry=commands.add_parser('retry-transfer',help='Retry the saved original signed payment; never re-sign')
    retry.add_argument('wallet')
    retry.add_argument('--request-id',required=True)
    retry.set_defaults(func=cmd_retry_transfer)

    migrate = commands.add_parser("migrate-encrypt", help="Create an encrypted copy of a legacy plaintext wallet")
    migrate.add_argument("wallet")
    migrate.add_argument("--out", required=True)
    migrate.set_defaults(func=cmd_migrate_encrypt)

    watch = commands.add_parser("export-watch", help="Export a watch-only wallet for the online preparation host")
    watch.add_argument("wallet")
    watch.add_argument("--out", required=True)
    watch.set_defaults(func=cmd_export_watch)

    prepare = commands.add_parser("prepare", help="Online: prepare an unsigned transfer package")
    prepare.add_argument("watch_wallet")
    prepare.add_argument("--to", required=True)
    prepare.add_argument("--amount", required=True)
    prepare.add_argument("--fee", default="0.0001")
    prepare.add_argument("--out", required=True)
    prepare.set_defaults(func=cmd_prepare)

    sign = commands.add_parser("sign", help="Offline: verify and sign an unsigned transfer package")
    sign.add_argument("wallet")
    sign.add_argument("package")
    sign.add_argument("--out", required=True)
    sign.add_argument("--approve-package-id", required=True, help="Exact reviewed unsigned package ID")
    sign.set_defaults(func=cmd_sign)

    broadcast = commands.add_parser("broadcast", help="Submit an offline-signed transaction")
    broadcast.add_argument("transaction")
    broadcast.set_defaults(func=cmd_broadcast)

    status = commands.add_parser("status", help="Query mempool/confirmation status")
    status.add_argument("txid")
    status.set_defaults(func=cmd_status)
    return parser


def main():
    from wallet_payment_journal import PaymentHeld
    args = build_parser().parse_args()
    try:
        args.func(args)
    except (CLIError, ValueError, KeyError, OSError, PaymentHeld) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
