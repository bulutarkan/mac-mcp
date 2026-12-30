"""A close_after transaction cleans up only its own temporary tab, even on failure."""
from __future__ import annotations

import tests._state_isolation  # noqa: F401
import asyncio
import json
import os
import threading
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from mcp_server import browser_tabs, main, workspace_arbitration
from mcp_server.tool_cancellation import cancellation_checkpoint, current_tool_cancellation
from mcp_server.tools_browser import browser_close_tab
from tests.test_core_catalog_descriptions import _build_mcp


class BrowserDoCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mcp = _build_mcp()

    def setUp(self):
        env = patch.dict(os.environ, {"MAC_MCP_PERMISSION_PROFILE": "trusted"})
        env.start()
        self.addCleanup(env.stop)
        self.opened = {"ok": True, "tab_handle": "temporary", "lease_generation": 7, "created_native_id": "102"}
        self.args = {"browser": "Safari", "description": "Temporary page",
                     "url": "https://example.test/", "close_after": True,
                     "actions": [{"type": "read"}]}

    def call(self, **kwargs):
        result = asyncio.run(self.mcp.call_tool("browser_do", {**self.args, **kwargs}))
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    def test_success_uses_created_handle_and_generation_not_the_supplied_tab(self):
        with patch.object(main, "browser_open_url", return_value=self.opened), \
             patch.object(main, "browser_act", return_value={"ok": True, "actions": [{"type": "read", "ok": True, "text": "read"}]}), \
             patch.object(main, "browser_close_tab", return_value={"ok": True}) as close:
            out = self.call(tab_handle="existing", new_tab=True)
        self.assertTrue(out["closed"])
        self.assertEqual("read", out["read"]["text"])
        self.assertEqual("temporary", close.call_args.kwargs["tab_handle"])
        self.assertEqual(7, close.call_args.kwargs["expected_created_generation"])

    def test_open_failure_cannot_close_an_existing_tab(self):
        with patch.object(main, "browser_open_url", side_effect=HTTPException(502, "open_failed")), \
             patch.object(main, "browser_act") as act, patch.object(main, "browser_close_tab") as close:
            with self.assertRaisesRegex(Exception, "open_failed"):
                self.call(tab_handle="existing", new_tab=True)
        act.assert_not_called()
        close.assert_not_called()

    def test_open_identity_missing_or_reused_does_not_act_or_close_existing(self):
        for returned_handle in (None, " ", "existing"):
            with self.subTest(returned_handle=returned_handle), \
                 patch.object(main, "browser_open_url", return_value={**self.opened, "tab_handle": returned_handle}), \
                 patch.object(main, "browser_act") as act, patch.object(main, "browser_close_tab") as close:
                with self.assertRaisesRegex(Exception, "temporary_tab_identity_unavailable"):
                    self.call(tab_handle="existing", new_tab=True)
                act.assert_not_called()
                close.assert_not_called()

    def test_action_error_preserved_even_if_cleanup_fails(self):
        for close_error in (None, HTTPException(502, "close failed")):
            with self.subTest(close_error=close_error):
                original = HTTPException(502, {"error": "action_outcome_unknown", "outcome_unknown": True})
                with patch.object(main, "browser_open_url", return_value=self.opened), \
                     patch.object(main, "browser_act", side_effect=original) as act, \
                     patch.object(main, "browser_close_tab", return_value={"ok": True}, side_effect=close_error) as close:
                    with self.assertRaisesRegex(Exception, "action_outcome_unknown"):
                        self.call()
                self.assertTrue(original.detail["outcome_unknown"])
                self.assertEqual(close_error is None, original.detail["closed"])
                act.assert_called_once()
                close.assert_called_once()

    def test_successful_action_with_failed_close_has_data_and_cleanup_error(self):
        with patch.object(main, "browser_open_url", return_value=self.opened), \
             patch.object(main, "browser_act", return_value={"ok": True, "actions": [{"type": "read", "ok": True, "text": "read"}]}), \
             patch.object(main, "browser_close_tab", side_effect=HTTPException(409, {"error": "temporary_tab_lease_changed"})):
            out = self.call()
        self.assertEqual("read", out["read"]["text"])
        self.assertFalse(out["ok"])
        self.assertTrue(out["page_ok"])
        self.assertFalse(out["closed"])
        self.assertEqual("temporary_tab_lease_changed", out["cleanup_error"])

    def test_cooperative_cancellation_runs_only_cleanup(self):
        def cancel_action(*_args, **_kwargs):
            context = current_tool_cancellation()
            self.assertIsNotNone(context)
            context.cancel("test_cancel")
            cancellation_checkpoint()

        def close_tab(*_args, **_kwargs):
            cancellation_checkpoint()  # still permitted for bounded cleanup
            return {"ok": True}
        with patch.object(main, "browser_open_url", return_value=self.opened), \
             patch.object(main, "browser_act", side_effect=cancel_action) as act, \
             patch.object(main, "browser_close_tab", side_effect=close_tab) as close:
            with self.assertRaises(Exception):
                self.call()
        act.assert_called_once()
        close.assert_called_once()


    def test_unverified_native_identity_stops_before_action_or_close(self):
        for native_id in (None, "0", "pid", "00"):
            with self.subTest(native_id=native_id), \
                 patch.object(main, "browser_open_url", return_value={**self.opened, "created_native_id": native_id}), \
                 patch.object(main, "browser_act") as act, patch.object(main, "browser_close_tab") as close:
                with self.assertRaisesRegex(Exception, "temporary_tab_identity_unavailable"):
                    self.call()
                act.assert_not_called()
                close.assert_not_called()

    def test_cancel_between_preopen_and_action_handoff(self):
        # Real asyncio task cancellation, not a simulated exception inside browser_act:
        # a parked first tab + a late second open, and an in-flight first page + a parked second tab.
        for phase in ("open", "act"):
            entered, resume, settled = threading.Event(), threading.Event(), threading.Event()
            closed, acted = [], []
            lock = threading.Lock()

            def open_tab(_settings, **kwargs):
                suffix = kwargs["url"].rsplit("/", 1)[-1]
                if phase == "open" and suffix == "b":
                    entered.set()
                    if not resume.wait(5):
                        raise TimeoutError("test worker release")
                return {**self.opened, "tab_handle": suffix}

            def act(_settings, **kwargs):
                acted.append(kwargs["tab_handle"])
                if phase == "act" and kwargs["tab_handle"] == "a":
                    entered.set()
                    if not resume.wait(5):
                        raise TimeoutError("test worker release")
                    cancellation_checkpoint()
                return {"ok": True}

            def close(_settings, **kwargs):
                with lock:
                    closed.append(kwargs["tab_handle"])
                    if len(closed) == 2:
                        settled.set()
                return {"ok": True}

            async def scenario():
                task = asyncio.create_task(self.mcp.call_tool("browser_do", {
                    "description": "Read temporary pages", "browser": "Safari", "close_after": True,
                    "urls": ["https://example.test/a", "https://example.test/b"], "actions": [{"type": "read"}]}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 3)
                finally:
                    resume.set()
                self.assertTrue(await asyncio.to_thread(settled.wait, 3))

            with self.subTest(phase=phase), patch.object(main, "browser_open_url", side_effect=open_tab), \
                 patch.object(main, "browser_act", side_effect=act), patch.object(main, "browser_close_tab", side_effect=close):
                asyncio.run(scenario())
                self.assertCountEqual(["a", "b"], closed)
                self.assertEqual([] if phase == "open" else ["a"], acted)

    def test_batch_returns_page_unknown_even_when_close_succeeds(self):
        with patch.object(main, "browser_open_url", return_value=self.opened), \
             patch.object(main, "browser_act", side_effect=HTTPException(502, {
                 "error": "action_unconfirmed", "outcome_unknown": True})) as act, \
             patch.object(main, "browser_close_tab", return_value={"ok": True}) as close:
            out = self.call(url=None, urls=["https://example.test/a"])
        self.assertFalse(out["ok"])
        self.assertTrue(out["outcome_unknown"])
        self.assertTrue(out["tabs"][0]["closed"])
        self.assertTrue(out["tabs"][0]["outcome_unknown"])
        act.assert_called_once()
        close.assert_called_once()


class NativeCreateReceiptTests(unittest.TestCase):
    def test_chrome_foreground_uses_returned_native_id_not_reused_position(self):
        from mcp_server import tools_browser as browser
        created = {"browser": "Google Chrome", "window_index": 2, "tab_index": 4, "tab_handle": "new",
                   "native_id": "102", "url": "https://example.test"}
        other = {**created, "tab_index": 1, "tab_handle": "existing", "native_id": "99"}
        for returned in ("102", "missing value"):
            with self.subTest(returned=returned), patch.object(browser, "validate_url"), \
                 patch.object(browser, "require_foreground_authorization"), \
                 patch.object(browser, "_new_tab_window", return_value=2), \
                 patch.object(browser, "_run_osascript", return_value=returned) as script, \
                 patch.object(browser_tabs, "list_tabs", return_value=[other, created]), \
                 patch.object(browser_tabs, "claim_created_tab", return_value={"generation": 4}) as claim:
                if returned == "102":
                    out = browser.browser_open_url(None, "Chrome", "https://example.test", background=False,
                                                   claim_visual=False, capture_created_identity=True)
                    self.assertEqual(("new", "102", 4), (out["tab_handle"], out["created_native_id"], out["tab_index"]))
                    self.assertIn("return (id of newTab) as text", script.call_args.args[0])
                else:
                    with self.assertRaises(HTTPException):
                        browser.browser_open_url(None, "Chrome", "https://example.test", background=False,
                                                 claim_visual=False, capture_created_identity=True)
                    claim.assert_not_called()

    def test_chrome_transport_mismatch_never_issues_cleanup_receipt(self):
        from mcp_server import tools_browser as browser
        created = {"window_index": 1, "tab_index": 3, "tab_handle": "other", "native_id": "103",
                   "url": "https://example.test"}
        with patch.object(browser, "validate_url"), patch.object(browser, "_new_tab_window", return_value=1), \
             patch.object(browser, "_chrome_is_running", return_value=True), \
             patch.object(browser, "_open_chrome_background_tab_via_extension", return_value=(created, {"chrome_tab_id": 102})), \
             patch.object(browser_tabs, "claim_created_tab") as claim:
            with self.assertRaises(HTTPException) as exc:
                browser.browser_open_url(None, "Chrome", "https://example.test", background=True,
                                         claim_visual=False, capture_created_identity=True)
            self.assertEqual("temporary_tab_identity_unavailable", exc.exception.detail["error"])
            claim.assert_not_called()


class CreatedLeaseTests(unittest.TestCase):
    def test_cleanup_generation_or_ownership_change_does_not_dispatch_native_close(self):
        target = browser_tabs.TabTarget("Safari", 1, 2, "temporary", "102", "Temporary", "https://example.test",
                                        lease_generation=8, logical_owner="agent:a")
        from contextlib import contextmanager
        @contextmanager
        def lease(*_args, **_kwargs):
            yield target
        with patch("mcp_server.tools_browser._tab_lease", side_effect=lease), \
             patch.object(browser_tabs, "list_tabs", return_value=[{"tab_handle": "temporary"}]), \
             patch("mcp_server.tools_browser._run_osascript") as script, \
             patch.dict(browser_tabs._LOGICAL_LEASES, {"temporary": {"owner": "agent:a", "generation": 8,
                                                                      "created": True, "expires_at": 1e20}}, clear=True), \
             browser_tabs.logical_owner_scope("agent:a"):
            with self.assertRaises(HTTPException) as exc:
                browser_close_tab(None, "Safari", tab_handle="temporary", expected_created_generation=7, expected_native_id="102")
            self.assertEqual("temporary_tab_lease_changed", exc.exception.detail["error"])
            script.assert_not_called()
        with patch.dict(browser_tabs._LOGICAL_LEASES, {"temporary": {"owner": "agent:b", "generation": 8,
                                                                     "created": True, "expires_at": 1e20}}, clear=True), \
             browser_tabs.logical_owner_scope("agent:a"):
            self.assertFalse(browser_tabs.matches_created_tab_lease(target, 8))

    def test_rebound_native_identity_cannot_dispatch_close(self):
        from contextlib import nullcontext
        target = browser_tabs.TabTarget("Safari", 1, 2, "temporary", "203", "Temporary", "https://example.test")
        with patch("mcp_server.tools_browser._tab_lease", return_value=nullcontext(target)), \
             patch.object(browser_tabs, "matches_created_tab_lease", return_value=True), \
             patch("mcp_server.tools_browser._run_osascript") as native:
            with self.assertRaises(HTTPException) as exc:
                browser_close_tab(None, "Safari", tab_handle="temporary", expected_created_generation=0,
                                  expected_native_id="102")
            self.assertEqual("temporary_tab_identity_changed", exc.exception.detail["error"])
            native.assert_not_called()

    def test_non_agent_cleanup_refuses_tab_claimed_after_creation(self):
        target = browser_tabs.TabTarget("Safari", 1, 2, "temporary", "102", "Temporary", "https://example.test")
        with patch.dict(browser_tabs._LOGICAL_LEASES, {}, clear=True), \
             patch.dict(browser_tabs._LEASE_HISTORY, {}, clear=True):
            self.assertTrue(browser_tabs.matches_created_tab_lease(target, 0))
            browser_tabs._LEASE_HISTORY["temporary"] = {"owner": "agent:b", "generation": 1}
            self.assertFalse(browser_tabs.matches_created_tab_lease(target, 0))

    def test_takeover_blocks_native_close_even_in_direct_call(self):
        with patch.dict(workspace_arbitration._OWNER_TAKEOVERS, {}, clear=True), \
             patch.object(browser_tabs, "list_tabs", return_value=[{"tab_handle": "temporary"}]), \
             patch("mcp_server.tools_browser._run_osascript") as script:
            workspace_arbitration.record_owner_takeover("temporary", {})
            with self.assertRaises(HTTPException) as exc:
                browser_close_tab(None, "Safari", tab_handle="temporary", expected_created_generation=0, expected_native_id="102")
            self.assertEqual("OWNER_TOOK_OVER", exc.exception.detail["reason_code"])
            script.assert_not_called()

    def test_matching_created_lease_closes_only_handle_without_activation(self):
        from contextlib import contextmanager
        target = browser_tabs.TabTarget("Safari", 1, 2, "temporary", "102", "Temporary", "https://example.test",
                                        lease_generation=8, logical_owner="agent:a")
        @contextmanager
        def lease(*_args, **_kwargs):
            yield target
        with patch("mcp_server.tools_browser._tab_lease", side_effect=lease), \
             patch.object(browser_tabs, "list_tabs", return_value=[{"tab_handle": "temporary"}, {"tab_handle": "existing"}]), \
             patch.object(browser_tabs, "forget") as forget, \
             patch("mcp_server.tools_browser._run_osascript", return_value="") as script, \
             patch.dict(browser_tabs._LOGICAL_LEASES, {"temporary": {"owner": "agent:a", "generation": 8,
                                                                      "created": True, "expires_at": 1e20}}, clear=True), \
             browser_tabs.logical_owner_scope("agent:a"):
            out = browser_close_tab(None, "Safari", tab_handle="temporary", expected_created_generation=8, expected_native_id="102")
        self.assertEqual(1, out["closed_count"])
        script.assert_called_once()
        self.assertIn('whose pid is "102"', script.call_args.args[0])
        self.assertIn("repeat with candidateWindow in windows", script.call_args.args[0])
        self.assertNotIn("leasedTab", script.call_args.args[0])
        self.assertNotIn("activate", script.call_args.args[0])
        forget.assert_called_once_with("temporary")
