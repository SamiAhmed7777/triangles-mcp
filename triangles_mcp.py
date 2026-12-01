#!/usr/bin/env python3
"""Triangles MCP server — read-only chain + wallet tools over stdio.

Speaks the MCP wire protocol (JSON-RPC 2.0, newline-delimited, stdout is
protocol-only) with NO dependencies beyond the Python standard library, so the
whole surface is auditable in one file and runs anywhere a node does.

READ-ONLY BY DESIGN. There is no send, no staking toggle, no key material, no
admin verb. Every tool issues a whitelisted read against the node's JSON-RPC
and returns the answer as text content. A future write surface belongs in its
own server with its own caps and confirmations.

Configuration (environment):
  TRIANGLES_RPC_URL         chain RPC base   (default http://127.0.0.1:19112)
  TRIANGLES_RPC_USER        basic-auth user  (optional)
  TRIANGLES_RPC_PASSWORD    basic-auth pass  (optional)
  TRIANGLES_RPC_TOKEN_FILE  file holding a bearer token (optional; wins over
                            user/pass for the CHAIN rpc)
  TRIANGLES_WALLET_RPC_URL  wallet RPC base  (default = chain RPC)
  TRIANGLES_WALLET_RPC_TOKEN_FILE  bearer token file for the wallet RPC
  TRIANGLES_RPC_TIMEOUT     seconds per call (default 30)

Run:  python3 triangles_mcp.py          (stdio; what an MCP client spawns)
      python3 triangles_mcp.py --selftest   (no node needed)
"""

import json
import os
import sys
import urllib.error
import urllib.request
import base64

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_NAME = "triangles"
SERVER_VERSION = "1.0.0"

# Read-only methods the raw_rpc passthrough may call. Anything else is refused
# so a client cannot reach a state-changing verb through the generic door.
READ_ONLY_METHODS = {
    "getblockcount",
    "getbestblockhash",
    "getblockhash",
    "getblock",
    "getblockheader",
    "getdifficulty",
    "getconnectioncount",
    "getpeerinfo",
    "getnetworkinfo",
    "getinfo",
    "getsyncinfo",
    "getmempoolinfo",
    "getrawmempool",
    "getrawtransaction",
    "gettxout",
    "validateaddress",
    "getstakinginfo",
    "getwalletinfo",
    "getbalance",
    "listunspent",
    "listtransactions",
    "gettransaction",
    "getnetworkstability",
    "getseedlist",
    "uptime",
    "help",
}

TOOLS = [
    {
        "name": "chain_status",
        "description": (
            "One-call summary of the node: height, best block hash, difficulty, "
            "peer count, sync phase and (when the wallet RPC answers) staking "
            "state. Use this first."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_block_count",
        "description": "Current chain height (blocks) of the node.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_block_hash",
        "description": "The block hash at a given height.",
        "inputSchema": {
            "type": "object",
            "properties": {"height": {"type": "integer", "minimum": 0}},
            "required": ["height"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_block",
        "description": (
            "A block by hash (or by height when `height` is given). verbosity 1 "
            "(default) returns the decoded block, 2 the block with transactions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hash": {"type": "string"},
                "height": {"type": "integer", "minimum": 0},
                "verbosity": {"type": "integer", "minimum": 0, "maximum": 2},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_transaction",
        "description": "A transaction by id: getrawtransaction verbose, falling back to gettransaction when the wallet knows it.",
        "inputSchema": {
            "type": "object",
            "properties": {"txid": {"type": "string"}},
            "required": ["txid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "validate_address",
        "description": "Whether an address is valid on this chain (validateaddress).",
        "inputSchema": {
            "type": "object",
            "properties": {"address": {"type": "string"}},
            "required": ["address"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_staking_info",
        "description": "Staking state: enabled, weight, coins considered/mature, disabled reasons, tip height.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_peer_info",
        "description": "Live peers with transport flags (clearnet/tor/i2p), claimed heights and traffic counters.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_sync_info",
        "description": "Sync snapshot: syncing flag, phase, local height, the best height peers claim, and the measured gap.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_wallet_info",
        "description": "Wallet summary: balance, coverage height, partial flag, keypool, UTXO count.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_unspent",
        "description": "Unspent outputs the node's wallet can spend (listunspent).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "minconf": {"type": "integer", "minimum": 0},
                "maxconf": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_mempool_info",
        "description": "Mempool size and bytes.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "raw_rpc",
        "description": (
            "Read-only passthrough: call any whitelisted read method with JSON "
            "params. State-changing verbs are refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string"},
                "params": {"type": "array", "items": {}},
            },
            "required": ["method"],
            "additionalProperties": False,
        },
    },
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
    """kind: 'chain' | 'wallet'. Bearer token file wins over user/pass."""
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
    """One JSON-RPC call. Raises RpcError with a readable message."""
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
        # a node answers 4xx/5xx with a JSON-RPC error body — surface it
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
    """(value, error-string) — for composite tools that tolerate a missing lane."""
    try:
        return rpc(method, params, kind), None
    except RpcError as e:
        return None, str(e)


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------
def tool_chain_status(_args):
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


def tool_get_block_count(_args):
    return {"height": rpc("getblockcount")}


def tool_get_block_hash(args):
    h = args.get("height")
    if not isinstance(h, int) or isinstance(h, bool) or h < 0:
        raise RpcError("height must be a non-negative integer")
    return {"height": h, "hash": rpc("getblockhash", [h])}


def tool_get_block(args):
    verbosity = args.get("verbosity", 1)
    if verbosity not in (0, 1, 2):
        raise RpcError("verbosity must be 0, 1 or 2")
    target = args.get("hash")
    height = args.get("height")
    if target is None:
        if not isinstance(height, int) or isinstance(height, bool) or height < 0:
            raise RpcError("give either a block hash or a non-negative height")
        target = rpc("getblockhash", [height])
    elif not isinstance(target, str) or not target:
        raise RpcError("hash must be a non-empty string")
    return {"hash": target, "block": rpc("getblock", [target, verbosity])}


def tool_get_transaction(args):
    txid = args.get("txid")
    if not isinstance(txid, str) or not txid:
        raise RpcError("txid must be a non-empty string")
    val, err = _try("getrawtransaction", [txid, 1])
    if val is not None:
        return {"txid": txid, "source": "getrawtransaction", "transaction": val}
    val2, err2 = _try("gettransaction", [txid], kind="wallet")
    if val2 is not None:
        return {"txid": txid, "source": "gettransaction", "transaction": val2}
    raise RpcError("not found: %s (%s / %s)" % (txid, err, err2))


def tool_validate_address(args):
    a = args.get("address")
    if not isinstance(a, str) or not a:
        raise RpcError("address must be a non-empty string")
    return rpc("validateaddress", [a])


def tool_get_staking_info(_args):
    return rpc("getstakinginfo", kind="wallet")


def tool_get_peer_info(_args):
    return rpc("getpeerinfo")


def tool_get_sync_info(_args):
    return rpc("getsyncinfo")


def tool_get_wallet_info(_args):
    return rpc("getwalletinfo", kind="wallet")


def tool_list_unspent(args):
    params = []
    if "minconf" in args or "maxconf" in args:
        params = [args.get("minconf", 0), args.get("maxconf", 9999999)]
    return {"unspent": rpc("listunspent", params, kind="wallet")}


def tool_get_mempool_info(_args):
    return rpc("getmempoolinfo")


def tool_raw_rpc(args):
    method = args.get("method")
    if not isinstance(method, str) or not method:
        raise RpcError("method must be a non-empty string")
    if method not in READ_ONLY_METHODS:
        raise RpcError(
            "refused: %r is not in the read-only whitelist (%d methods). "
            "This server never calls a state-changing verb." % (method, len(READ_ONLY_METHODS))
        )
    params = args.get("params") or []
    if not isinstance(params, list):
        raise RpcError("params must be a JSON array")
    return {"method": method, "result": rpc(method, params)}


HANDLERS = {
    "chain_status": tool_chain_status,
    "get_block_count": tool_get_block_count,
    "get_block_hash": tool_get_block_hash,
    "get_block": tool_get_block,
    "get_transaction": tool_get_transaction,
    "validate_address": tool_validate_address,
    "get_staking_info": tool_get_staking_info,
    "get_peer_info": tool_get_peer_info,
    "get_sync_info": tool_get_sync_info,
    "get_wallet_info": tool_get_wallet_info,
    "list_unspent": tool_list_unspent,
    "get_mempool_info": tool_get_mempool_info,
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
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, indent=1, sort_keys=False)
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def handle(msg):
    """One JSON-RPC message in, one response dict (or None for notifications)."""
    if not isinstance(msg, dict):
        return _error(None, -32600, "invalid request")
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # notifications carry no id and get NO response
    if msg_id is None:
        return None

    if method == "initialize":
        want = params.get("protocolVersion") if isinstance(params, dict) else None
        version = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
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
        # advertised as unsupported, answered politely for older clients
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
        if isinstance(msg, list):  # batch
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
    """No node needed: protocol shapes, tool schemas, whitelist refusal."""
    assert handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18"}})["result"]["protocolVersion"] == "2025-06-18"
    assert handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "nope"}})["result"]["protocolVersion"] in PROTOCOL_VERSIONS
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None, "notifications get no response"
    tools = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == set(HANDLERS), "every advertised tool has a handler: %s" % (names ^ set(HANDLERS))
    for t in tools:
        assert t["inputSchema"]["type"] == "object", t["name"]
    # a write verb is refused through the generic door
    r = handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "raw_rpc", "arguments": {"method": "sendtoaddress"}}})["result"]
    assert r["isError"] and "refused" in r["content"][0]["text"], r
    # an unknown tool is a RESULT, not a protocol error
    r = handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "nope", "arguments": {}}})["result"]
    assert r["isError"], r
    # bad argument types are refused before any RPC leaves the process
    r = handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "get_block_hash", "arguments": {"height": "12"}}})["result"]
    assert r["isError"] and "height" in r["content"][0]["text"], r
    # content shape: text only
    r = handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "get_block_count", "arguments": {}}})["result"]
    assert r["content"][0]["type"] == "text", r
    print("SELFTEST OK: %d tools, protocol + refusal shapes verified" % len(tools))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        serve()
