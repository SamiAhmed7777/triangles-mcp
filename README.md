# Triangles MCP server

**Full-functionality** MCP (Model Context Protocol) server for a Triangles node:
chain reads, wallet reads, **sending**, **staking control**, address management,
signing, backup/import/export and reserve control — all as MCP tools over stdio.

- **Standard library only** — one Python file, no dependencies, no build step.
- **45 tools** covering the node's whole RPC surface, plus `raw_rpc` for
  anything not wrapped.
- **Money-moving calls SEND by default**: `send_to_address`, `send_many`,
  `send_raw_transaction` and `smsg_send` broadcast immediately, so an agent can
  move coins. Pass `preview: true` for a dry run that sends nothing.

## Tools

**Chain / node (16):** `chain_status`, `get_block_count`, `get_block_hash`,
`get_block`, `get_transaction`, `get_peer_info`, `get_sync_info`,
`get_mempool_info`, `get_network_info`, `get_health`, `get_local_info`,
`get_seed_list`, `rich_list`, `validate_address`, `validate_pubkey`,
`make_keypair`

**Wallet reads (10):** `get_wallet_info`, `get_balance`, `list_unspent`,
`list_transactions`, `list_addresses`, `get_received_by_address`,
`get_staking_info`, `check_wallet`, `get_transaction`, `chain_status`

**Actions (19):** `send_to_address`, `send_many`, `send_raw_transaction`,
`smsg_send`, `staking` (on/off), `get_new_address`, `keypool_refill`,
`reserve_balance`, `sign_message`, `verify_message`, `wallet_passphrase`,
`wallet_lock`, `change_passphrase`, `encrypt_wallet`, `decrypt_wallet`,
`backup_wallet`, `dump_privkey`, `dump_wallet`, `import_privkey`,
`import_wallet`, `raw_rpc`

## Configure

```bash
TRIANGLES_RPC_URL=http://127.0.0.1:19112          # chain RPC
TRIANGLES_RPC_USER=...                             # basic auth (optional)
TRIANGLES_RPC_PASSWORD=...                         # basic auth (optional)
TRIANGLES_RPC_TOKEN_FILE=/path/node_rpc.token      # bearer token (optional, wins)
TRIANGLES_WALLET_RPC_URL=http://127.0.0.1:19114    # wallet RPC (default = chain)
TRIANGLES_WALLET_RPC_TOKEN_FILE=...                # wallet bearer token (optional)
TRIANGLES_RPC_TIMEOUT=30                           # seconds per call
```

Hermes (`~/.hermes/config.yaml`):

```yaml
mcp_servers:
  triangles:
    command: python3
    args: ["/root/triangles-mcp/triangles_mcp.py"]
    env:
      TRIANGLES_RPC_URL: "http://127.0.0.1:19112"
      TRIANGLES_RPC_USER: "${TRIANGLES_RPC_USER}"
      TRIANGLES_RPC_PASSWORD: "${TRIANGLES_RPC_PASSWORD}"
      TRIANGLES_WALLET_RPC_URL: "http://127.0.0.1:19114"
      TRIANGLES_WALLET_RPC_TOKEN_FILE: "/path/node_rpc.token"
    timeout: 60
```

Tools appear as `mcp_triangles_*` (e.g. `mcp_triangles_send_to_address`).

## Sending

```
send_to_address {"address": "T…", "amount": "12.5"}
  → {"sent": true, "txid": "…"}            # broadcast

send_to_address {"address": "T…", "amount": "12.5", "preview": true}
  → {"preview": true, "would_send": {...}, "wallet_balance_tri": …,
     "note": "dry run — nothing was sent"}
```

Amounts accept a decimal string, an integer, or a float; they are normalized to
six decimals and a negative amount is refused before any RPC leaves the
process.

## Verify

```bash
python3 triangles_mcp.py --selftest        # no node needed: protocol, schemas, guards
python3 -m unittest discover -s tests -v   # protocol + live tests (skip if no node)
```

## Notes

- A failed tool call is a **result** with `isError: true`, never a JSON-RPC
  error — clients treat protocol errors as transport failure and retry.
- `content` entries are always `type: "text"` (MCP has no `"json"` type);
  structured payloads are JSON-encoded into the text.
- `dump_privkey` / `dump_wallet` return key material: treat those transcripts
  as secrets.
- `raw_rpc` reaches any verb the node exposes; pass `"wallet": true` to route
  it through the wallet RPC.

MIT licensed.
