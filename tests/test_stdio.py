"""The stdio transport, pinned by behaviour rather than by inspection.

`run_stdio.py` is the transport for a `type: stdio` extension block. The invariants that
matter are the ones a config edit can silently break: one reply per request, no output for a
notification, and a process that survives a bad message.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _run(messages: list[dict]) -> tuple[subprocess.CompletedProcess, list[dict]]:
    env = {
        **os.environ,
        "ATTACHMENTS_DIR": tempfile.mkdtemp(),
        "ASSISTANT_STATE_URL": "",
        "TZ": "America/Denver",
    }
    proc = subprocess.run(
        [sys.executable, str(ROOT / "run_stdio.py")],
        input="\n".join(json.dumps(m) for m in messages) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, replies


class StdioTransport(unittest.TestCase):
    def test_round_trip_and_notifications_are_silent(self):
        proc, replies = _run([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "grouse-tools")
        self.assertGreater(len(replies[1]["result"]["tools"]), 5)

    def test_unknown_tool_answers_with_an_error_and_the_process_continues(self):
        proc, replies = _run([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "no_such_tool", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(replies[0]["error"]["code"], -32602)
        self.assertEqual(replies[1]["result"], {})

    def test_a_malformed_line_is_logged_not_fatal(self):
        env = {**os.environ, "ATTACHMENTS_DIR": tempfile.mkdtemp(), "ASSISTANT_STATE_URL": ""}
        proc = subprocess.run(
            [sys.executable, str(ROOT / "run_stdio.py")],
            input="{not json}\n" + json.dumps(
                {"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n",
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bad JSON", proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip())["id"], 9)


if __name__ == "__main__":
    unittest.main()
