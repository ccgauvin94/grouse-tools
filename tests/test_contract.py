"""The tool contract this extension promises.

Stdlib only: `python3 -m unittest discover -s tests` (or `make test`). It pins the tool NAMES
(a rename is a coordinated client release) and the invariants the composition depends on.
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "vendor"))

import grouse_tools  # noqa: E402


class Contract(unittest.TestCase):
    def test_files_and_notify_do_not_collide(self):
        self.assertFalse({t["name"] for t in grouse_tools._attachments.TOOLS}
                         & {t["name"] for t in grouse_tools._notify.TOOLS})

    def test_attachment_tools_are_the_contract(self):
        names = {t["name"] for t in grouse_tools.TOOLS}
        self.assertLessEqual({
            "attachment_begin", "attachment_chunk", "attachment_commit",
            "attachment_share", "attachment_read", "describe_image",
        }, names)

    def test_notify_tools_are_the_contract(self):
        names = {t["name"] for t in grouse_tools.TOOLS}
        # `thread_note` is the notification break-glass the client names directly, and the
        # housekeeping set is what the compact recipe calls.
        self.assertLessEqual({"notify", "thread_note"}, names)
        self.assertLessEqual({"compact_thread", "tidy_sessions", "purge_sessions"}, names)

    def test_ask_user_is_part_of_the_contract(self):
        names = {t["name"] for t in grouse_tools.TOOLS}
        self.assertIn("ask_user", names)
        tool = next(t for t in grouse_tools.TOOLS if t["name"] == "ask_user")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertLessEqual({"question", "options"}, set(tool["inputSchema"]["required"]))

    def test_starts_without_a_state_server(self):
        # A goose host with grouse but no assistant is legitimate: no URL, no crash, and no
        # state tools advertised.
        if not grouse_tools.STATE_URL:
            self.assertEqual(grouse_tools.STATE_TOOLS, [])

    def test_unknown_tool_is_an_error_not_a_crash(self):
        reply = grouse_tools.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                     "params": {"name": "no_such_tool", "arguments": {}}})
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertIn("unknown tool", reply["error"]["message"])

    def test_initialize_and_list_answer(self):
        init = grouse_tools.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "grouse-tools")
        listed = grouse_tools.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), len(grouse_tools.TOOLS))
        self.assertGreater(len(listed["result"]["tools"]), 5)


if __name__ == "__main__":
    unittest.main()
