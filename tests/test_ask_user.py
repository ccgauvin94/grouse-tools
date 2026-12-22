"""ask_user: tool schema/validation and both transports' server->client request path."""
import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "vendor"))

import mcp_http  # noqa: E402
from grouse_tools import ask_user  # noqa: E402


class FakeContext:
    def __init__(self, outcome=None, supports=True):
        self.outcome = outcome
        self.supports = supports
        self.calls = []

    def supports_form_elicitation(self):
        return self.supports

    def request(self, method, params):
        self.calls.append((method, params))
        return self.outcome


class AskUserTool(unittest.TestCase):
    def test_accept_returns_the_chosen_label_and_echoes_meta(self):
        ctx = FakeContext({"action": "accept", "content": {"choice": "Blue"}})
        result = ask_user.call_tool(
            {"header": "Color", "question": "Which color?",
             "options": [{"label": "Red", "description": "Warm"},
                         {"label": "Blue"}]},
            ctx=ctx, meta={"agent-tool-call-request-id": "call-1"},
        )
        self.assertEqual(result["content"][0]["text"], "The user chose: Blue")
        self.assertFalse(result["isError"])
        method, params = ctx.calls[0]
        self.assertEqual(method, "elicitation/create")
        self.assertEqual(params["mode"], "form")
        self.assertEqual(params["_meta"]["agent-tool-call-request-id"], "call-1")
        schema = params["requestedSchema"]
        self.assertEqual(schema["title"], "Color")
        self.assertEqual(schema["description"], "Which color?")
        self.assertEqual(schema["properties"]["choice"]["oneOf"][0],
                         {"const": "Red", "title": "Red — Warm"})

    def test_decline_cancel_and_errors_are_clear(self):
        args = {"question": "Q?", "options": [{"label": "A"}, {"label": "B"}]}
        for outcome, expected in [
            ({"action": "decline"}, "declined"),
            ({"action": "cancel"}, "cancelled"),
        ]:
            result = ask_user.call_tool(args, ctx=FakeContext(outcome))
            self.assertIn(expected, result["content"][0]["text"])
            self.assertFalse(result["isError"])
        no_ctx = ask_user.call_tool(args)
        self.assertTrue(no_ctx["isError"])
        unsupported = ask_user.call_tool(args, ctx=FakeContext(supports=False))
        self.assertTrue(unsupported["isError"])

    def test_validation(self):
        for bad in [
            {"question": "", "options": [{"label": "a"}, {"label": "b"}]},
            {"question": "q", "options": [{"label": "a"}]},
            {"question": "q", "options": [{"label": "a"}, {"label": "a"}]},
            {"question": "q", "options": [{"label": "a"}, {"label": "b"},
                                          {"label": "c"}, {"label": "d"},
                                          {"label": "e"}, {"label": "f"}]},
        ]:
            with self.assertRaises(ValueError):
                ask_user.normalize_params(bad)


class HttpStreamingTransport(unittest.TestCase):
    def test_ask_user_call_streams_an_elicitation_and_accepts_the_answer(self):
        log = lambda line: None

        def fake_handle(msg, ctx=None):
            if msg.get("method") == "tools/call":
                result = ctx.request("elicitation/create", {"mode": "form", "message": "Q"})
                return {"jsonrpc": "2.0", "id": msg["id"],
                        "result": {"content": [{"type": "text", "text": result["content"]["choice"]}]}}
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

        handler = mcp_http.make_handler(fake_handle, "test", "0.1", log,
                                        streaming_tools={"ask_user"})
        server = mcp_http.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(obj):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/mcp", body=json.dumps(obj),
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            conn.close()
            return response.status, body

        status, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"capabilities": {"elicitation": {"form": {}}}}})
        self.assertEqual(status, 200)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/mcp", body=json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "ask_user", "arguments": {},
                       "_meta": {"agent-tool-call-request-id": "call-9"}}}),
            headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")

        def read_event():
            lines = []
            while True:
                line = response.fp.readline().decode().rstrip("\r\n")
                if line == "":
                    if lines:
                        break
                    continue
                lines.append(line)
            return json.loads("".join(l[5:].lstrip() for l in lines if l.startswith("data:")))

        request = read_event()
        self.assertEqual(request["method"], "elicitation/create")
        status, _ = post({"jsonrpc": "2.0", "id": request["id"],
                          "result": {"action": "accept", "content": {"choice": "B"}}})
        self.assertEqual(status, 202)
        final = read_event()
        self.assertEqual(final["result"]["content"][0]["text"], "B")
        conn.close()


class StdioAskUser(unittest.TestCase):
    def test_ask_user_elicits_over_stdio(self):
        env = {**os.environ, "ATTACHMENTS_DIR": tempfile.mkdtemp(),
               "ASSISTANT_STATE_URL": ""}
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "run_stdio.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env=env,
        )
        try:
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25",
                           "capabilities": {"elicitation": {"form": {}}}},
            }) + "\n")
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["id"], 1)

            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "ask_user",
                           "arguments": {"question": "Pick?",
                                         "options": [{"label": "A"}, {"label": "B"}]},
                           "_meta": {"agent-tool-call-request-id": "call-1"}},
            }) + "\n")
            proc.stdin.flush()
            request = json.loads(proc.stdout.readline())
            self.assertEqual(request["method"], "elicitation/create")
            self.assertEqual(request["params"]["_meta"]["agent-tool-call-request-id"], "call-1")

            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {"action": "accept", "content": {"choice": "B"}},
            }) + "\n")
            proc.stdin.flush()
            final = json.loads(proc.stdout.readline())
            self.assertEqual(final["id"], 2)
            self.assertIn("The user chose: B", final["result"]["content"][0]["text"])
        finally:
            proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()


if __name__ == "__main__":
    unittest.main()
