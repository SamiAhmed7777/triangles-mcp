"""Live + protocol tests for the Triangles MCP server.

Protocol tests run anywhere (no node). Live tests skip themselves when no node
answers, so `python3 -m unittest discover -s tests` is safe on any host.
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), "triangles_mcp.py")


def call(messages, env=None, timeout=60):
    """Spawn the server, feed NDJSON, return the parsed responses."""
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(
        [sys.executable, SERVER],
        input="\n".join(json.dumps(m) for m in messages) + "\n",
        capture_output=True,
        text=True,
        timeout=timeout,
        env=e,
    )
    assert p.returncode == 0, p.stderr[-500:]
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]


def node_env():
    """Node credentials from the local conf when present (never printed)."""
    env = {}
    conf = "/etc/tri7/triangles.conf"
    if os.path.exists(conf):
        for ln in open(conf):
            ln = ln.strip()
            if ln.startswith("rpcuser="):
                env["TRIANGLES_RPC_USER"] = ln.split("=", 1)[1]
            elif ln.startswith("rpcpassword="):
                env["TRIANGLES_RPC_PASSWORD"] = ln.split("=", 1)[1]
    env.setdefault("TRIANGLES_RPC_URL", "http://127.0.0.1:19112")
    env.setdefault("TRIANGLES_WALLET_RPC_URL", "http://127.0.0.1:19112")
    return env


def node_reachable():
    r = call(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_block_count", "arguments": {}}},
        ],
        env=node_env(),
        timeout=40,
    )
    for m in r:
        if m.get("id") == 2:
            return not m["result"]["isError"]
    return False


class ProtocolTests(unittest.TestCase):
    def test_initialize_negotiates_and_names_the_server(self):
        r = call([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}])
        self.assertEqual(r[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(r[0]["result"]["serverInfo"]["name"], "triangles")
        self.assertIn("tools", r[0]["result"]["capabilities"])

    def test_unknown_protocol_version_falls_back(self):
        r = call([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}])
        self.assertIn(r[0]["result"]["protocolVersion"], ["2025-06-18", "2025-03-26", "2024-11-05"])

    def test_notification_gets_no_response(self):
        r = call(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ]
        )
        self.assertEqual([m["id"] for m in r], [1, 2])

    def test_tools_list_schemas(self):
        r = call([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
        tools = r[0]["result"]["tools"]
        self.assertEqual(len(tools), 45)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])

    def test_money_tools_preview_when_asked(self):
        """preview:true → a preview, and nothing leaves the process."""
        r = call(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "send_to_address",
                               "arguments": {"address": "Tbad", "amount": "1.5", "preview": True}},
                },
            ]
        )
        res = [m for m in r if m.get("id") == 2][0]["result"]
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload["preview"])
        self.assertNotIn("txid", payload)
        self.assertEqual(payload["would_send"]["amount_tri"], "1.500000")

    def test_every_money_tool_offers_a_preview_switch(self):
        r = call([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
        tools = {t["name"]: t for t in r[0]["result"]["tools"]}
        for name in ("send_to_address", "send_many", "send_raw_transaction", "smsg_send"):
            self.assertIn("preview", tools[name]["inputSchema"]["properties"], name)
            self.assertIn("preview=true", tools[name]["description"], name)

    def test_negative_and_bad_amounts_are_refused(self):
        for amount in ("-1", -1, "abc"):
            r = call(
                [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "send_to_address", "arguments": {"address": "Tbad", "amount": amount}},
                    },
                ]
            )
            res = [m for m in r if m.get("id") == 2][0]["result"]
            self.assertTrue(res["isError"], amount)

    def test_tool_failure_is_a_result_not_a_protocol_error(self):
        r = call(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
            ]
        )
        res = [m for m in r if m.get("id") == 2][0]["result"]
        self.assertTrue(res["isError"])
        self.assertEqual(res["content"][0]["type"], "text")

    def test_bad_arguments_are_refused_before_any_rpc(self):
        r = call(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_block_hash", "arguments": {"height": "twelve"}},
                },
            ]
        )
        res = [m for m in r if m.get("id") == 2][0]["result"]
        self.assertTrue(res["isError"])
        self.assertIn("height", res["content"][0]["text"])

    def test_stdout_carries_protocol_only(self):
        r = call([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}])
        self.assertEqual(len(r), 1)


class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not node_reachable():
            raise unittest.SkipTest("no Triangles node answering on the configured RPC")

    def test_chain_status_reports_a_height(self):
        r = call(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "chain_status", "arguments": {}}},
            ],
            env=node_env(),
        )
        res = [m for m in r if m.get("id") == 2][0]["result"]
        self.assertFalse(res["isError"], res["content"][0]["text"][:200])
        payload = json.loads(res["content"][0]["text"])
        self.assertGreater(payload["height"], 0)
        self.assertRegex(payload["best_block_hash"], r"^[0-9a-f]{64}$")

    def test_block_hash_matches_block_count_lookup(self):
        base = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}]
        r = call(
            base
            + [
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_block_count", "arguments": {}}},
            ],
            env=node_env(),
        )
        height = json.loads([m for m in r if m.get("id") == 2][0]["result"]["content"][0]["text"])["height"]
        r2 = call(
            base
            + [
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "get_block_hash", "arguments": {"height": height - 1}},
                },
            ],
            env=node_env(),
        )
        res = [m for m in r2 if m.get("id") == 3][0]["result"]
        self.assertFalse(res["isError"], res["content"][0]["text"][:200])
        self.assertRegex(json.loads(res["content"][0]["text"])["hash"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
