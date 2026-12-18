"""Offline MCP and Qoder response checks."""

import json
import subprocess
import sys
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from qoder_are_bridge import MCP_CLIENT, qoder_result, serve_tools


class QoderBridgeTest(unittest.TestCase):
    def test_stdio_round_trip_and_action_allowlist(self):
        calls = []
        tool = SimpleNamespace(
            description="Find a record", inputs={"query": {"type": "string", "description": ""}}
        )

        def invoke(name, args):
            calls.append((name, args))
            return "observation"

        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {
                "id": 3,
                "method": "tools/call",
                "params": {"name": "Calendar__find", "arguments": {"query": "x"}},
            },
            {"id": 4, "method": "tools/call", "params": {"name": "Bash", "arguments": {}}},
        ]
        payload = "".join(json.dumps(r) + "\n" for r in requests)
        with serve_tools({"Calendar__find": tool}, invoke) as (port, token):
            url = f"http://127.0.0.1:{port}"
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url, data=b"{}"), timeout=3)
            self.assertEqual(error.exception.code, 403)
            child = subprocess.run(
                [sys.executable, "-c", MCP_CLIENT, url, token],
                input=payload,
                timeout=5,
                capture_output=True,
                text=True,
                check=True,
            )
        replies = [json.loads(line) for line in child.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertEqual(replies[1]["result"]["tools"][0]["inputSchema"]["required"], ["query"])
        self.assertEqual(replies[2]["result"]["content"][0]["text"], "observation")
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertEqual(calls, [("Calendar__find", {"query": "x"})])

    def test_pinned_model_and_credits(self):
        records = [
            {"type": "assistant", "message": {"model": "dfmodel"}},
            {"type": "result", "subtype": "success", "result": "done", "total_credits": 0.2},
        ]

        def render():
            return "\n".join(map(json.dumps, records))

        self.assertEqual(qoder_result(render())[1]["credits"], 0.2)
        records[0]["message"]["model"] = "different"
        with self.assertRaisesRegex(ValueError, "verified model"):
            qoder_result(render())


if __name__ == "__main__":
    unittest.main()
