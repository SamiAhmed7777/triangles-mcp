# Triangles MCP server

Read-only **MCP (Model Context Protocol)** server for a Triangles node: chain,
wallet, staking, peers and sync state as MCP tools, over stdio.

- **Standard library only** — one Python file, no dependencies, no build step.
  The whole surface is auditable in a sitting.
- **Read-only by design** — no send, no staking toggle, no key material, no
  admin verb. `raw_rpc` refuses anything outside a 26-method read whitelist, so
  the generic door cannot reach a state-changing call either.
- **Speaks the MCP wire protocol directly** (JSON-RPC 2.0, newline-delimited on
  stdio; stdout carries protocol frames only, diagnostics go to stderr).

## Tools (13)

| tool | what it answers |
|---|---|
| `chain_status` | height, best block hash, difficulty, peers, sync, staking — one call |
| `get_block_count` | current height |
| `get_block_hash` | block hash at a height |
| `get_block` | a block by hash or height (verbosity 0/1/2) |
| `get_transaction` | a transaction by id (raw, then wallet fallback) |
| `validate_address` | is this address valid on this chain |
| `get_staking_info` | enabled, weight, coins considered/mature, disabled reasons |
| `get_peer_info` | live peers with clearnet/tor/i2p flags and claimed heights |
| `get_sync_info` | syncing flag, phase, local height, peer best height, gap |
| `get_wallet_info` | balance, coverage height, partial flag, keypool, UTXOs |
| `list_unspent` | spendable outputs (minconf/maxconf) |
| `get_mempool_info` | mempool size and bytes |
| `raw_rpc` | any whitelisted read method with JSON params |

## Configure

Environment (all optional; defaults point at a local node):

```bash
TRIANGLES_RPC_URL=http://127.0.0.1:19112        # chain RPC
TRIANGLES_RPC_USER=...                           # basic auth (optional)
TRIANGLES_RPC_PASSWORD=...                       # basic auth (optional)
TRIANGLES_RPC_TOKEN_FILE=/path/to/node_rpc.token # bearer token (optional, wins)
TRIANGLES_WALLET_RPC_URL=http://127.0.0.1:19114  # wallet RPC (default = chain)
TRIANGLES_WALLET_RPC_TOKEN_FILE=...              # wallet bearer token (optional)
TRIANGLES_RPC_TIMEOUT=30                         # seconds per call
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
    timeout: 60
```

Tools then appear as `mcp_triangles_*` (e.g. `mcp_triangles_chain_status`).

Claude Desktop / any MCP client — same `command` + `args` + `env` shape in its
config.

## Verify

```bash
python3 triangles_mcp.py --selftest      # no node needed: protocol + refusals
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
              '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | python3 triangles_mcp.py
python3 -m unittest discover -s tests -v   # live calls (needs a reachable node)
```

The live test skips itself (rather than failing) when no node answers, so the
suite is safe to run anywhere.

## Design notes

- A failed tool call is a **result** with `isError: true`, never a JSON-RPC
  error — clients treat protocol errors as transport failure and retry.
- `content` entries are always `type: "text"` (the MCP schema has no `"json"`
  type); structured payloads are JSON-encoded into the text.
- Notifications (no `id`) get no response, as the protocol requires.
- Arguments are type-checked **before** any RPC leaves the process.
- Nothing in this server writes: no wallet, no chain, no files.
