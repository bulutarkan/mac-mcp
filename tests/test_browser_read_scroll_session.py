"""A scroll-loading read owns one live panel until it finishes or is interrupted."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import tests._state_isolation  # noqa: F401
from mcp_server import tool_cancellation as cancellation
from mcp_server import tools_browser_agent as agent


class ReadScrollSessionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_page_asset_against_changing_panels_and_documents(self):
        path = Path(__file__).parent / "fixtures/browser/read_scroll_session.cjs"
        proc = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["scans"], 1)

    @staticmethod
    def options(script):
        return json.loads(script.split("var opts=", 1)[1].split(";", 1)[0])

    def test_cancellation_keeps_original_exception_and_limits_restore(self):
        ctx = cancellation.ToolCancellationContext()
        token = cancellation.set_tool_cancellation(ctx)
        self.addCleanup(cancellation.reset_tool_cancellation, token)
        phases = []
        ids = []

        def bridge(settings, browser, script, *args):
            self.assertNotIn("mcp-read-text", script)
            opt = self.options(script)
            phases.append(opt["phase"])
            ids.append(opt["id"])
            if opt["phase"] == "start":
                return {"ok": True, "height": 1200, "top": 191, "at_end": False}
            if opt["phase"] == "step":
                ctx.cancel("owner_cancelled")
                return {"ok": True, "height": 1200, "top": 400, "at_end": True}
            self.assertIsNone(cancellation.current_tool_cancellation())
            self.assertLessEqual(agent._content_bridge_timeout(60), 2)
            raise RuntimeError("page bridge gone during cleanup")

        with patch.object(agent, "_run_json_js", side_effect=bridge):
            with self.assertRaisesRegex(cancellation.ToolCancelledError, "owner_cancelled"):
                agent._read_action(None, "Safari", {}, 1, 1, "tab")
        self.assertEqual(phases, ["start", "step", "restore"])
        self.assertEqual(len(set(ids)), 1)
        self.assertIsNone(getattr(agent._TRANSPORT, "content_deadline", None))
        self.assertIs(cancellation.current_tool_cancellation(), ctx)

    def test_new_route_or_user_scroll_before_text_is_not_reported_as_a_complete_read(self):
        for stop, detail in (("check", "read_scroll_stale"), ("restore", "read_scroll_interrupted")):
            with self.subTest(stop=stop):
                calls = []

                def bridge(settings, browser, script, *args):
                    self.assertNotIn("mcp-read-text", script)
                    phase = self.options(script)["phase"]
                    calls.append(phase)
                    if phase == stop:
                        return {"ok": False, "error": detail}
                    return {"ok": True, "height": 100, "top": 0, "at_end": True}

                with patch.object(agent, "_run_json_js", side_effect=bridge), patch.object(agent, "cancellable_sleep"):
                    out = agent._read_action(None, "Safari", {}, 1, 1, "tab")
                self.assertFalse(out["ok"])
                self.assertFalse(out["complete"])
                self.assertEqual(out["error"], detail)
                self.assertEqual(out["_js_calls"], len(calls))
                self.assertEqual(calls.count(stop), 1)

    def test_short_settled_page_drops_handle_in_first_call(self):
        phases = []

        def bridge(settings, browser, script, *args):
            if "mcp-read-text" in script:
                phases.append("text")
                return {"ok": True, "text": "Dashboard"}
            opt = self.options(script)
            self.assertTrue(opt["settled"])
            phases.append(opt["phase"])
            return {"ok": True, "top": 0, "height": 150, "at_end": True, "released": True}

        with patch.object(agent, "_run_json_js", side_effect=bridge):
            out = agent._read_action(None, "Safari", {"_settled": True}, 1, 1, "tab")
        self.assertEqual(out["text"], "Dashboard")
        self.assertEqual(phases, ["start", "text"])
        self.assertEqual(out["_js_calls"], 2)
