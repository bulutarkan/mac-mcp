"""Exercise the actual browser reader in Node and the server's public continuation contract."""
from __future__ import annotations

import tests._state_isolation  # noqa: F401
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

import mcp_server.main as main
from mcp_server import read_pagination as paging, tools_browser_agent as agent
from mcp_server.policy import PolicyContext
from tests.test_core_catalog_descriptions import _build_mcp

# No browser control, network, globals surviving between calls, or real user data.
# Keep the per-document marker stable across evaluations on the simulated DOM.
FIXTURE = """
const vm=require('vm'), fs=require('fs');
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const root={innerText:p.text, getAttribute:()=>p.doc, setAttribute:()=>{}};
const document={body:root,documentElement:root,title:'fixture',getElementById:()=>null,querySelectorAll:()=>[]};
const ctx={document,location:{href:p.url},performance:{timeOrigin:p.timeOrigin},
 btoa:s=>Buffer.from(s,'binary').toString('base64')}; ctx.window=ctx;
const b64=vm.runInNewContext(p.script,ctx);
process.stdout.write(Buffer.from(b64,'base64').toString('utf8'));
"""


@unittest.skipUnless(shutil.which("node"), "Node needed for the production reader fixture")
class ReadCursorTests(unittest.TestCase):
    rows = [f"row{i:03d}: 😀 café 漢字 '{chr(34)} __READ_OPTIONS__" for i in range(113)]
    text = "\n".join(rows)
    url = 'https://example.test/a?quote="__BOOTSTRAP__"'
    base = {"type": "read", "max_chars": 1000, "load_more": False}

    def read(self, action=None, *, text=None, doc="doc123", time_origin=1234,
             url=None, owner="operator", agent_id="alpha", team="team1",
             tab="tab1", browser="Safari", frame=None):
        opts = {**self.base, **(action or {})}
        def bridge(_settings, _browser, script, _ready, *_target):
            p = {"text": self.text if text is None else text, "url": url or self.url,
                 "doc": doc, "timeOrigin": time_origin, "script": script}
            proc = subprocess.run(["node", "-e", FIXTURE], input=json.dumps(p), text=True,
                                  capture_output=True, check=True, timeout=10)
            result = json.loads(proc.stdout)
            self.raw = result.copy()
            return result

        self.raw = None
        with patch.object(agent, "_run_content_ready", side_effect=bridge), \
             patch.object(paging, "current_policy_context", return_value=PolicyContext(actor=owner, agent_id=agent_id, team_id=team)), \
             patch.object(agent, "current_frame_scope", return_value=frame):
            return agent._read_action(None, browser, opts, 1, 1, tab)

    def assert_stale(self, result):
        self.assertFalse(result["ok"])
        self.assertEqual(("stale_read_continuation", 0), (result["reason_code"], result["restart_offset"]))
        self.assertTrue({"text", "next_cursor", "headings", "url", "links"}.isdisjoint(result))

    def test_joined_chunks_exact_and_legacy_compatible(self):
        first = self.read()
        self.assertEqual(hashlib.sha256(self.text.encode("utf-16-be")).hexdigest(), self.raw["_read_version"])
        self.assertEqual(self.url, first["url"])
        self.assertTrue({"_read_version", "_read_document"}.isdisjoint(first))
        chunks, page = [first["text"]], first
        while not page["complete"]:
            self.assertRegex(page["next_cursor"], r"^read1\.[1-9]\d*\.[a-f0-9]{64}$")
            page = self.read({"cursor": page["next_cursor"], "max_chars": 1100})
            self.assertTrue(page["continuation_verified"])
            chunks.append(page["text"])
        self.assertNotIn("next_cursor", page)
        self.assertEqual(self.text, "".join(chunks))
        self.assertEqual(False, self.read({"offset": first["next_offset"]})["continuation_verified"])

    def test_any_rendered_text_change_requires_restart(self):
        cursor = self.read()["next_cursor"]
        for rows in [["new"] + self.rows, self.rows[1:], [self.rows[1],self.rows[0],*self.rows[2:]],
                     self.rows[:-1] + ["changed only after the next chunk"], ["shortened"]]:
            with self.subTest(first=rows[0], last=rows[-1]):
                self.assert_stale(self.read({"cursor":cursor}, text="\n".join(rows)))

    def test_identity_and_option_boundaries(self):
        first = self.read()
        cursor = first["next_cursor"]
        for scope in [{"owner": "another"}, {"agent_id": "beta"}, {"team": "other"},
                      {"tab": "tab2"}, {"frame": "#child"}, {"url": self.url + "x"},
                      {"doc": "doc456"}, {"time_origin": 1000}, {"browser": "Chrome"}]:
            with self.subTest(scope=scope):
                self.assert_stale(self.read({"cursor": cursor}, **scope))
        self.assertNotEqual(cursor, self.read(owner="another")["next_cursor"])
        for changes in [{"links": False}, {"load_more": True}, {"ready": {"selector": "#required"}}]:
            with self.subTest(changes=changes):
                self.assert_stale(self.read({"cursor": cursor, **changes}))
        opts = {"ready": {"selector": "article", "timeout_s": 1}}
        guarded = self.read(opts)
        self.assertTrue(self.read({"ready": {"timeout_s": 3,"selector": "article"},
                                   "cursor":guarded["next_cursor"]})["continuation_verified"])

    def test_invalid_replay_and_missing_identity(self):
        first = self.read()
        c = first["next_cursor"]
        for value in [c[:-1] + ("0" if c[-1] != "0" else "1"), c.replace(str(first["next_offset"]), "1", 1),
                      "", "'", "__READ_OPTIONS__", True, [], "read1."+"0"*1000]:
            with self.subTest(value=str(value)[:20]):
                self.assert_stale(self.read({"cursor": value}))
        self.assert_stale(self.read({"cursor": c, "offset": first["next_offset"] + 1}))
        self.assertIsNone(self.raw)
        with patch.object(paging, "_KEY", b"X"*32):
            self.assert_stale(self.read({"cursor": c}))
        self.assert_stale(self.read({"cursor": c}, tab=None))
        self.assertNotIn("next_cursor", self.read(tab=None))

    def test_single_chunk_does_not_compute_digest_or_issue_cursor(self):
        result = self.read(text="one")
        self.assertTrue(result["complete"])
        self.assertTrue({"_read_version","_read_document","next_cursor"}.isdisjoint(self.raw))
        self.assertNotIn("next_cursor",result)

    def test_public_compact_response_and_failure(self):
        first = self.read()
        action = {**self.base, "cursor": first["next_cursor"]}
        with patch.dict(os.environ, {"MAC_MCP_PERMISSION_PROFILE":"trusted"}):
            server = _build_mcp()
            for result in (first, self.read(action, text="changed")):
                with patch.object(main, "browser_act", return_value={"ok":result["ok"], "actions":[result]}):
                    out = asyncio.run(server.call_tool("browser_do", {"tab_handle":"tab1","browser":"Safari",
                                                       "actions":[action],"description":"Read fixture"}))
                blocks = out[0] if isinstance(out, tuple) else out
                payload = json.loads(blocks[0].text)
                if result["ok"]:
                    self.assertEqual(first["next_cursor"],payload["read"]["next_cursor"])
                else:
                    self.assertFalse(payload["ok"])
                    self.assertEqual(0,payload["errors"][0]["restart_offset"])
                    self.assertNotIn("read",payload)

    def test_safari_ax_frame_refuses_dom_cursor_before_actions_or_snapshot(self):
        for field in ("type", "action", "kind", "op"):
            with self.subTest(field=field), \
                 patch.object(agent, "_safari_frame_call", side_effect=AssertionError("accessed AX frame")):
                result = agent.browser_act(None, "Safari",
                                           [{"type":"click", "query":"not dispatched"}, {field:" READ ","cursor":"invalid"}],
                                           tab_handle="tab1", frame="#child", return_state="full")
                self.assertEqual(0,result["completed_action_count"])
                self.assert_stale(result["actions"][0])
                self.assertFalse(result["mutation_dispatched"])
                self.assertNotIn("state",result)

    def test_failed_cursor_skips_full_state_observation(self):
        with patch.object(agent, "_resolve_tab_target", return_value=(1, 1)), \
             patch.object(agent, "_observe_payload", side_effect=AssertionError("unverified page leaked")), \
             patch.object(agent, "_run_json_js", side_effect=AssertionError("unexpected bridge call")):
            out = agent._browser_act_locked(None, "Safari", [{**self.base, "cursor": "invalid"}],
                                            tab_handle="tab1", return_state="full")
        self.assert_stale(out["actions"][0])
        self.assertNotIn("state", out)
