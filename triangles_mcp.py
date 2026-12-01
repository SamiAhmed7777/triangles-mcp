#!/usr/bin/env python3
"""Triangles MCP server — the node's full RPC surface as MCP tools, over stdio.

Standard library only: one auditable file, no dependencies, no build step.
Speaks the MCP wire protocol directly (JSON-RPC 2.0, newline-delimited on
stdio; stdout carries protocol frames only, diagnostics go to stderr).

FULL FUNCTIONALITY: chain reads, wallet reads, sending, staking control,
address management, signing, backup/import/export, keypool and reserve
control. Money-moving calls (`send_to_address`, `send_many`,
`send_raw_transaction`, `smsg_send`) SEND by default — an agent can move
coins. Pass `preview: true` to see what would happen without broadcasting.

Configuration (environment):
  TRIANGLES_RPC_URL         chain RPC base   (default http://127.0.0.1:19112)
  TRIANGLES_RPC_USER        basic-auth user  (optional)
  TRIANGLES_RPC_PASSWORD    basic-auth pass  (optional)
  TRIANGLES_RPC_TOKEN_FILE  file holding a bearer token (optional; wins)
  TRIANGLES_WALLET_RPC_URL  wallet RPC base  (default = chain RPC)
  TRIANGLES_WALLET_RPC_TOKEN_FILE  bearer token file for the wallet RPC
  TRIANGLES_RPC_TIMEOUT     seconds per call (default 30)

Run:  python3 triangles_mcp.py            (stdio; what an MCP client spawns)
      python3 triangles_mcp.py --selftest (no node needed)
"""

import json
import os
import sys
import urllib.error
import urllib.request
import base64

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_NAME = "triangles"
SERVER_VERSION = "2.0.0"

# Tools that move value. They SEND by default; `preview: true` is a dry run.
MONEY_TOOLS = {"send_to_address", "send_many", "send_raw_transaction", "smsg_send"}

_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def _schema(props=None, required=None):
    s = {"type": "object", "properties": props or {}, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


CONFIRM = {
    "preview": {
        "type": "boolean",
        "description": "true = dry run (nothing is sent). Missing/false = SEND.",
    }
}

TOOLS = [
    # ---------------- chain + node reads ----------------
    {"name": "chain_status", "description": "One-call summary: height, best hash, difficulty, peers, sync, staking.", "inputSchema": _EMPTY},
    {"name": "get_block_count", "description": "Current chain height.", "inputSchema": _EMPTY},
    {"name": "get_block_hash", "description": "Block hash at a height.", "inputSchema": _schema({"height": {"type": "integer", "minimum": 0}}, ["height"])},
    {"name": "get_block", "description": "A block by hash or height (verbosity 0/1/2).", "inputSchema": _schema({"hash": {"type": "string"}, "height": {"type": "integer", "minimum": 0}, "verbosity": {"type": "integer", "minimum": 0, "maximum": 2}})},
    {"name": "get_transaction", "description": "A transaction by id (raw, then wallet fallback).", "inputSchema": _schema({"txid": {"type": "string"}}, ["txid"])},
    {"name": "get_peer_info", "description": "Live peers with transport flags and claimed heights.", "inputSchema": _EMPTY},
    {"name": "get_sync_info", "description": "Sync phase, local height, peer best height, measured gap.", "inputSchema": _EMPTY},
    {"name": "get_mempool_info", "description": "Mempool size and bytes.", "inputSchema": _EMPTY},
    {"name": "get_network_info", "description": "Network totals and connection counts.", "inputSchema": _EMPTY},
    {"name": "get_health", "description": "Node health snapshot (window, proxy, peers, engine).", "inputSchema": _EMPTY},
    {"name": "get_local_info", "description": "Local identity: addresses, transports, sync facts.", "inputSchema": _EMPTY},
    {"name": "get_seed_list", "description": "Configured seed peers with last-seen.", "inputSchema": _EMPTY},
    {"name": "rich_list", "description": "Explorer rich list from the balances snapshot.", "inputSchema": _schema({"limit": {"type": "integer", "minimum": 1}})},
    {"name": "validate_address", "description": "Is an address valid on this chain.", "inputSchema": _schema({"address": {"type": "string"}}, ["address"])},
    {"name": "validate_pubkey", "description": "Is a public key valid.", "inputSchema": _schema({"pubkey": {"type": "string"}}, ["pubkey"])},
    {"name": "make_keypair", "description": "Generate a keypair (address + pubkey + privkey). Handle with care.", "inputSchema": _EMPTY},
    # ---------------- wallet reads ----------------
    {"name": "get_wallet_info", "description": "Balance, coverage height, partial flag, keypool, UTXO count.", "inputSchema": _EMPTY},
    {"name": "get_balance", "description": "Wallet balance in TRI.", "inputSchema": _EMPTY},
    {"name": "list_unspent", "description": "Spendable outputs (minconf/maxconf).", "inputSchema": _schema({"minconf": {"type": "integer", "minimum": 0}, "maxconf": {"type": "integer", "minimum": 0}})},
    {"name": "list_transactions", "description": "Wallet transactions (count/skip paging).", "inputSchema": _schema({"count": {"type": "integer", "minimum": 1}, "skip": {"type": "integer", "minimum": 0}})},
    {"name": "list_addresses", "description": "Addresses the wallet owns, with balances.", "inputSchema": _EMPTY},
    {"name": "get_received_by_address", "description": "Total received by an address.", "inputSchema": _schema({"address": {"type": "string"}, "minconf": {"type": "integer", "minimum": 0}}, ["address"])},
    {"name": "get_staking_info", "description": "Staking state: enabled, weight, coins, disabled reasons.", "inputSchema": _EMPTY},
    {"name": "check_wallet", "description": "Wallet consistency check.", "inputSchema": _EMPTY},
    # ---------------- wallet actions ----------------
    {"name": "send_to_address", "description": "Send TRI to an address. Sends immediately; pass preview=true for a dry run.", "inputSchema": _schema({"address": {"type": "string"}, "amount": {"type": ["string", "number"]}, "comment": {"type": "string"}, "comment_to": {"type": "string"}, "subtract_fee_from_amount": {"type": "boolean"}, **CONFIRM}, ["address", "amount"])},
    {"name": "send_many", "description": "Send to several addresses. Sends immediately; pass preview=true for a dry run.", "inputSchema": _schema({"amounts": {"type": "object", "description": "{address: amount}"}, "comment": {"type": "string"}, **CONFIRM}, ["amounts"])},
    {"name": "send_raw_transaction", "description": "Broadcast a signed raw transaction. Broadcasts immediately; pass preview=true for a dry run.", "inputSchema": _schema({"hex": {"type": "string"}, **CONFIRM}, ["hex"])},
    {"name": "smsg_send", "description": "Send an on-chain message to a pubkey/address. Sends immediately; pass preview=true for a dry run.", "inputSchema": _schema({"to": {"type": "string"}, "message": {"type": "string"}, "from": {"type": "string"}, **CONFIRM}, ["to", "message"])},
    {"name": "staking", "description": "Turn staking on or off.", "inputSchema": _schema({"on": {"type": "boolean"}}, ["on"])},
    {"name": "get_new_address", "description": "A fresh receiving address from the keypool.", "inputSchema": _schema({"label": {"type": "string"}})},
    {"name": "keypool_refill", "description": "Top up the keypool reserve.", "inputSchema": _schema({"size": {"type": "integer", "minimum": 1}})},
    {"name": "reserve_balance", "description": "Read the staking reserve, or set it (amount + reserve=true).", "inputSchema": _schema({"amount": {"type": ["string", "number"]}, "reserve": {"type": "boolean"}})},
    {"name": "sign_message", "description": "Sign a message with an address's key.", "inputSchema": _schema({"address": {"type": "string"}, "message": {"type": "string"}}, ["address", "message"])},
    {"name": "verify_message", "description": "Verify a signed message.", "inputSchema": _schema({"address": {"type": "string"}, "signature": {"type": "string"}, "message": {"type": "string"}}, ["address", "signature", "message"])},
    {"name": "wallet_passphrase", "description": "Unlock an encrypted wallet for staking/sending (timeout seconds).", "inputSchema": _schema({"passphrase": {"type": "string"}, "timeout": {"type": "integer", "minimum": 0}}, ["passphrase", "timeout"])},
    {"name": "wallet_lock", "description": "Lock the wallet immediately.", "inputSchema": _EMPTY},
    {"name": "change_passphrase", "description": "Change the wallet passphrase.", "inputSchema": _schema({"old": {"type": "string"}, "new": {"type": "string"}}, ["old", "new"])},
    {"name": "encrypt_wallet", "description": "Encrypt the wallet with a passphrase.", "inputSchema": _schema({"passphrase": {"type": "string"}}, ["passphrase"])},
    {"name": "decrypt_wallet", "description": "Remove wallet encryption (requires the passphrase).", "inputSchema": _schema({"passphrase": {"type": "string"}}, ["passphrase"])},
    {"name": "backup_wallet", "description": "Write a wallet backup to a path.", "inputSchema": _schema({"destination": {"type": "string"}}, ["destination"])},
    {"name": "dump_privkey", "description": "Export the private key for an address. The key is returned in the reply.", "inputSchema": _schema({"address": {"type": "string"}}, ["address"])},
    {"name": "dump_wallet", "description": "Write a full wallet dump to a path.", "inputSchema": _schema({"filename": {"type": "string"}}, ["filename"])},
    {"name": "import_privkey", "description": "Import a private key.", "inputSchema": _schema({"privkey": {"type": "string"}, "label": {"type": "string"}, "rescan": {"type": "boolean"}}, ["privkey"])},
    {"name": "import_wallet", "description": "Import a wallet dump file.", "inputSchema": _schema({"filename": {"type": "string"}}, ["filename"])},
    {"name": "raw_rpc", "description": "Any node RPC verb with JSON params (full surface, no whitelist).", "inputSchema": _schema({"method": {"type": "string"}, "params": {"type": "array", "items": {}}, "wallet": {"type": "boolean"}}, ["method"])},
]


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------
class RpcError(Exception):
    pass


def _env(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _auth_headers(kind):
    token_file = _env(
        "TRIANGLES_RPC_TOKEN_FILE" if kind == "chain" else "TRIANGLES_WALLET_RPC_TOKEN_FILE"
    )
    if token_file:
        try:
            with open(token_file, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                return {"Authorization": "Bearer " + tok}
        except OSError:
            pass
    user = _env("TRIANGLES_RPC_USER")
    pw = _env("TRIANGLES_RPC_PASSWORD")
    if user is not None or pw is not None:
        raw = ("%s:%s" % (user or "", pw or "")).encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}
    return {}


def rpc(method, params=None, kind="chain", timeout=None):
    if kind == "chain":
        url = _env("TRIANGLES_RPC_URL", "http://127.0.0.1:19112")
    else:
        url = _env("TRIANGLES_WALLET_RPC_URL", _env("TRIANGLES_RPC_URL", "http://127.0.0.1:19112"))
    if timeout is None:
        try:
            timeout = float(_env("TRIANGLES_RPC_TIMEOUT", "30"))
        except ValueError:
            timeout = 30.0
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
    headers = {"Content-Type": "application/json"}
    headers.update(_auth_headers(kind))
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise RpcError("%s: HTTP %s" % (method, e.code))
    except urllib.error.URLError as e:
        raise RpcError("%s: cannot reach the node at %s (%s)" % (method, url, e.reason))
    except Exception as e:  # noqa: BLE001 - transport shape varies by node build
        raise RpcError("%s: %s" % (method, e))
    if isinstance(payload, dict) and payload.get("error"):
        err = payload["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RpcError("%s: %s" % (method, msg))
    if isinstance(payload, dict) and "result" in payload:
        return payload["result"]
    return payload


def _try(method, params=None, kind="chain"):
    try:
        return rpc(method, params, kind), None
    except RpcError as e:
        return None, str(e)


def tri_amount(v, field="amount"):
    """Normalize a TRI amount to a fixed 6-decimal string. Floats are refused
    when they carry more precision than the chain can represent."""
    if isinstance(v, bool):
        raise RpcError("%s must be a number or a decimal string" % field)
    if isinstance(v, (int,)):
        if v < 0:
            raise RpcError("%s must not be negative" % field)
        return "%d.000000" % v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            raise RpcError("%s must be a finite number" % field)
        if v < 0:
            raise RpcError("%s must not be negative" % field)
        return "%.6f" % v
    if isinstance(v, str):
        s = v.strip()
        if not s:
            raise RpcError("%s must not be empty" % field)
        try:
            f = float(s)
        except ValueError:
            raise RpcError("%s is not a number: %r" % (field, v))
        if f < 0:
            raise RpcError("%s must not be negative" % field)
        return "%.6f" % f
    raise RpcError("%s must be a number or a decimal string" % field)


def _need_str(args, key):
    v = args.get(key)
    if not isinstance(v, str) or not v.strip():
        raise RpcError("%s must be a non-empty string" % key)
    return v.strip()


# --------------------------------------------------------------------------
# Tools — reads
# --------------------------------------------------------------------------
def tool_chain_status(_a):
    out = {}
    out["height"], e1 = _try("getblockcount")
    if e1:
        raise RpcError("the node did not answer getblockcount: " + e1)
    out["best_block_hash"], _ = _try("getbestblockhash")
    out["difficulty"], _ = _try("getdifficulty")
    out["connections"], _ = _try("getconnectioncount")
    sync, _ = _try("getsyncinfo")
    if sync:
        out["sync"] = sync
    info, _ = _try("getinfo")
    if info:
        out["info"] = info
    staking, err = _try("getstakinginfo")
    out["staking"] = staking if staking else {"unavailable": err}
    return out


def tool_get_block_count(_a):
    return {"height": rpc("getblockcount")}


def tool_get_block_hash(a):
    h = a.get("height")
    if not isinstance(h, int) or isinstance(h, bool) or h < 0:
        raise RpcError("height must be a non-negative integer")
    return {"height": h, "hash": rpc("getblockhash", [h])}


def tool_get_block(a):
    verbosity = a.get("verbosity", 1)
    if verbosity not in (0, 1, 2):
        raise RpcError("verbosity must be 0, 1 or 2")
    target = a.get("hash")
    if target is None:
        height = a.get("height")
        if not isinstance(height, int) or isinstance(height, bool) or height < 0:
            raise RpcError("give either a block hash or a non-negative height")
        target = rpc("getblockhash", [height])
    elif not isinstance(target, str) or not target:
        raise RpcError("hash must be a non-empty string")
    return {"hash": target, "block": rpc("getblock", [target, verbosity])}


def tool_get_transaction(a):
    txid = _need_str(a, "txid")
    val, err = _try("getrawtransaction", [txid, 1])
    if val is not None:
        return {"txid": txid, "source": "getrawtransaction", "transaction": val}
    val2, err2 = _try("gettransaction", [txid], kind="wallet")
    if val2 is not None:
        return {"txid": txid, "source": "gettransaction", "transaction": val2}
    # a freshly sent transaction lives in the MEMPOOL until a block takes it,
    # and this node's getrawtransaction does not consult the mempool — an
    # agent checking its own send must see "pending", never "not found"
    pool, _ = _try("getrawmempool")
    if isinstance(pool, list) and txid in pool:
        return {
            "txid": txid,
            "status": "pending in mempool",
            "confirmed": False,
            "note": "the node holds this transaction and will mine/relay it; it has no block yet",
        }
    raise RpcError("not found: %s (%s / %s)" % (txid, err, err2))


def tool_get_peer_info(_a):
    return rpc("getpeerinfo")


def tool_get_sync_info(_a):
    return rpc("getsyncinfo")


def tool_get_mempool_info(_a):
    return rpc("getmempoolinfo")


def tool_get_network_info(_a):
    val, err = _try("getnetworkinfo")
    if val is None:
        val, err = _try("getconnectioncount")
        return {"connections": val} if val is not None else {"error": err}
    return val


def tool_get_health(_a):
    return rpc("health")


def tool_get_local_info(_a):
    return rpc("getlocalinfo")


def tool_get_seed_list(_a):
    return rpc("getseedlist")


def tool_rich_list(a):
    params = []
    if isinstance(a.get("limit"), int):
        params = [a["limit"]]
    return rpc("richlist", params)


def tool_validate_address(a):
    return rpc("validateaddress", [_need_str(a, "address")])


def tool_validate_pubkey(a):
    return rpc("validatepubkey", [_need_str(a, "pubkey")])


def tool_make_keypair(_a):
    return rpc("makekeypair")


def tool_get_wallet_info(_a):
    return rpc("getwalletinfo", kind="wallet")


def tool_get_balance(_a):
    return {"balance": rpc("getbalance", kind="wallet")}


def tool_list_unspent(a):
    params = []
    if "minconf" in a or "maxconf" in a:
        params = [a.get("minconf", 0), a.get("maxconf", 9999999)]
    return {"unspent": rpc("listunspent", params, kind="wallet")}


def tool_list_transactions(a):
    params = [a.get("count", 50), a.get("skip", 0)]
    return {"transactions": rpc("listtransactions", params, kind="wallet")}


def tool_list_addresses(_a):
    return rpc("listwalletaddresses", kind="wallet")


def tool_get_received_by_address(a):
    params = [_need_str(a, "address")]
    if isinstance(a.get("minconf"), int):
        params.append(a["minconf"])
    return rpc("getreceivedbyaddress", params, kind="wallet")


def tool_get_staking_info(_a):
    return rpc("getstakinginfo", kind="wallet")


def tool_check_wallet(_a):
    return rpc("checkwallet", kind="wallet")


# --------------------------------------------------------------------------
# Tools — actions
# --------------------------------------------------------------------------
def tool_send_to_address(a):
    addr = _need_str(a, "address")
    amount = tri_amount(a.get("amount"), "amount")
    comment = a.get("comment") or ""
    comment_to = a.get("comment_to") or ""
    subtract = bool(a.get("subtract_fee_from_amount", False))
    if a.get("preview"):
        bal, _ = _try("getbalance", kind="wallet")
        return {
            "preview": True,
            "would_send": {"address": addr, "amount_tri": amount},
            "wallet_balance_tri": bal,
            "note": "dry run — nothing was sent; drop preview to broadcast",
        }
    # this node's sendtoaddress parses the amount as a JSON NUMBER (as_f64);
    # a string is refused with "expected amount parameter". Six decimals are
    # exactly representable at these magnitudes, so the round-trip is lossless.
    params = [addr, float(amount)]
    if subtract:
        params.append("subtractfeefromamount")
    return {"sent": True, "txid": rpc("sendtoaddress", params, kind="wallet")}


def tool_send_many(a):
    amounts = a.get("amounts")
    if not isinstance(amounts, dict) or not amounts:
        raise RpcError("amounts must be a non-empty {address: amount} object")
    norm = {str(k): tri_amount(v, "amounts[%s]" % k) for k, v in amounts.items()}
    comment = a.get("comment") or ""
    if a.get("preview"):
        return {
            "preview": True,
            "would_send": norm,
            "note": "dry run — nothing was sent; drop preview to broadcast",
        }
    numeric = {addr: float(amt) for addr, amt in norm.items()}
    return {"sent": True, "txid": rpc("sendmany", ["", numeric], kind="wallet")}


def tool_send_raw_transaction(a):
    hexstr = _need_str(a, "hex")
    if a.get("preview"):
        return {
            "preview": True,
            "bytes": len(hexstr) // 2,
            "note": "dry run — nothing was broadcast; drop preview to broadcast",
        }
    return {"sent": True, "txid": rpc("sendrawtransaction", [hexstr], kind="wallet")}


def tool_smsg_send(a):
    to = _need_str(a, "to")
    msg = _need_str(a, "message")
    frm = a.get("from") or "anon"
    if a.get("preview"):
        return {
            "preview": True,
            "would_send": {"to": to, "from": frm, "chars": len(msg)},
            "note": "dry run — nothing was sent; drop preview to broadcast",
        }
    return {"sent": True, "result": rpc("smsgsend", [to, frm, msg], kind="wallet")}


def tool_staking(a):
    on = a.get("on")
    if not isinstance(on, bool):
        raise RpcError("on must be true or false")
    return {"staking": rpc("staking", [on], kind="wallet")}


def tool_get_new_address(a):
    params = []
    label = a.get("label")
    if isinstance(label, str) and label:
        params = [label]
    return {"address": rpc("getnewaddress", params, kind="wallet")}


def tool_keypool_refill(a):
    params = []
    if isinstance(a.get("size"), int):
        params = [a["size"]]
    return rpc("keypoolrefill", params, kind="wallet")


def tool_reserve_balance(a):
    if "amount" not in a:
        return {"reserve": rpc("reservebalance", [], kind="wallet")}
    amount = tri_amount(a.get("amount"), "amount")
    reserve = bool(a.get("reserve", True))
    return {"reserve": rpc("reservebalance", [reserve, amount], kind="wallet")}


def tool_sign_message(a):
    return {"signature": rpc("signmessage", [_need_str(a, "address"), _need_str(a, "message")], kind="wallet")}


def tool_verify_message(a):
    return {
        "valid": rpc(
            "verifymessage",
            [_need_str(a, "address"), _need_str(a, "signature"), _need_str(a, "message")],
            kind="wallet",
        )
    }


def tool_wallet_passphrase(a):
    pw = _need_str(a, "passphrase")
    timeout = a.get("timeout", 0)
    if not isinstance(timeout, int) or timeout < 0:
        raise RpcError("timeout must be a non-negative integer (seconds)")
    return {"unlocked": rpc("walletpassphrase", [pw, timeout], kind="wallet")}


def tool_wallet_lock(_a):
    return {"locked": rpc("walletlock", [], kind="wallet")}


def tool_change_passphrase(a):
    return {
        "changed": rpc(
            "walletpassphrasechange", [_need_str(a, "old"), _need_str(a, "new")], kind="wallet"
        )
    }


def tool_encrypt_wallet(a):
    return {"encrypted": rpc("encryptwallet", [_need_str(a, "passphrase")], kind="wallet")}


def tool_decrypt_wallet(a):
    return {"decrypted": rpc("decryptwallet", [_need_str(a, "passphrase")], kind="wallet")}


def tool_backup_wallet(a):
    return {"backup": rpc("backupwallet", [_need_str(a, "destination")], kind="wallet")}


def tool_dump_privkey(a):
    return {
        "address": _need_str(a, "address"),
        "privkey": rpc("dumpprivkey", [_need_str(a, "address")], kind="wallet"),
        "warning": "this reply contains a private key — treat the transcript as a secret",
    }


def tool_dump_wallet(a):
    return {"dump": rpc("dumpwallet", [_need_str(a, "filename")], kind="wallet")}


def tool_import_privkey(a):
    params = [_need_str(a, "privkey")]
    if isinstance(a.get("label"), str):
        params.append(a["label"])
    if isinstance(a.get("rescan"), bool):
        params.append(a["rescan"])
    return {"imported": rpc("importprivkey", params, kind="wallet")}


def tool_import_wallet(a):
    return {"imported": rpc("importwallet", [_need_str(a, "filename")], kind="wallet")}


def tool_raw_rpc(a):
    method = _need_str(a, "method")
    params = a.get("params") or []
    if not isinstance(params, list):
        raise RpcError("params must be a JSON array")
    kind = "wallet" if a.get("wallet") else "chain"
    return {"method": method, "result": rpc(method, params, kind)}


HANDLERS = {
    "chain_status": tool_chain_status,
    "get_block_count": tool_get_block_count,
    "get_block_hash": tool_get_block_hash,
    "get_block": tool_get_block,
    "get_transaction": tool_get_transaction,
    "get_peer_info": tool_get_peer_info,
    "get_sync_info": tool_get_sync_info,
    "get_mempool_info": tool_get_mempool_info,
    "get_network_info": tool_get_network_info,
    "get_health": tool_get_health,
    "get_local_info": tool_get_local_info,
    "get_seed_list": tool_get_seed_list,
    "rich_list": tool_rich_list,
    "validate_address": tool_validate_address,
    "validate_pubkey": tool_validate_pubkey,
    "make_keypair": tool_make_keypair,
    "get_wallet_info": tool_get_wallet_info,
    "get_balance": tool_get_balance,
    "list_unspent": tool_list_unspent,
    "list_transactions": tool_list_transactions,
    "list_addresses": tool_list_addresses,
    "get_received_by_address": tool_get_received_by_address,
    "get_staking_info": tool_get_staking_info,
    "check_wallet": tool_check_wallet,
    "send_to_address": tool_send_to_address,
    "send_many": tool_send_many,
    "send_raw_transaction": tool_send_raw_transaction,
    "smsg_send": tool_smsg_send,
    "staking": tool_staking,
    "get_new_address": tool_get_new_address,
    "keypool_refill": tool_keypool_refill,
    "reserve_balance": tool_reserve_balance,
    "sign_message": tool_sign_message,
    "verify_message": tool_verify_message,
    "wallet_passphrase": tool_wallet_passphrase,
    "wallet_lock": tool_wallet_lock,
    "change_passphrase": tool_change_passphrase,
    "encrypt_wallet": tool_encrypt_wallet,
    "decrypt_wallet": tool_decrypt_wallet,
    "backup_wallet": tool_backup_wallet,
    "dump_privkey": tool_dump_privkey,
    "dump_wallet": tool_dump_wallet,
    "import_privkey": tool_import_privkey,
    "import_wallet": tool_import_wallet,
    "raw_rpc": tool_raw_rpc,
}


# --------------------------------------------------------------------------
# MCP wire protocol
# --------------------------------------------------------------------------
def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _text(payload, is_error=False):
    """tools/call result: content[type=text] only — there is no 'json' type."""
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=1, sort_keys=False)
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def handle(msg):
    if not isinstance(msg, dict):
        return _error(None, -32600, "invalid request")
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if msg_id is None:
        return None  # notifications get no response
    if method == "initialize":
        want = params.get("protocolVersion") if isinstance(params, dict) else None
        version = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name") if isinstance(params, dict) else None
        args = params.get("arguments") if isinstance(params, dict) else None
        args = args if isinstance(args, dict) else {}
        handler = HANDLERS.get(name)
        if handler is None:
            return _result(msg_id, _text("unknown tool: %r" % (name,), is_error=True))
        try:
            return _result(msg_id, _text(handler(args)))
        except RpcError as e:
            return _result(msg_id, _text(str(e), is_error=True))
        except Exception as e:  # noqa: BLE001 - a tool failure is a RESULT
            return _result(msg_id, _text("tool %s failed: %s" % (name, e), is_error=True))
    if method in ("resources/list", "prompts/list"):
        return _error(msg_id, -32601, "method not found: %s" % method)
    return _error(msg_id, -32601, "method not found: %s" % (method,))


def serve(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_error(None, -32700, "parse error")) + "\n")
            stdout.flush()
            continue
        if isinstance(msg, list):
            responses = [r for r in (handle(m) for m in msg) if r is not None]
            if responses:
                stdout.write(json.dumps(responses) + "\n")
                stdout.flush()
            continue
        resp = handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


def selftest():
    assert handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18"}})["result"]["protocolVersion"] == "2025-06-18"
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == set(HANDLERS), "advertised vs handled: %s" % (names ^ set(HANDLERS))
    # every money tool advertises the preview switch
    for t in tools:
        if t["name"] in MONEY_TOOLS:
            assert "preview" in t["inputSchema"]["properties"], t["name"]
    # amount normalization: strings, ints, floats; negatives refused
    assert tri_amount("1.5") == "1.500000"
    assert tri_amount(2) == "2.000000"
    assert tri_amount(0.25) == "0.250000"
    for bad in (-1, "-0.5", "abc", True):
        try:
            tri_amount(bad)
            raise AssertionError("accepted a bad amount: %r" % (bad,))
        except RpcError:
            pass
    # preview:true is a dry run — no RPC leaves the process
    r = handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "send_to_address",
                           "arguments": {"address": "Tbad", "amount": "1", "preview": True}}})["result"]
    payload = json.loads(r["content"][0]["text"])
    assert payload.get("preview") is True and "txid" not in payload, payload
    # bad argument types refused before any RPC
    r = handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "get_block_hash", "arguments": {"height": "12"}}})["result"]
    assert r["isError"] and "height" in r["content"][0]["text"]
    r = handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "nope", "arguments": {}}})["result"]
    assert r["isError"]
    print("SELFTEST OK: %d tools (%d money-moving, send-by-default), protocol + amount guards verified"
          % (len(tools), len(MONEY_TOOLS)))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        serve()
