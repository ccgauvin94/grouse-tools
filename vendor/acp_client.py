#!/usr/bin/env python3
"""A minimal ACP client for the server's HTTP transport, with no dependencies.

Shared by the notifier (notify_mcp.py) and the schedule registrar, so importing it is a
sibling-file import rather than a package dependency. That keeps the no-dependencies
property that makes these tools immune to a library version break.
"""
import http.client
import json
import os
import queue
import ssl
import threading

# Loopback by default, for the common case of running beside the server. The env override
# exists so the same module can point at a server that answers to a different host.
ACP_HOST = os.environ.get("GOOSE_ACP_HOST", "127.0.0.1")
ACP_PORT = int(os.environ.get("GOOSE_ACP_PORT", "3284"))


class Acp:
    """A short-lived ACP client over the server's HTTP transport.

    THE TRANSPORT IS CONNECTION-ORIENTED AND ASYNCHRONOUS, which a plain JSON-RPC POST does
    not survive -- three separate failures, each of which reads like a different bug:

      * POST /acp with no `Acp-Connection-Id` -> 400 "Acp-Connection-Id header required".
      * POST with an id you invented -> `initialize` succeeds (it MINTS a connection and
        returns the real id in the response header) and every later call 404s, because the
        id you sent was never a connection.
      * POST with the right id -> **202 Accepted with an empty body**. The result is not in
        the response. It arrives on a separate `GET /acp` event-stream held open with the
        same id, and a client that only reads POST responses waits forever for a reply that
        already went somewhere else.

    So: initialize to mint the connection, open the stream, then post and read replies off
    the stream. `initialize` is the one method that answers inline (200), which is exactly
    what makes the other two look like they should too.

    AND THERE ARE TWO STREAMS, NOT ONE. A session-scoped method (anything taking a
    `sessionId` -- `append`, `session/get-info`, `session/load`) is answered on the stream
    opened with an `Acp-Session-Id` header, and the POST must carry that header too. On the
    connection stream alone its reply never arrives: a schedule call frames fine while a
    session call looks like it hung, on the same connection, in the same second. It did not
    hang -- the message was already written, which is the worst version of this failure,
    because a client that treats the timeout as failure reports a write that in fact landed.

    Verification is off: the default deployment is a loopback hop to a server with a
    self-signed certificate, and the hop never leaves the machine.
    """

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        # Two spellings of the same secret: GOOSE_SERVER__SECRET_KEY and GOOSE_SECRET_KEY.
        self.key = (os.environ.get("GOOSE_SERVER__SECRET_KEY")
                    or os.environ.get("GOOSE_SECRET_KEY", ""))
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.replies: "queue.Queue[dict]" = queue.Queue()
        self.next_id = 1
        self.streams: set = set()
        self.conn = self._connect()

        r = self._post("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}},
        })
        self.cid = r.getheader("Acp-Connection-Id")
        r.read()
        if not self.cid:
            raise RuntimeError("ACP initialize returned no Acp-Connection-Id")
        self.listen()

    def _connect(self):
        return http.client.HTTPSConnection(
            ACP_HOST, ACP_PORT, context=self.ctx, timeout=self.timeout)

    def _post(self, method: str, params: dict, session: str = ""):
        headers = {"Content-Type": "application/json", "X-Secret-Key": self.key}
        if getattr(self, "cid", None):
            headers["Acp-Connection-Id"] = self.cid
        if session:
            headers["Acp-Session-Id"] = session
        msg_id, self.next_id = self.next_id, self.next_id + 1
        self.conn.request("POST", "/acp", json.dumps(
            {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}), headers)
        resp = self.conn.getresponse()
        resp.msg_id = msg_id
        return resp

    def listen(self, session: str = ""):
        """Open the event-stream for a scope, once. Replies from every scope share one queue,
        since a JSON-RPC id is unique across the connection either way."""
        if session in self.streams:
            return
        self.streams.add(session)
        threading.Thread(target=self._pump, args=(session,), daemon=True).start()

    def _pump(self, session: str = ""):
        """Read SSE `data:` frames off a dedicated connection and queue every JSON-RPC reply."""
        try:
            headers = {
                "Accept": "text/event-stream",
                "X-Secret-Key": self.key,
                "Acp-Connection-Id": self.cid,
            }
            if session:
                headers["Acp-Session-Id"] = session
            stream = self._connect()
            stream.request("GET", "/acp", None, headers)
            for raw in stream.getresponse():
                line = raw.decode(errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    self.replies.put(json.loads(line[5:].strip()))
                except json.JSONDecodeError:
                    continue
        except (OSError, http.client.HTTPException):
            pass  # call() times out and reports it; a dead stream is not a separate error

    def call(self, method: str, params: dict, session: str = "") -> dict:
        # The stream must be listening BEFORE the POST, or the reply is emitted into a scope
        # nobody is reading and is simply gone.
        self.listen(session)
        resp = self._post(method, params, session)
        want = resp.msg_id
        resp.read()
        deadline = self.timeout
        while deadline > 0:
            try:
                msg = self.replies.get(timeout=deadline)
            except queue.Empty:
                break
            if msg.get("id") == want:
                return msg
            deadline -= 1  # someone else's reply; keep waiting, but bounded
        raise RuntimeError(f"no ACP reply to {method} within {self.timeout}s")
