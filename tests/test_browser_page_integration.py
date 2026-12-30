"""#73: Mac MCP's real page scripts against real pages in a real browser engine (opt-in).

The fast suite checks page scripts as strings or in node with stub DOMs. This tier
runs the same observe/find/act scripts in headless Chrome against test-owned
fixture pages (tests/fixtures/browser), served from a local port, in a throwaway
Chrome profile. It needs no Accessibility/TCC permission and never touches the
user's browsers.

Run it with:
    MAC_MCP_BROWSER_INTEGRATION=1 python -m unittest tests.test_browser_page_integration -v
MAC_MCP_TEST_CHROME overrides the Chrome binary.
"""
from __future__ import annotations

import base64
import dataclasses
import functools
import http.server
import itertools
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from mcp_server import applescript_host, artifact_pipeline, browser_tabs, tools_browser
from mcp_server import tools_browser_agent as agent
from mcp_server.security import load_settings

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "browser"
CHROME = os.environ.get("MAC_MCP_TEST_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
ENABLED = os.environ.get("MAC_MCP_BROWSER_INTEGRATION") == "1"


class Page:
    """One Chrome tab driven over the DevTools protocol (synchronous)."""

    _ids = itertools.count(1)

    def __init__(self, ws, target_id: str, port: int) -> None:
        self.ws, self.target_id, self.port = ws, target_id, port

    def cmd(self, method: str, **params):
        message_id = next(self._ids)
        self.ws.send(json.dumps({"id": message_id, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv(timeout=30))
            if message.get("id") == message_id:
                if "error" in message:
                    raise AssertionError(f"{method}: {message['error']}")
                return message.get("result", {})

    def js(self, expression: str):
        result = self.cmd("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in result:
            raise AssertionError(f"page script threw: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def payload(self, script: str) -> dict:
        raw = self.js(script)
        if not isinstance(raw, str):
            raise AssertionError(f"page script returned {raw!r}")
        return json.loads(base64.b64decode(raw).decode("utf-8"))

    def close(self) -> None:
        self.ws.close()
        urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/close/{self.target_id}", timeout=10).read()


class SafariLikePage(Page):
    """A page another tab opened, with its scripts run from there.

    Safari's "do JavaScript" keeps answering from the old document until the next page commits. DevTools holds a
    navigating tab's scripts back instead, which hides what a tool does to the page it is leaving.
    """

    def js(self, expression: str):
        return super().js(f"window.opened.eval({json.dumps(expression)})")


class FixtureHandler(http.server.SimpleHTTPRequestHandler):
    """Fixture files, plus /slow/<ms>/<path> (answers late) and /download/<name> (an attachment)."""

    def log_message(self, *_args) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")  # a page Chrome keeps is not slow the second time
        super().end_headers()

    def do_GET(self) -> None:
        parts = self.path.split("/")
        if parts[1] == "download":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{parts[2]}"')
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"a,b\n")
            return
        if parts[1] == "slow":
            time.sleep(int(parts[2]) / 1000)
            self.path = "/" + "/".join(parts[3:])
        try:
            super().do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass


def label(element: dict) -> str:
    return str(element.get("text") or element.get("aria_label") or element.get("placeholder") or "")


class Tools:
    """The real browser_observe/find/act, with only the page-JavaScript transport sent to Chrome.

    Helper-library caching, the cached binding, batching and deferred steps all run as in
    production. Any AppleScript call fails the test instead of reaching a real browser.
    """

    HANDLE = "btab_safari_integration"

    def __init__(self, page: Page, url: str) -> None:
        self.page, self.settings = page, load_settings()
        self.target = browser_tabs.TabTarget(browser="Safari", window_index=1, tab_index=1, tab_handle=self.HANDLE,
                                             native_id=page.target_id, title="fixture", url=url, active=False)

    @contextmanager
    def active(self):
        @contextmanager
        def lease(*_args, **_kwargs):
            yield self.target

        def no_applescript(*_args, **_kwargs):
            raise AssertionError("the integration tier must not run AppleScript")

        with ExitStack() as stack:
            stack.enter_context(patch.object(agent, "_raw_execute_js_for_target",
                                             side_effect=lambda _b, js, _t, _timeout: self.page.js(js)))
            stack.enter_context(patch.object(agent, "_tab_lease", lease))
            row = {"browser": "Safari", "window_index": 1, "tab_index": 1, "tab_handle": self.HANDLE,
                   "native_id": self.target.native_id, "title": "fixture", "url": self.target.url, "active": False}
            stack.enter_context(patch.object(browser_tabs, "resolve_tab", return_value=(1, 1, dict(row))))
            stack.enter_context(patch.object(browser_tabs, "list_tabs", return_value=[dict(row)]))
            stack.enter_context(patch.object(agent, "_require_stable_handle_for_mutation"))
            stack.enter_context(patch.object(agent, "_ensure_visual_companion", return_value=False))
            stack.enter_context(patch.object(agent, "delegated_agent_identity", return_value=None))
            for name in ("_run_osascript", "_run_osascript_process"):
                stack.enter_context(patch.object(tools_browser, name, side_effect=no_applescript))
            stack.enter_context(patch.object(browser_tabs, "_osascript", side_effect=no_applescript))
            stack.enter_context(patch.object(applescript_host, "run", side_effect=no_applescript))
            yield self

    def observe(self, **kwargs) -> dict:
        result = agent.browser_observe(self.settings, "Safari", tab_handle=self.HANDLE, **kwargs)
        return json.loads(result) if isinstance(result, str) else result

    def find(self, query: str, role=None) -> dict:
        found = agent.browser_find(self.settings, "Safari", query, role=role, tab_handle=self.HANDLE,
                                   actionable_only=True)
        matches = found.get("matches") or []
        assert matches, f"nothing actionable matches {query!r}"
        return matches[0]

    def act(self, actions, observation_id=None) -> dict:
        return agent.browser_act(self.settings, "Safari", actions, observation_id=observation_id, tab_handle=self.HANDLE)


@unittest.skipUnless(ENABLED, "set MAC_MCP_BROWSER_INTEGRATION=1 to run the browser page tier")
@unittest.skipUnless(Path(CHROME).exists(), "Google Chrome is not installed")
class BrowserPageIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        handler = functools.partial(FixtureHandler, directory=str(FIXTURES))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.profile = Path(tempfile.mkdtemp(prefix="mac-mcp-chrome-"))
        cls.downloads = cls.profile / "downloads"
        cls.downloads.mkdir()
        (cls.profile / "Default").mkdir()
        (cls.profile / "Default" / "Preferences").write_text(json.dumps(
            {"download": {"default_directory": str(cls.downloads), "prompt_for_download": False}}))
        cls.chrome = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={cls.profile}",
             "--no-first-run", "--no-default-browser-check", "--window-size=1440,900", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        port_file = cls.profile / "DevToolsActivePort"
        deadline = time.monotonic() + 20
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        cls.devtools_port = int(port_file.read_text().splitlines()[0])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.terminate()
        try:
            cls.chrome.wait(10)
        except subprocess.TimeoutExpired:
            cls.chrome.kill()
        cls.server.shutdown()
        shutil.rmtree(cls.profile, ignore_errors=True)

    def open(self, name: str) -> Page:
        from websockets.sync.client import connect

        url = f"http://localhost:{self.server.server_address[1]}/{name}"
        self.url = url
        request = urllib.request.Request(f"http://127.0.0.1:{self.devtools_port}/json/new?{url}", method="PUT")
        target = json.load(urllib.request.urlopen(request, timeout=10))
        page = Page(connect(target["webSocketDebuggerUrl"], max_size=50_000_000), target["id"], self.devtools_port)
        self.addCleanup(page.close)
        page.cmd("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
        # A new tab reports readyState=complete for about:blank before it navigates, so a slow
        # runner could start on an empty page: wait for the fixture itself to finish loading.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not page.js(
            f"location.href.startsWith({json.dumps(url)}) && document.readyState === 'complete'"
        ):
            time.sleep(0.05)
        return page

    def first_actionable(self, page: Page, query: str, role=None) -> dict:
        found = page.payload(agent._find_candidates_js(query, role, None))
        matches = [e for e in found.get("elements", []) if e.get("actionable")]
        self.assertTrue(matches, f"nothing actionable matches {query!r}")
        return matches[0]

    def test_guarded_popup_dismisses_only_verified_own_menu(self) -> None:
        tools = self.tools("reliability.html")
        result = tools.act([{"type":"click","query":"iOS","role":"option"},
                            {"type":"click","query":"Apply","role":"button"}])
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["actions"][1]["transient_menu_dismissed"], result)
        self.assertEqual([1,1], tools.page.js("[escaped,applied]"))

    def test_unselected_or_modal_popup_is_not_dismissed(self) -> None:
        tools = self.tools("reliability.html")
        result = tools.act([{"type":"click","query":"Apply","role":"button"}])
        self.assertFalse(result["ok"])
        self.assertEqual([0,0], tools.page.js("[escaped,applied]"))
        tools.page.js("popup.setAttribute('role','alertdialog');popup.setAttribute('aria-modal','true');1")
        result = tools.act([{"type":"click","query":"iOS","role":"option"},
                            {"type":"click","query":"Apply","role":"button"}])
        self.assertFalse(result["ok"])
        self.assertEqual([0,0], tools.page.js("[escaped,applied]"))

    def test_destination_read_guard_blocks_old_spa_data_and_exits_when_ready(self) -> None:
        tools = self.tools("reliability.html")
        tools.page.js("history.pushState({},'', '#new');1")
        cold = tools.act([{"type":"read","load_more":False,
                           "ready":{"selector":"#content","text":"New report","url_contains":"#new","timeout_s":0.2}}])
        self.assertFalse(cold["ok"],cold)
        self.assertEqual("destination_content_not_ready",cold["actions"][0]["error"])
        self.assertNotIn("text",cold["actions"][0])
        tools.page.js("setTimeout(()=>content.textContent='New report',700);1")
        fresh = tools.act([{"type":"read","load_more":False,
                            "ready":{"selector":"#content","text":"New report","reject_text":"Old report",
                                     "url_contains":"#new","timeout_s":3}}])
        self.assertTrue(fresh["ok"],fresh)
        self.assertIn("New report",fresh["actions"][0]["text"])
        self.assertTrue(fresh["actions"][0]["destination_ready"])

    def test_destination_guard_waits_for_named_loader_not_network_idle(self) -> None:
        tools = self.tools("reliability.html")
        tools.page.js("document.body.appendChild(Object.assign(document.createElement('div'),{id:'loading',textContent:'Loading'}));1")
        outcome = tools.act([{"type":"read","load_more":False,"ready":{"selector":"h1","text":"Old report",
                              "absent_selector":"#loading","timeout_s":0.2}}])
        self.assertFalse(outcome["ok"],outcome)
        self.assertEqual("destination_loading",outcome["actions"][0]["reason"])
        tools.page.js("setTimeout(()=>loading.remove(),500);1")
        outcome = tools.act([{"type":"read","load_more":False,"ready":{"selector":"h1","text":"Old report",
                              "absent_selector":"#loading","timeout_s":3}}])
        self.assertTrue(outcome["ok"],outcome)
        self.assertTrue(outcome["actions"][0]["destination_ready"])

    def test_selector_extraction_pages_without_losing_records_or_text(self) -> None:
        page = self.open("extraction.html")
        fields = [{"name": "reviews", "selector": "#reviews > div", "all": True, "max_items": 2}]
        first = page.payload(agent._extract_action_js(fields, 4000))
        self.assertEqual(["Review One", "Review Two"], first["data"]["reviews"])
        self.assertEqual(4, first["matched_counts"]["reviews"])
        self.assertEqual(3, first["fields"]["reviews"]["eligible_count"])
        self.assertEqual(2, first["fields"]["reviews"]["returned_count"])
        self.assertTrue(first["truncated"])
        fields[0].update(first["fields"]["reviews"]["continuation"])
        second = page.payload(agent._extract_action_js(fields, 4000))
        self.assertEqual(["Review Three"], second["data"]["reviews"])
        self.assertTrue(second["complete"])
        long = [{"name": "long", "selector": "#long_text", "all": True}]
        chunks = []
        for _ in range(12):
            result = page.payload(agent._extract_action_js(long, 1000))
            chunks.extend(result["data"]["long"])
            if result["complete"]:
                break
            long[0].update(result["fields"]["long"]["continuation"])
        self.assertEqual("BEGIN " + "x" * 9000 + " END", "".join(chunks))

    def test_invalid_selector_is_an_error_and_zero_matches_is_not(self) -> None:
        page = self.open("extraction.html")
        invalid = page.payload(agent._extract_action_js([{"name": "x", "selector": "div["}], 1000))
        self.assertFalse(invalid["ok"])
        self.assertEqual("invalid_selector", invalid["error"])
        empty = page.payload(agent._extract_action_js([{"name": "x", "selector": ".absent", "all": True}], 1000))
        self.assertTrue(empty["ok"])
        self.assertEqual([], empty["data"]["x"])
        self.assertTrue(empty["complete"])

    def test_scan_continuation_drains_static_rows_before_scrolling(self) -> None:
        tools = self.tools("extraction.html")
        action = {"type": "scan", "item_selector": "#large article", "max_items": 150, "max_steps": 50, "settle_ms": 100}
        rows = []
        for _ in range(5):
            result = tools.act([action])["actions"][0]
            self.assertTrue(result["ok"], result)
            rows.extend(item["text"] for item in result["items"])
            if result["complete"]:
                break
            self.assertIsNotNone(result["next_cursor"])
            action["cursor"] = result["next_cursor"]
        self.assertEqual(["Record " + str(i) for i in range(450)], rows)
        self.assertTrue(result["complete"])

    def test_scan_continuation_keeps_every_virtualized_row(self) -> None:
        tools = self.tools("extraction.html")
        action = {"type": "scan", "item_selector": "#virtual article", "max_items": 17, "max_steps": 50, "settle_ms": 100}
        rows = []
        for _ in range(8):
            result = tools.act([action])["actions"][0]
            self.assertTrue(result["ok"], result)
            rows.extend(item["text"] for item in result["items"])
            if result["complete"]:
                break
            action["cursor"] = result["next_cursor"]
        self.assertEqual(["Virtual " + str(i) for i in range(80)], rows)
        self.assertTrue(result["complete"])

    def test_scan_long_record_returns_all_text_in_resumable_chunks(self) -> None:
        tools = self.tools("extraction.html")
        action = {"type": "scan", "item_selector": "#long_text", "max_chars": 1000, "settle_ms": 100}
        chunks = []
        for _ in range(12):
            result = tools.act([action])["actions"][0]
            chunks.extend(item["text"] for item in result["items"])
            if result["complete"]:
                break
            action["cursor"] = result["next_cursor"]
        self.assertEqual("BEGIN " + "x" * 9000 + " END", "".join(chunks))
        self.assertTrue(result["complete"])

    def test_scan_rejects_cursor_after_navigation_or_query_change(self) -> None:
        tools = self.tools("extraction.html")
        action = {"type": "scan", "item_selector": "#large article", "max_items": 2}
        first = tools.act([action])["actions"][0]
        cursor = first["next_cursor"]
        changed = tools.act([{**action, "cursor": cursor, "item_selector": "#reviews div"}])["actions"][0]
        self.assertFalse(changed["ok"])
        self.assertEqual("invalid_scan_cursor", changed["error"])
        # A cursor unknown to this document must not restart from the current scroll position.
        other = self.open("extraction.html")
        invalid = other.payload(agent._scan_step_js("", "#large article", "text", {"cursor": cursor}))
        self.assertFalse(invalid["ok"])
        self.assertEqual("invalid_scan_cursor", invalid["error"])

    def test_scan_ignores_script_and_hidden_content_and_has_no_false_completion(self) -> None:
        tools = self.tools("extraction.html")
        result = tools.act([{"type": "scan", "item_selector": "#empty > *", "max_steps": 2, "settle_ms": 100}])["actions"][0]
        self.assertEqual([], result["items"])
        self.assertEqual("no_usable_candidates", result["stopped"])
        self.assertFalse(result["complete"])

    def test_extract_and_scan_never_split_surrogate_pairs(self) -> None:
        tools = self.tools("extraction.html")
        original = "a" * 255 + "😀z"
        tools.page.js("document.getElementById('long_text').textContent=" + json.dumps(original))
        fields = [{"name": "x", "selector": "#long_text", "all": True}]
        extracted = tools.page.payload(agent._extract_action_js(fields, 256))
        first = extracted["data"]["x"][0]
        first.encode("utf-8")
        fields[0].update(extracted["fields"]["x"]["continuation"])
        second = tools.page.payload(agent._extract_action_js(fields, 256))
        self.assertEqual(original, first + second["data"]["x"][0])
        action = {"type": "scan", "item_selector": "#long_text", "max_chars": 256, "settle_ms": 100}
        scan = tools.act([action])["actions"][0]
        prefix = "".join(row["text"] for row in scan["items"])
        prefix.encode("utf-8")
        action["cursor"] = scan["next_cursor"]
        suffix = tools.act([action])["actions"][0]
        self.assertEqual(original, prefix + "".join(row["text"] for row in suffix["items"]))

    def test_scan_keeps_distinct_rows_with_identical_text(self) -> None:
        tools = self.tools("extraction.html")
        tools.page.js("document.getElementById('large').innerHTML='<article>Same</article><article>Same</article><article>Different</article>'")
        scan = tools.act([{"type": "scan", "item_selector": "#large article", "settle_ms": 100}])["actions"][0]
        self.assertEqual(["Same", "Same", "Different"], [item["text"] for item in scan["items"]])

    def test_scan_cursor_rejects_intervening_scroll_without_claiming_completion(self) -> None:
        tools = self.tools("extraction.html")
        action = {"type": "scan", "item_selector": "#virtual article", "max_items": 2}
        first = tools.act([action])["actions"][0]
        tools.page.js("var v=document.getElementById('virtual');v.scrollTop=3040;v.dispatchEvent(new Event('scroll'))")
        resumed = tools.act([{**action, "cursor": first["next_cursor"]}])["actions"][0]
        self.assertFalse(resumed["ok"])
        self.assertEqual("invalid_scan_cursor", resumed["error"])
        self.assertFalse(resumed["complete"])

    def test_extract_excludes_hidden_composed_ancestors_and_semantic_parent_text(self) -> None:
        page = self.open("extraction.html")
        page.js("""var host=document.createElement('div');host.style.opacity='0';host.attachShadow({mode:'open'}).innerHTML='<span class="sensitive">TRANSPARENT SHADOW</span>';document.body.appendChild(host);
            var address=document.createElement('div');address.innerHTML='<span>Address</span><span style="opacity:0">SECRET HIDDEN VALUE</span>';document.body.appendChild(address);""")
        result = page.payload(agent._extract_action_js([{"name": "x", "selector": ".sensitive", "all": True}, {"name": "address", "semantic": "address", "all": True}], 4000))
        self.assertEqual([], result["data"]["x"])
        self.assertNotIn("SECRET HIDDEN VALUE", str(result["data"]["address"]))

    def test_scan_resume_accepts_the_original_child_element_target(self) -> None:
        tools = self.tools("extraction.html")
        child = tools.page.js(agent._browser_state_bootstrap() + "\n__mcpId(document.querySelector('#large article'),__mcpState())")
        action = {"type": "scan", "element_id": child, "item_selector": "#large article", "max_items": 2}
        first = tools.act([action])["actions"][0]
        resumed = tools.act([{**action, "cursor": first["next_cursor"]}])["actions"][0]
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(["Record 2", "Record 3"], [row["text"] for row in resumed["items"]])

    def test_scan_only_rerenders_do_not_retain_detached_item_nodes(self) -> None:
        tools = self.tools("extraction.html")
        for _ in range(6):
            tools.page.js("document.getElementById('large').innerHTML=Array.from({length:100},(_,i)=>'<article>Record '+i+'</article>').join('')")
            result = tools.act([{"type": "scan", "item_selector": "#large article", "max_items": 2}])["actions"][0]
            self.assertTrue(result["ok"], result)
        detached = tools.page.js(agent._browser_state_bootstrap() + "\nObject.values(__mcpState().elements).filter(el=>!el.isConnected).length")
        self.assertEqual(0, detached)

    def test_display_contents_records_remain_extractable_and_scannable(self) -> None:
        tools = self.tools("extraction.html")
        tools.page.js("var el=document.createElement('article');el.id='contents';el.style.display='contents';el.textContent='VISIBLE CONTENTS TEXT';document.body.appendChild(el)")
        extracted = tools.page.payload(agent._extract_action_js([{"name": "x", "selector": "#contents", "all": True}], 1000))
        self.assertEqual(["VISIBLE CONTENTS TEXT"], extracted["data"]["x"])
        scan = tools.act([{"type": "scan", "item_selector": "#contents", "max_steps": 1}])["actions"][0]
        self.assertEqual(["VISIBLE CONTENTS TEXT"], [row["text"] for row in scan["items"]])

    def test_cached_helper_binding_runs_every_script(self) -> None:
        # The fast path sends only a binding to the helpers installed by the first call.
        # A helper missing from it (e.g. an apostrophe in a JS comment) breaks here, in a real engine.
        page = self.open("shadow.html")
        observe = agent._observe_js("interactive", 30)
        full = page.payload(observe)
        scripts = {
            "observe": observe,
            "find": agent._find_candidates_js("Password", None, None),
            "changes": agent._changes_js(full["observation_id"]),
            "batch": agent._batch_js([{"type": "scroll", "dy": 10}], full["observation_id"]),
        }
        for name, script in scripts.items():
            binding = agent._with_binding_only(script)
            with self.subTest(script=name):
                self.assertIsNotNone(binding)
                self.assertNotEqual(agent._AGENT_API_MISSING, page.js(binding))
                self.assertTrue(page.payload(binding).get("ok", True))

    def tools(self, name: str) -> Tools:
        page = self.open(name)
        tools = Tools(page, self.url)
        stack = ExitStack()
        stack.enter_context(tools.active())
        self.addCleanup(stack.close)
        return tools

    def test_floating_composer_is_seen_named_and_usable(self) -> None:
        # #164: a fixed composer appended after hundreds of controls.
        tools = self.tools("composer.html")
        before = tools.observe(max_elements=20)  # the baseline that "changes" is measured against
        opened = tools.act([{"type": "click", "query": "New Topic", "role": "button"}], before["observation_id"])
        self.assertTrue(opened["ok"], opened)
        appeared = {str(e.get("text") or "") for e in opened["changes"]["appeared"]}
        self.assertTrue({"Create Topic", "Discard"} <= appeared, sorted(appeared))
        time.sleep(0.3)  # the composer's 0.2 s height transition
        observed = tools.observe(max_elements=20)
        names = {label(e) for e in observed["elements"]}
        for wanted in ("What is this discussion about in one brief sentence?", "Uncategorized", "Create Topic", "Discard"):
            self.assertTrue(any(wanted in name for name in names), f"{wanted!r} not in {sorted(names)}")
        self.assertEqual("foreground_first", observed["ordering"])
        body = [e for e in observed["elements"] if label(e).startswith("Type here")]
        self.assertEqual(["textbox"], [e["role"] for e in body], "the editor body is one named textbox")
        create = tools.find("Create Topic", "button")
        self.assertEqual(("button", "Create Topic"), (create["tag"], create["text"]))

        filled = tools.act([
            {"type": "type", "query": "What is this discussion about", "text": "Integration title"},
            {"type": "type", "element_id": body[0]["element_id"], "text": "Integration body"},
            {"type": "click", "query": "Uncategorized", "role": "listbox"},
        ], observed["observation_id"])
        self.assertTrue(filled["ok"], filled)
        self.assertIn("macOS", [e.get("text") for e in filled["changes"]["appeared"]])
        submitted = tools.act([
            {"type": "click", "query": "macOS", "role": "menuitemradio"},
            {"type": "click", "query": "Create Topic", "role": "button"},
            {"type": "wait", "for": "text", "text": "Mock topic created"},
        ])
        self.assertTrue(submitted["ok"], submitted)
        self.assertEqual("Mock topic created: Integration title / Integration body (#1)|1|macOS",
                         tools.page.js("document.getElementById('receipt').textContent+'|'+window.__submits+'|'"
                                       "+document.querySelector('#cat summary').textContent"))

    def test_rich_text_model_and_dom_disagreements_are_reported_honestly(self) -> None:
        # #205: an editor's model and its DOM can disagree; each case gets the outcome its evidence allows.
        tools = self.tools("rerender.html")

        def type_into(label: str, text: str) -> dict:
            result = tools.act([{"type": "type", "query": label, "role": "textbox", "text": text}])
            return result["actions"][-1]

        consistent = type_into("Consistent editor", "Hello consistent")
        self.assertEqual("value_applied", consistent["verification"], consistent)
        self.assertEqual("confirmed", consistent["outcome"])
        self.assertTrue(consistent.get("rendered_after_settle"), consistent)

        delayed = type_into("Delayed editor", "Hello delayed")
        self.assertEqual("value_applied_async", delayed["verification"], delayed)

        # Drawn at once, then re-rendered back to the old model: not a success.
        reverts = type_into("Reverting editor", "Hello reverts")
        self.assertFalse(reverts["ok"], reverts)
        self.assertEqual("editor_rerender_lost", reverts["verification"])
        self.assertEqual("INPUT_LOST_AFTER_RENDER", reverts["reason_code"])
        self.assertFalse(reverts.get("automatic_retry", False))
        self.assertEqual("Draft", tools.page.js("document.getElementById('reverts').textContent"))

        # The model took the text but the DOM never showed it: unknown, not "rejected", no retry.
        model_only = type_into("Model only editor", "Hello model")
        self.assertFalse(model_only["ok"], model_only)
        self.assertEqual("editor_render_unconfirmed", model_only["verification"])
        self.assertEqual("unconfirmed", model_only["outcome"])
        self.assertFalse(model_only.get("automatic_retry", False))
        self.assertEqual("Hello model", tools.page.js("window.__models['model-only']"))

        # The editor kept the text in its own form: not lost, not confirmed either.
        reformats = type_into("Reformatting editor", "1. First point")
        self.assertTrue(reformats["ok"], reformats)
        self.assertEqual("editor_rerendered_text", reformats["verification"])
        self.assertEqual("unconfirmed", reformats["outcome"])
        self.assertEqual("First point", tools.page.js("document.getElementById('reformats').textContent"))

    def test_a_lost_rich_text_never_reaches_the_submit_after_it(self) -> None:
        tools = self.tools("rerender.html")
        result = tools.act([
            {"type": "type", "query": "Reverting editor", "role": "textbox", "text": "Lost text"},
            {"type": "wait", "wait_s": 0.1},
        ])
        self.assertFalse(result["ok"], result)
        self.assertEqual("editor_rerender_lost", result["actions"][-1]["verification"])

    def test_web_component_dialog_controls_are_seen_and_usable(self) -> None:
        # #165: a dialog in a shadow root with its form slotted in; inputs in their own shadow roots.
        tools = self.tools("shadow.html")
        observed = tools.observe(max_elements=40)
        self.assertTrue(observed["modal_scope"]["active"])
        names = {label(e) for e in observed["elements"]}
        self.assertTrue({"Email or username", "Password", "Region", "Log In"} <= names, sorted(names))
        self.assertEqual(["closed-widget"], observed["closed_shadow_hosts"]["tags"])
        self.assertEqual("input", tools.find("Password")["tag"])
        result = tools.act([
            {"type": "type", "query": "Email or username", "text": "fixture_user"},
            {"type": "type", "query": "Password", "text": "not-a-real-secret"},
            {"type": "select", "query": "Region", "option": "US"},
            {"type": "click", "query": "Log In", "role": "button"},
            {"type": "wait", "for": "text", "text": "Mock login"},
        ], observed["observation_id"])
        self.assertTrue(result["ok"], result)
        self.assertNotIn("not-a-real-secret", json.dumps(result))
        self.assertEqual("Mock login: fixture_user / password set / US (#1)",
                         tools.page.js("document.getElementById('receipt').textContent"))
        again = tools.observe(max_elements=40)
        self.assertEqual(["[hidden]"], [e.get("value") for e in again["elements"] if e.get("input_type") == "password"])
        self.assertNotIn("not-a-real-secret", json.dumps(again))

    def test_post_comments_and_replies_in_one_action(self) -> None:
        # A comment box in a shadow root with a formatting toolbar, a search field above it,
        # and Reply buttons that open a box inside one comment whose reply arrives later.
        tools = self.tools("thread.html")
        posted = tools.act([{"type": "post", "text": "Integration comment: one call is enough."}])
        self.assertTrue(posted["ok"], posted)
        self.assertEqual((True, "text_visible"), (posted["actions"][0]["posted"], posted["actions"][0]["verification"]))
        self.assertEqual("comment", posted["actions"][0]["submit"]["label"])
        self.assertEqual([1, 1, ""], tools.page.js(
            "[window.__posts,window.__clicks,document.querySelector('header input').value]"))
        self.assertIn("Integration comment", tools.page.js("document.querySelector('#thread article .body').textContent"))

        phrase = "Do you let users teach it new skills"
        replied = tools.act([
            {"type": "click", "query": "Reply", "role": "button", "within": phrase},
            {"type": "post", "text": "Integration reply under that comment.", "within": phrase},
        ])
        self.assertTrue(replied["ok"], replied)
        self.assertTrue(replied["actions"][1]["posted"])
        self.assertEqual(2, tools.page.js("window.__posts"))
        self.assertEqual("Integration reply under that comment.", tools.page.js(
            "Array.from(document.querySelectorAll('article')).find(a=>a.querySelector('.body').textContent.startsWith('Do you let'))"
            ".querySelector('.replies .body').textContent"))

    def test_reply_without_opening_the_box_never_lands_in_the_main_composer(self) -> None:
        # Live run: a delegated agent sent post within=<comment> without clicking Reply, and the
        # reply was published as a top-level comment through the post's main composer.
        tools = self.tools("thread.html")
        phrase = "Do you let users teach it new skills"
        result = tools.act([{"type": "post", "text": "Auto-opened reply under that comment.", "within": phrase}])
        self.assertTrue(result["ok"], result)
        post = result["actions"][0]
        self.assertEqual((True, "Reply"), (post["posted"], post["opened_reply"]))
        self.assertEqual([1, 0], tools.page.js(
            "[window.__posts,Array.from(document.querySelectorAll('#thread > article > .body')).filter(b=>b.textContent.startsWith('Auto-opened')).length]"))
        self.assertEqual("Auto-opened reply under that comment.", tools.page.js(
            "Array.from(document.querySelectorAll('article')).find(a=>a.querySelector('.body').textContent.startsWith('Do you let'))"
            ".querySelector('.replies .body').textContent"))

    def test_unconfirmed_post_reports_once_without_retrying(self) -> None:
        tools = self.tools("thread.html")
        result = tools.act([{"type": "post", "text": "Please fail this integration comment.", "timeout_s": 1.5}])
        self.assertFalse(result["ok"])
        post = result["actions"][0]
        self.assertEqual(("post_not_confirmed", True, None), (post["error"], post["submitted"], post["posted"]))
        self.assertEqual([0, 1], tools.page.js("[window.__posts,window.__clicks]"))

    def test_observe_hands_back_a_fill_template_and_fill_does_the_form_in_one_call(self) -> None:
        tools = self.tools("form.html")
        observed = tools.observe(max_elements=60)
        template = observed.get("fill_template") or {}
        self.assertEqual("fill", template.get("type"), observed.get("fill_template"))
        self.assertTrue({"Full name", "Email", "Country", "Message", "I accept the terms"} <= set(template["values"]),
                        template)
        self.assertNotIn("Search the site", template["values"])
        filled = tools.act([{"type": "fill", "values": {
            "Full name": "Integration Tester", "Email": "tester@example.invalid", "Country": "United States",
            "State": "California", "Plan": "Pro", "Message": "Filled in one call.",
            "Newsletter": True, "I accept the terms": True,
        }}])
        self.assertTrue(filled["ok"], filled)
        self.assertEqual(7, filled["actions"][0]["filled"])  # Newsletter was already checked
        self.assertEqual(
            ["Integration Tester", "tester@example.invalid", "United States", "California", "Pro", "Filled in one call.",
             True, True, 0, ""],
            tools.page.js("['name','email','country','state'].map(i=>document.getElementById(i).value)"
                          ".concat([document.getElementById('plan').textContent,document.getElementById('message').value,"
                          "document.getElementById('news').checked,document.getElementById('terms').checked,window.__submits,"
                          "document.querySelector('header input').value])"))
        # Agents often pass the choice as value=; select takes it like option=.
        chosen = tools.act([{"type": "select", "query": "Plan", "value": "Free"}])
        self.assertTrue(chosen["ok"], chosen)
        self.assertEqual("Free", tools.page.js("document.getElementById('plan').textContent"))

    def test_fill_sets_several_dropdowns_in_one_call_from_their_own_lists_only(self) -> None:
        # #389: one fill still opens, picks and closes every dropdown itself; the options come only from the
        # list each one opened (named by aria-controls or drawn at the end of the page), never from the page's
        # links that share their names.
        tools = self.tools("dropdowns.html")
        filled = tools.act([{"type": "fill", "values": {
            "Full name": "Integration Tester", "Plan": "Business", "Size": "Large", "Color": "Blue", "Note": "One call",
        }}])
        self.assertTrue(filled["ok"], filled)
        self.assertEqual(1, len(filled["actions"]))
        self.assertEqual(
            ["Integration Tester", "Business", "Large", "Blue", "One call", 0, 0],
            tools.page.js("[document.getElementById('name').value,plan.textContent,size.textContent,color.textContent,"
                          "document.getElementById('note').value,window.__navClicks,window.__footerClicks]"))

    def test_a_dropdown_never_takes_a_page_link_for_a_missing_option(self) -> None:
        tools = self.tools("dropdowns.html")
        missing = tools.act([{"type": "select", "query": "Plan", "option": "Free"}])
        self.assertFalse(missing["ok"], missing)
        self.assertEqual("option_not_found", missing["actions"][0]["error"])
        self.assertEqual(["Choose a plan", 0], tools.page.js("[plan.textContent,window.__navClicks]"))

    def test_two_options_with_the_same_name_are_a_tie_nothing_is_chosen_for(self) -> None:
        tools = self.tools("dropdowns.html")
        tie = tools.act([{"type": "select", "query": "Color", "option": "Red"}])
        self.assertFalse(tie["ok"], tie)
        self.assertEqual("option_ambiguous", tie["actions"][0]["error"])
        self.assertEqual(["Choose a color", "false"], tools.page.js("[color.textContent,color.getAttribute('aria-expanded')]"))

    def element_id_for(self, tools: "Tools", dom_id: str) -> str:
        """An element_id for a node observe would not offer by itself (a plain row box)."""
        return tools.page.js("(function(){" + agent._browser_state_bootstrap() +
                             f"var s=__mcpState(),el=document.getElementById({json.dumps(dom_id)}),id=__mcpId(el,s);"
                             "s.elements[id]=el;return id;})()")

    def test_a_box_with_several_controls_is_clicked_for_none_of_them(self) -> None:
        # #390: a row holding Make primary and Delete used to click whichever came first.
        tools = self.tools("rows.html")
        for row in ("both", "reversed"):
            with self.subTest(row=row):
                result = tools.act([{"type": "click", "element_id": self.element_id_for(tools, row)}])
                self.assertFalse(result["ok"], result)
                self.assertEqual("ambiguous_activation_target", result["actions"][0]["error"])
                self.assertEqual(["make primary", "delete"] if row == "both" else ["delete", "make primary"],
                                 result["actions"][0]["controls"])
        self.assertEqual([], tools.page.js("window.__clicks"))
        # A box with one control still stands for it, and a control named by its label is clicked as before.
        single = tools.act([{"type": "click", "element_id": self.element_id_for(tools, "single")}])
        self.assertTrue(single["ok"], single)
        star = tools.act([{"type": "click", "query": "Make primary", "within": "alice@example.com"}])
        self.assertTrue(star["ok"], star)
        self.assertEqual(["delete-bob", "star-alice"], tools.page.js("window.__clicks"))

    def test_controls_shown_on_hover_are_listed_and_clicked_in_their_own_row_without_a_hover(self) -> None:
        # #386 (live: Zoho account emails): the star and Delete show only while the row is hovered, and
        # a background Safari tab gets no hover. They are listed as hover-revealed, named (the star by
        # aria-labelledby, inside a clickable row), and clicked in the right row; a hover is refused with
        # what to do instead, never faked.
        tools = self.tools("hover.html")
        observed = tools.observe(max_elements=60)
        by_name = {str(e.get("aria_label") or e.get("text")): e for e in observed["elements"]}
        for name in ("Make primary new@example.com", "Delete old@example.com"):
            self.assertIn(name, by_name, sorted(by_name))
            self.assertTrue(by_name[name].get("hover_revealed"), by_name[name])
            self.assertTrue(by_name[name].get("actionable"), by_name[name])
        self.assertFalse(tools.page.payload("(function(){" + agent._browser_state_bootstrap() +
                         "function __mcpB64(o){return btoa(JSON.stringify(o));}"
                         "return __mcpB64({v:__mcpVisible(document.querySelector('[aria-label=\"Delete old@example.com\"]'))});})()")["v"])
        hover = tools.act([{"type": "hover", "element_id": by_name["Delete old@example.com"]["element_id"]}])
        self.assertFalse(hover["ok"], hover)
        self.assertEqual("GESTURE_UNSUPPORTED_SAFARI", hover["actions"][0]["reason_code"])
        self.assertIn("hover_revealed", hover["actions"][0]["recovery"])
        star = tools.act([{"type": "click", "element_id": by_name["Make primary new@example.com"]["element_id"]}])
        self.assertTrue(star["ok"], star)
        delete = tools.act([{"type": "click", "query": "Delete old@example.com"}])
        self.assertTrue(delete["ok"], delete)
        self.assertEqual(["star-new", "delete-old"], tools.page.js("window.__clicks"))

    def test_a_delete_seen_on_one_route_is_not_clicked_on_the_next(self) -> None:
        # #388: the app moved from record A to record B; the old Delete must not become B's Delete.
        tools = self.tools("spa.html#/items/A")
        observed = tools.observe(max_elements=20)
        delete_a = next(e for e in observed["elements"] if e.get("text") == "Delete")
        tools.page.js("location.hash='#/items/B'")
        time.sleep(0.3)
        stale = tools.act([{"type": "click", "element_id": delete_a["element_id"]}], observed.get("observation_id"))
        self.assertFalse(stale["ok"], stale)
        self.assertEqual("ROUTE_CHANGED", stale["actions"][0]["reason_code"])
        self.assertTrue(stale["actions"][0]["observe_again"])
        self.assertEqual([], tools.page.js("window.__deleted"))

    def test_a_repeat_observe_is_cached_only_while_the_page_is_known_to_be_unchanged(self) -> None:
        # #393: after the change watch lapsed, a new button went unnoticed and observe said not_modified.
        tools = self.tools("rows.html")
        tools.page.js("document.body.appendChild(Object.assign(document.createElement('div'),{style:'height:3000px'}));1")
        first = tools.observe(max_elements=40)
        again = tools.observe(max_elements=40, previous_observation_id=first["observation_id"])
        self.assertTrue(again.get("not_modified"), again)  # nothing changed while it was watched
        time.sleep(5.6)  # the watch the repeat started has lapsed
        tools.page.js("document.body.prepend(Object.assign(document.createElement('button'),{textContent:'Added later'}));1")
        later = tools.observe(max_elements=40, previous_observation_id=first["observation_id"])
        self.assertFalse(later.get("not_modified"), later)
        self.assertEqual("changes_not_watched", later.get("refreshed_because"))
        self.assertIn("Added later", [e.get("text") for e in later["elements"]])
        fresh = tools.observe(max_elements=40, previous_observation_id=later["observation_id"])
        self.assertTrue(fresh.get("not_modified"), fresh)
        tools.page.js("window.scrollTo(0,800);1")
        scrolled = tools.observe(max_elements=40, previous_observation_id=later["observation_id"])
        self.assertFalse(scrolled.get("not_modified"), scrolled)
        self.assertEqual("viewport_changed", scrolled.get("refreshed_because"))

    def test_a_choice_the_page_undoes_is_not_reported_as_made(self) -> None:
        # #391 (a): a change handler puts the old value back; a custom list closes without taking the choice.
        tools = self.tools("outcomes.html")
        native = tools.act([{"type": "select", "query": "Size", "option": "Large"}])
        self.assertFalse(native["ok"], native)
        self.assertEqual("choice_not_kept", native["actions"][0]["error"])
        custom = tools.act([{"type": "select", "query": "Tier", "option": "Gold"}])
        self.assertFalse(custom["ok"], custom)
        self.assertEqual("choice_not_kept", custom["actions"][0]["error"])
        self.assertEqual(["Small", "Basic"], tools.page.js("[size.value,tier.textContent]"))

    def test_a_change_elsewhere_on_the_page_is_not_a_click_effect(self) -> None:
        # #391 (c): a clock elsewhere changes the DOM all the time; a button that does nothing has no effect.
        tools = self.tools("outcomes.html")
        time.sleep(0.4)
        nothing = tools.act([{"type": "click", "query": "Does nothing"}])
        self.assertFalse(nothing["ok"], nothing)
        self.assertEqual("action_no_effect", nothing["actions"][0]["error"])
        counted = tools.act([{"type": "click", "query": "Count"}])
        self.assertTrue(counted["ok"], counted)

    def test_an_earlier_step_navigation_does_not_satisfy_a_later_url_change(self) -> None:
        # #391 (d): the link moves to page B; the next click does nothing, so its url_change must not hold.
        tools = self.tools("outcomes.html")
        batch = tools.act([{"type": "click", "query": "Go to page B"},
                           {"type": "click", "query": "Does nothing", "expect": {"url_change": True, "timeout_s": 1}}])
        self.assertFalse(batch["ok"], batch)
        self.assertTrue(tools.page.js("location.hash==='#/page-b'"))
        self.assertTrue(any(a.get("_expect_for") is not None or a.get("for") == "url_change" for a in batch["actions"])
                        or batch.get("error"), batch)

    def test_a_live_ticker_elsewhere_does_not_make_every_control_unstable(self) -> None:
        # A page that never stops changing (a clock, a feed) made every element ELEMENT_UNSTABLE; only changes
        # at the element itself, or it moving, count now.
        tools = self.tools("live.html")
        save = tools.act([{"type": "click", "query": "Save"}])
        self.assertTrue(save["ok"], save)
        self.assertEqual("Saved", tools.page.js("document.getElementById('saved').textContent"))
        busy = tools.act([{"type": "click", "query": "Refresh"}])
        self.assertFalse(busy["ok"], busy)
        self.assertEqual("ELEMENT_UNSTABLE", busy["actions"][0].get("reason_code"))
        self.assertEqual(0, tools.page.js("window.__busyClicks"))

    def test_the_background_screenshot_loads_on_a_page_with_an_amd_loader(self) -> None:
        # Live (Instagram, a background Safari tab): the page defines define.amd, so html2canvas registered in
        # its module system, window.html2canvas never appeared and the screenshot failed to start.
        tools = self.tools("form.html")
        tools.page.js("window.__amdCalls=0;window.define=function(){window.__amdCalls++;};window.define.amd=true;1")
        tools.page.js(agent._dom_rasterizer_source())
        self.assertEqual(["function", 0], tools.page.js("[typeof window.html2canvas,window.__amdCalls]"))
        tools.page.js(f"window.{agent._DOM_RASTERIZER_GLOBAL}=window.html2canvas;1")
        tools.page.js(agent._dom_capture_start_js("viewport", None, "__macMcpVisualCapture_amd"))
        state = {}
        for _ in range(100):
            state = json.loads(tools.page.js(agent._dom_capture_status_js("__macMcpVisualCapture_amd", 0)))
            if state.get("status") != "running":
                break
            time.sleep(0.1)
        self.assertEqual("done", state.get("status"), state.get("error"))
        self.assertTrue(str(state.get("data") or "").startswith("data:image/jpeg"))

    def test_a_list_that_opens_on_the_next_frame_opens_in_a_hidden_tab(self) -> None:
        # Live (Safari, background tab): a hidden tab runs no animation frames, so a dropdown that opens on the
        # next frame never opened and fill said LIST_NEEDS_VISIBLE_TAB. Here the tab is made to look hidden with
        # frames that never come, as Safari does.
        tools = self.tools("frames.html")
        tools.page.js("Object.defineProperty(document,'hidden',{configurable:true,get:function(){return true;}});"
                      "window.requestAnimationFrame=function(){return 1;};window.cancelAnimationFrame=function(){};1")
        filled = tools.act([{"type": "fill", "values": {"Full name": "Hidden Tester", "Plan": "Pro"}}])
        self.assertTrue(filled["ok"], filled)
        self.assertEqual(["Hidden Tester", "Pro"], tools.page.js("[document.getElementById('name').value,plan.textContent]"))
        # Shown again: the page has its own requestAnimationFrame back.
        tools.page.js("Object.defineProperty(document,'hidden',{configurable:true,get:function(){return false;}});"
                      "document.dispatchEvent(new Event('visibilitychange'));1")
        self.assertEqual("function(){return1;}", tools.page.js("String(window.requestAnimationFrame).replace(/\\s/g,'')"))

    def test_fill_closes_a_picker_that_covers_the_next_field(self) -> None:
        # Live run on a real form: the date field left its calendar open over the range field,
        # so fill reported ELEMENT_OCCLUDED for it and the agent needed three more calls.
        tools = self.tools("picker.html")
        filled = tools.act([{"type": "fill", "values": {"Arrival date": "2026-10-20", "Guests": "7", "Notes": "Window seat"}}])
        self.assertTrue(filled["ok"], filled)
        guests = next(row for row in filled["actions"][0]["fields"] if row["field"] == "Guests")
        self.assertTrue(guests.get("closed_popup_with_escape"), guests)
        self.assertEqual(["2026-10-20", "7", "Window seat", 1], tools.page.js(
            "[arrival.value,document.getElementById('guests').value,document.getElementById('notes').value,window.__escapes]"))

    def test_fill_chooses_in_search_boxes_from_the_list_typing_opens(self) -> None:
        # Live: fill typed "Healthcare" into a React select style box and reported ok, while the page
        # kept nothing; such boxes take only a choice from the list typing opens.
        tools = self.tools("comboboxes.html")
        filled = tools.act([{"type": "fill", "values": {
            "Full name": "Integration Tester", "Country": "Turkey", "City": "Izmir", "Interest": "Dental",
            "Address": "Main Street", "Language": "Turkish",
        }}])
        self.assertTrue(filled["ok"], filled)
        rows = {row["field"]: row for row in filled["actions"][0]["fields"]}
        for field, value in (("Country", "Turkey"), ("City", "Izmir"), ("Interest", "Dental")):
            self.assertEqual((value, True), (rows[field]["value"], rows[field].get("chosen_from_list")), rows[field])
        self.assertNotIn("chosen_from_list", rows["Full name"])
        # Free text that two suggestions start with stays as typed; the result says no option was taken.
        self.assertEqual((True, True), (rows["Address"].get("suggestion_not_chosen"), rows["Address"].get("ambiguous")),
                         rows["Address"])
        self.assertEqual("Turkish", rows["Language"]["value"])
        self.assertEqual(
            ["Integration Tester", "Turkey", "Turkey", "Izmir", "Izmir", "Dental", "Main Street", "Turkish",
             "Turkish"],
            tools.page.js("[document.getElementById('name').value,country.value,__chosen.country,document.getElementById('city-shown').textContent,"
                          "__chosen.city,__chosen.interest,address.value,language.value,"
                          "document.getElementById('language-box').textContent]"))

    def test_fill_reports_a_value_a_search_box_list_does_not_hold(self) -> None:
        tools = self.tools("comboboxes.html")
        filled = tools.act([{"type": "fill", "values": {
            "Country": "Narnia", "Interest": "Yoga", "Language": "French", "Full name": "Integration Tester",
        }}])
        self.assertFalse(filled["ok"], filled)
        fill = filled["actions"][0]
        self.assertEqual(["Country", "Interest", "Language"], fill["failed_fields"])
        rows = {row["field"]: row for row in fill["fields"]}
        self.assertEqual(("option_not_found", "FILL_NO_SUCH_OPTION"), (rows["Country"]["error"], rows["Country"]["reason_code"]))
        self.assertEqual("value_not_kept", rows["Interest"]["error"])
        self.assertEqual("option_not_found", rows["Language"]["error"])
        self.assertTrue(rows["Full name"]["ok"])
        # Nothing was chosen, and the Language list a miss opened was closed again.
        self.assertEqual(["", "", "", "false"], tools.page.js(
            "[country.value,interest.value,language.value,document.getElementById('language-box').getAttribute('aria-expanded')]"))

    def test_fill_does_not_take_an_option_from_a_list_another_field_left_open(self) -> None:
        tools = self.tools("comboboxes.html")
        # The Country list is open showing every country, and focus is elsewhere.
        tools.page.js("country.focus();country.value='';country.dispatchEvent(new Event('input',{bubbles:true}));"
                      "document.getElementById('name').focus();document.getElementById('country-list').hidden=false")
        # The address box offers nothing for "Turkey"; the open Country list's "Turkey" is not its option.
        filled = tools.act([{"type": "fill", "values": {"Address": "Turkey"}}])
        self.assertTrue(filled["ok"], filled)
        self.assertNotIn("chosen_from_list", filled["actions"][0]["fields"][0])
        self.assertEqual(["Turkey", ""], tools.page.js("[address.value,__chosen.country||'']"))

    def test_visual_companion_arrow_lands_on_the_target_with_its_label(self) -> None:
        # The redesigned companion: a graphite arrow whose tip sits on the target, the action label
        # next to it (flipped near the edges), a page-level label without coordinates, and an
        # overlay that never takes a click.
        page = self.open("form.html")
        page.js((ROOT / "menu_app" / "BrowserVisualCompanion" / "visual.js").read_text(encoding="utf-8"))

        def send(**event):
            payload = {"seq": f"s{time.time_ns()}", "claim": True, "phase": "working", "ttl_ms": 5000, **event}
            raw = base64.b64encode(json.dumps(payload).encode()).decode()
            page.js(f"document.documentElement.setAttribute('data-mac-mcp-visual-event', {json.dumps(raw)});"
                    "window.dispatchEvent(new Event('mac-mcp-visual'));")

        state = ("(()=>{const root=document.getElementById('mac-mcp-visual-companion-root').shadowRoot;"
                 "const c=root.querySelector('.cursor'),t=c.querySelector('.tip'),p=root.querySelector('.page-tip');"
                 "const tip=c.querySelector('svg').getBoundingClientRect();"
                 "return {x:tip.left+3.5,y:tip.top+3.5,label:t.textContent,shown:t.classList.contains('show'),"
                 "flip:[c.classList.contains('flip-x'),c.classList.contains('flip-y')],page:p.classList.contains('show')?p.textContent:'',"
                 "cursorOn:c.classList.contains('active')}})()")
        send(action="Inspecting", target_kind="Page")
        time.sleep(0.3)
        first = page.js(state)
        self.assertEqual(("Inspecting", False), (first["page"], first["cursorOn"]))
        target = page.js("(()=>{const r=document.querySelector('#email').getBoundingClientRect();"
                         "return {x:Math.round(r.left+r.width/2),y:Math.round(r.top+r.height/2)}})()")
        send(action="Clicking", target_kind="Text field", x=target["x"], y=target["y"], effect="click")
        time.sleep(0.6)
        clicked = page.js(state)
        self.assertLess(abs(clicked["x"] - target["x"]) + abs(clicked["y"] - target["y"]), 3, clicked)
        self.assertEqual(("Clicking", True, [False, False], ""), (clicked["label"], clicked["shown"], clicked["flip"], clicked["page"]))
        send(action="Scrolling", detail="Down", target_kind="Page", x=1400, y=870)
        time.sleep(0.8)
        edge = page.js(state)
        self.assertEqual(("Scrolling down", [True, True]), (edge["label"], edge["flip"]))
        # The overlay is pointer-transparent: a click at the arrow reaches the page.
        hit = page.js(f"document.elementFromPoint({target['x']}, {target['y']}).id")
        self.assertEqual("email", hit)

    def test_range_slider_is_a_slider_and_drags_without_trusted_input(self) -> None:
        # Live: a drag on a Chrome range input failed because Chrome would not attach the debugger,
        # and role=slider found nothing because range inputs were reported as textboxes.
        tools = self.tools("picker.html")
        slider = tools.find("Guests", role="slider")
        self.assertEqual(("input", "slider"), (slider["tag"], slider["role"]))
        moved = tools.act([{"type": "drag", "query": "Guests", "role": "slider", "dx": 120, "dy": 0}])
        self.assertTrue(moved["ok"], moved)
        step = moved["actions"][0]
        self.assertEqual("dom_range_value", step["activation_mode"])
        self.assertGreater(int(step["value"]), int(step["value_before"]))
        self.assertEqual(step["value"], tools.page.js("document.getElementById('guests').value"))
        back = tools.act([{"type": "drag", "query": "Guests", "dx": -400}])
        self.assertTrue(back["ok"], back)
        self.assertEqual("1", tools.page.js("document.getElementById('guests').value"))

    def test_scan_reads_a_long_thread_in_one_action(self) -> None:
        tools = self.tools("thread.html")
        scanned = tools.act([{"type": "scan", "max_items": 100}])
        self.assertTrue(scanned["ok"], scanned)
        texts = [item["text"] for item in scanned["actions"][0]["items"]]
        self.assertTrue(any("Comment number 29" in text for text in texts), texts[-3:])
        self.assertGreaterEqual(len(texts), 30)

    def test_read_returns_the_whole_page_with_lazy_content_and_no_hidden_text(self) -> None:
        tools = self.tools("read.html")
        read = tools.act([{"type": "read"}])
        self.assertTrue(read["ok"], read)
        result = read["actions"][0]
        text = result["text"]
        self.assertIn("Blue Fixture", text)
        self.assertIn("Opening paragraph with extra spaces.", text)
        self.assertIn("Lazy review 30 says the dry down is warm.", text, "content loaded by scrolling is read")
        for marker in ("SCRIPT_TEXT", "HIDDEN_TEXT", "ALSO_HIDDEN", "NOSCRIPT_TEXT", "TEMPLATE_TEXT"):
            self.assertNotIn(marker, text)
        self.assertTrue(result["complete"])
        self.assertIn("Blue Fixture", result["headings"])
        pieces, offset = [], 0
        for _ in range(50):
            part = tools.act([{"type": "read", "max_chars": 1000, "offset": offset, "load_more": False}])["actions"][0]
            pieces.append(part["text"])
            if part["complete"]:
                break
            offset = part["next_offset"]
        self.assertGreater(len(pieces), 1)
        self.assertEqual(text, "".join(pieces), "pieces join back into the whole page")

    def test_a_link_click_waits_for_its_page_and_the_next_steps_act_there(self) -> None:
        tools = self.tools("follow_a.html")
        batch = tools.act([{"type": "click", "query": "Guide", "role": "link"}, {"type": "read"}])
        self.assertTrue(batch["ok"], batch)
        click, read = batch["actions"]
        self.assertEqual((True, "page_opened", "confirmed"), (click["page_ready"], click["verification"], click["outcome"]))
        self.assertNotIn("confirm_hint", batch)
        self.assertIn("Guide page", read["text"])
        self.assertIn("This text arrived a moment later.", read["text"], "the page's late text is read too")
        self.assertTrue(read["url"].endswith("follow_b.html"))

    def test_a_batch_that_ends_on_a_new_page_says_what_is_there(self) -> None:
        tools = self.tools("follow_a.html")
        out = tools.act([{"type": "click", "query": "Guide", "role": "link"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("Guide page", out["changes"]["headings"])
        copy = [row for row in out["changes"]["controls"] if row.endswith(" button Copy text")]
        self.assertEqual(1, len(copy), out["changes"])
        # The listed id is a real one: the caller goes on with it, without an observe.
        done = tools.act([{"type": "click", "element_id": copy[0].split(" ")[0]}])
        self.assertTrue(done["ok"], done)
        self.assertEqual("Copied", tools.page.js("document.querySelector('main button').textContent"))
        for step in (*out["actions"], *done["actions"]):
            self.assertFalse([key for key in step if key.startswith("_")], "no internal keys in the answer")

    def test_a_menu_drawn_elsewhere_after_a_moment_is_the_clicks_effect(self) -> None:
        tools = self.tools("follow_a.html")
        out = tools.act([{"type": "click", "query": "More options"}, {"type": "click", "query": "Rename"}])
        self.assertNotEqual("action_no_effect", out["actions"][0].get("error"), out)

    def test_read_lists_where_the_page_leads(self) -> None:
        tools = self.tools("follow_a.html")
        links = tools.act([{"type": "read"}])["actions"][0]["links"]
        self.assertIn("Guide -> /follow_b.html", links)
        self.assertIn("Elsewhere -> https://other.test/x?q=1", links)
        self.assertFalse([row for row in links if row.startswith(("Same page", "[14]"))], links)
        self.assertNotIn("links", tools.act([{"type": "read", "links": False}])["actions"][0])

    def test_a_selector_names_the_element_to_click(self) -> None:
        tools = self.tools("follow_a.html")
        # Two links lead to the same page, so either will do.
        out = tools.act([{"type": "read"}, {"type": "click", "selector": "a[href='follow_b.html']"}, {"type": "read"},
                         {"type": "click", "selector": "main button:has-text('Copy')"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("Guide page", out["actions"][2]["text"])
        self.assertEqual("Copied", tools.page.js("document.querySelector('main button').textContent"))

    def test_a_selector_that_names_no_single_element_does_nothing_and_says_what_is_there(self) -> None:
        tools = self.tools("follow_a.html")
        for selector, error, near in (("a", "selector_ambiguous", "Guide"), ("a[title='More options']", "target_not_found", "More options"),
                                      ("a[", "selector_invalid", None)):
            out = tools.act([{"type": "click", "selector": selector}])
            failed = out["actions"][0]
            self.assertEqual((False, error), (out["ok"], failed["error"]), out)
            self.assertFalse(out["mutation_dispatched"])
            if near:
                self.assertIn(near, [row.get("text") for row in failed["near_matches"]])
        self.assertTrue(tools.act([{"type": "click", "selector": "a", "query": "Guide"}])["ok"], "words settle it")

    def test_a_link_is_found_by_the_short_address_read_lists(self) -> None:
        tools = self.tools("follow_a.html")
        # The page writes "follow_b.html"; read lists it as /follow_b.html.
        self.assertIn("Guide -> /follow_b.html", tools.act([{"type": "read"}])["actions"][0]["links"])
        out = tools.act([{"type": "click", "selector": 'a[href="/follow_b.html"]'}, {"type": "read"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("Guide page", out["actions"][1]["text"])

    def test_a_link_repeated_in_a_closed_menu_is_clicked_where_a_click_reaches_it(self) -> None:
        tools = self.tools("selector_twins.html")
        out = tools.act([{"type": "click", "selector": "a[href='follow_b.html']"}, {"type": "read"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("Guide page", out["actions"][1]["text"])

    def test_a_look_alike_further_down_the_page_keeps_a_selector_ambiguous(self) -> None:
        tools = self.tools("selector_twins.html")
        out = tools.act([{"type": "click", "selector": "button.remove"}])
        self.assertEqual((False, "selector_ambiguous", 2),
                         (out["ok"], out["actions"][0]["error"], out["actions"][0]["match_count"]), out)
        self.assertEqual("", tools.page.js("document.getElementById('log').textContent"))

    def test_working_notes_of_a_step_never_reach_the_caller(self) -> None:
        for steps in ([{"type": "click", "query": "Guide"}, {"type": "read"}], [{"type": "click", "query": "Guide"}],
                      [{"type": "click", "query": "More options"}], [{"type": "click", "query": "Same page"}],
                      [{"type": "click", "selector": "a"}]):
            out = self.tools("follow_a.html").act(steps)
            private = [key for row in [out, *out["actions"]] for key in row if key.startswith("_")]
            self.assertEqual([], private, steps)

    # A click whose next page takes its time. Until that page is there, the browser still shows the old one and
    # runs scripts in it, so a step that goes on too early acts on the page the click was leaving.

    def safari_like(self, name: str) -> Tools:
        opener = self.open("follow_b.html")
        opener.cmd("Runtime.evaluate", userGesture=True,
                   expression=f"window.opened = window.open('/{name}', 'fixture', 'width=1100,height=800')")
        page = SafariLikePage(opener.ws, opener.target_id, opener.port)
        self.addCleanup(opener.js, "window.opened.close()")
        path = json.dumps("/" + name.split("?")[0])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not page.js(
            f"location.pathname === {path} && document.readyState === 'complete' && !!document.querySelector('h1')"
        ):
            time.sleep(0.05)
        tools = Tools(page, self.url.replace("follow_b.html", name))
        stack = ExitStack()
        stack.enter_context(tools.active())
        self.addCleanup(stack.close)
        return tools

    def deleted_on(self, tools: Tools):
        return tools.page.js("localStorage.getItem('deleted')")

    def assert_acts_on_b(self, name: str, query: str, **expected) -> dict:
        tools = self.safari_like(name)
        out = tools.act([{"type": "click", "query": query}, {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("B", self.deleted_on(tools), "only the page the click opened was touched")
        self.assertEqual("Page B", out["state"]["title"])
        for key, value in expected.items():
            self.assertEqual(value, out["actions"][0].get(key), out["actions"][0])
        return out

    def test_the_step_after_a_slow_link_waits_for_its_page(self) -> None:
        for query in ("Medium next", "Slow next"):
            with self.subTest(query):
                self.assert_acts_on_b("leaving_a.html", query, page_ready=True, verification="page_opened",
                                      outcome="confirmed")

    def test_a_read_after_a_very_slow_link_is_the_new_pages(self) -> None:
        tools = self.safari_like("leaving_a.html")
        out = tools.act([{"type": "click", "query": "Very slow next"}, {"type": "read"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("Page B", out["actions"][1]["text"])
        self.assertNotIn("Page A", out["actions"][1]["text"])

    def test_the_step_after_a_slow_form_waits_for_its_answer(self) -> None:
        self.assert_acts_on_b("leaving_a.html", "Submit form", page_ready=True)

    def test_a_submit_button_that_changes_its_words_still_leads_to_the_answer(self) -> None:
        self.assert_acts_on_b("leaving_a.html", "Save order", page_ready=True)

    def test_enter_in_a_slow_form_waits_for_its_answer(self) -> None:
        tools = self.safari_like("leaving_a.html")
        out = tools.act([{"type": "type", "query": "Search words", "text": "abc"}, {"type": "key", "key": "Enter"},
                         {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("B", self.deleted_on(tools))

    def test_a_page_that_never_stops_moving_is_still_the_old_page(self) -> None:
        self.assert_acts_on_b("leaving_a.html?ticking", "Slow next", page_ready=True)

    def test_a_new_page_with_a_hanging_image_does_not_stop_the_batch(self) -> None:
        self.assert_acts_on_b("leaving_a.html", "Image next", page_ready=False)

    def test_an_id_from_the_old_page_is_not_clicked_there_while_the_next_page_loads(self) -> None:
        tools = self.safari_like("leaving_a.html")
        old = tools.find("Delete item")["element_id"]
        out = tools.act([{"type": "click", "query": "Slow next"}, {"type": "click", "element_id": old}])
        self.assertNotEqual("A", self.deleted_on(tools), out)

    def test_an_explicit_wait_does_not_take_the_old_page_for_the_next_one(self) -> None:
        for wait in ({"type": "wait", "for": "network_idle", "timeout_s": 10}, {"type": "wait", "wait_s": 0.5},
                     {"type": "wait", "for": "text", "text": "Delete item"}):
            with self.subTest(wait=wait):
                tools = self.safari_like("leaving_a.html")
                out = tools.act([{"type": "click", "query": "Slow next"}, wait, {"type": "click", "query": "Delete item"}])
                self.assertTrue(out["ok"], out)
                self.assertEqual("B", self.deleted_on(tools))

    def test_a_page_that_does_not_come_stops_the_batch_and_says_so(self) -> None:
        tools = self.safari_like("leaving_a.html")
        with patch.object(agent, "_NAVIGATION_WAIT_S", 5.0, create=True):
            out = tools.act([{"type": "click", "query": "Endless next"}, {"type": "click", "query": "Delete item"},
                             {"type": "read"}])
        self.assertIsNone(self.deleted_on(tools))
        click, stopped = out["actions"]
        self.assertEqual((True, False, "page_reacted"), (click["ok"], click["page_ready"], click["outcome"]), click)
        self.assertTrue(click["navigation_pending"])
        self.assertEqual(("click", False, True, "navigation_not_finished"),
                         (stopped["type"], stopped["ok"], stopped["not_run"], stopped["error"]), stopped)
        self.assertEqual((False, "NAVIGATION_NOT_FINISHED", False, True),
                         (out["ok"], out["reason_code"], out["automatic_retry"], out["observe_again"]), out)
        self.assertEqual("Page A", out["state"]["title"], "the state names the page the browser still shows")

    def test_a_batch_that_ends_on_a_slow_link_does_not_call_the_old_page_opened(self) -> None:
        tools = self.safari_like("leaving_a.html")
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "Slow next"}])
        self.assertLess(time.monotonic() - started, 5.9, "with no step to protect, the caller is not kept waiting")
        click = out["actions"][0]
        self.assertTrue(out["ok"], out)
        self.assertEqual((False, True), (click["page_ready"], click["navigation_pending"]), click)
        self.assertNotEqual("page_opened", click["verification"])

    def test_a_link_that_downloads_is_not_a_page_that_opened(self) -> None:
        tools = self.safari_like("leaving_a.html")
        tools.settings = dataclasses.replace(tools.settings, download_dir=self.downloads)
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "Get report"}, {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("download_started", out["actions"][0]["verification"])
        self.assertEqual("A", self.deleted_on(tools), "no page is coming, so the next step belongs here")
        self.assertLess(time.monotonic() - started, 6)
        tools = self.safari_like("leaving_a.html")  # Chrome asks before a page's second download
        tools.settings = dataclasses.replace(tools.settings, download_dir=self.downloads)
        out = tools.act([{"type": "click", "query": "Get report"}])
        self.assertEqual("download_started", out["actions"][0]["verification"])
        self.assertNotIn("navigation_pending", out["actions"][0])

    def test_a_download_kept_somewhere_else_stops_the_batch_until_the_caller_says_it_is_one(self) -> None:
        tools = self.safari_like("leaving_a.html")
        elsewhere = self.profile / "elsewhere"
        elsewhere.mkdir()
        tools.settings = dataclasses.replace(tools.settings, download_dir=elsewhere)
        with patch.object(agent, "_NAVIGATION_WAIT_S", 5.0, create=True):
            out = tools.act([{"type": "click", "query": "Get report"}, {"type": "click", "query": "Delete item"}])
        self.assertIsNone(self.deleted_on(tools))
        self.assertNotEqual("page_opened", out["actions"][0]["verification"])
        self.assertEqual("NAVIGATION_NOT_FINISHED", out["reason_code"])
        self.assertIn("download", out["actions"][1]["message"])
        with patch.object(agent, "_download_wait", return_value={"ok": True, "type": "wait", "for": "download", "matched": True}):
            out = tools.act([{"type": "click", "query": "Get report"}, {"type": "wait", "for": "download"},
                             {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("A", self.deleted_on(tools))

    def test_a_route_inside_the_app_and_a_quick_link_do_not_wait_longer(self) -> None:
        tools = self.safari_like("leaving_a.html")
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "App route"}, {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(("page_opened", True), (out["actions"][0]["verification"], out["actions"][0]["page_ready"]))
        self.assertTrue(out["state"]["url"].endswith("/route/two"))
        self.assertEqual("A", self.deleted_on(tools), "one document, another route")
        started = time.monotonic()
        self.assert_acts_on_b("leaving_a.html", "Quick next", page_ready=True, verification="page_opened")
        self.assertLess(time.monotonic() - started, 4)

    def test_a_form_the_page_sends_itself_is_not_a_navigation(self) -> None:
        tools = self.safari_like("leaving_a.html")
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "Add note"}, {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertNotIn("navigation_pending", out["actions"][0])
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual("A", self.deleted_on(tools))

    # The page's own script opens the next page: the click shows an effect at once, and the browser leaves after it.

    def test_the_step_after_a_script_that_opens_a_page_waits_for_that_page(self) -> None:
        for query in ("Go now", "Go later", "Save then go", "Go quietly"):
            with self.subTest(query):
                out = self.assert_acts_on_b("leaving_js.html", query, page_ready=True, outcome="page_reacted")
                self.assertNotIn("navigation_pending", out["actions"][0])

    def test_reading_and_filling_after_a_script_that_opens_a_page_is_the_new_page(self) -> None:
        for query in ("Go now", "Go later"):
            with self.subTest(query):
                tools = self.safari_like("leaving_js.html")
                out = tools.act([{"type": "click", "query": query}, {"type": "read"}])
                self.assertTrue(out["ok"], out)
                self.assertIn("Page B", json.dumps(out["actions"][1]))
                self.assertNotIn("Go quietly", json.dumps(out["actions"][1]))
                self.assertEqual("Page B", out["state"]["title"])

    def test_the_state_after_a_last_click_is_the_page_its_script_opens(self) -> None:
        tools = self.safari_like("leaving_js.html")
        out = tools.act([{"type": "click", "query": "Go later"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("Page B", out["state"]["title"])
        self.assertTrue(out["actions"][0]["page_ready"])

        tools = self.safari_like("leaving_js.html")
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "Go now"}])
        self.assertTrue(out["ok"], out)
        self.assertLess(time.monotonic() - started, 9)
        self.assertEqual("Page A", out["state"]["title"], "not there within the wait of a last step")
        self.assertEqual((False, True), (out["actions"][0]["page_ready"], out["actions"][0]["navigation_pending"]))

    def test_nothing_runs_when_the_page_a_script_opens_never_comes(self) -> None:
        for step in ({"type": "click", "query": "Delete item"}, {"type": "read"},
                     {"type": "key", "key": "Enter", "query": "Delete item"}):
            with self.subTest(step["type"]):
                tools = self.safari_like("leaving_js.html")
                started = time.monotonic()
                with patch.object(agent, "_NAVIGATION_WAIT_S", 4.0):
                    out = tools.act([{"type": "click", "query": "Go endless"}, step, {"type": "read"}])
                self.assertLess(time.monotonic() - started, 12)
                self.assertFalse(out["ok"])
                self.assertEqual("NAVIGATION_NOT_FINISHED", out["reason_code"])
                self.assertEqual(2, len(out["actions"]), "the steps after it are left alone")
                self.assertEqual((True, step["type"]), (out["actions"][1]["not_run"], out["actions"][1]["type"]))
                self.assertEqual((False, True), (out["actions"][0]["page_ready"], out["actions"][0]["navigation_pending"]))
                self.assertIsNone(self.deleted_on(tools), "nothing ran on the page being left")

    def test_a_wait_the_caller_asks_for_after_such_a_click_is_still_followed_by_the_new_page(self) -> None:
        tools = self.safari_like("leaving_js.html")
        out = tools.act([{"type": "click", "query": "Go later"}, {"type": "wait", "for": "text", "text": "working"},
                         {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("B", self.deleted_on(tools))

    def test_a_script_that_stays_on_its_page_is_not_a_navigation(self) -> None:
        for query, limit_s in (("Show toast", 3), ("Change mind", 6), ("Export table", 3), ("Mail us", 6)):
            with self.subTest(query):
                tools = self.safari_like("leaving_js.html")
                started = time.monotonic()
                out = tools.act([{"type": "click", "query": query}, {"type": "click", "query": "Delete item"}])
                self.assertTrue(out["ok"], out)
                self.assertLess(time.monotonic() - started, limit_s)
                self.assertNotIn("navigation_pending", out["actions"][0])
                self.assertNotIn(out["actions"][0]["verification"], ("async_navigation", "page_opened"))
                self.assertEqual("A", self.deleted_on(tools))

    def test_a_file_a_script_downloads_is_not_a_page_to_wait_for(self) -> None:
        tools = self.safari_like("leaving_js.html")
        tools.settings = dataclasses.replace(tools.settings, download_dir=self.downloads)
        started = time.monotonic()
        out = tools.act([{"type": "click", "query": "Prepare report"}, {"type": "click", "query": "Delete item"},
                         {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual("download_started", out["actions"][0]["verification"])
        self.assertEqual("AA", self.deleted_on(tools))
        out = tools.act([{"type": "click", "query": "Delete item"}, {"type": "click", "query": "Delete item"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual("AAAA", self.deleted_on(tools))

    def test_watching_for_a_navigation_leaves_the_pages_own_timers_alone(self) -> None:
        tools = self.safari_like("leaving_js.html")
        tools.page.js("window.ownTimer=window.setTimeout;window.seen=[];1")
        out = tools.act([{"type": "click", "query": "Show toast"}])
        self.assertTrue(out["ok"], out)
        tools.page.js("window.setTimeout(function(a,b){window.seen.push(this===window,a,b)},10,'x',2);1")
        time.sleep(0.3)
        self.assertEqual([True, "x", 2], json.loads(tools.page.js("JSON.stringify(window.seen)")))
        time.sleep(4)
        self.assertTrue(tools.page.js("window.setTimeout===window.ownTimer"), "the page has its own function back")

    # browser_upload_artifact against a page that reacts to the file like real sites do. Only what a headless
    # browser has no equivalent for is replaced: the native Open panel (the file is set the way the browser
    # itself does it, events included) and the window and focus handling.

    def upload_file(self) -> None:
        # resolve: macOS has two paths to its temporary folder, and to Chrome another path is another file.
        folder = Path(tempfile.mkdtemp(prefix="mac-mcp-upload-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.file = folder / "kapak görseli.png"
        self.file.write_bytes(b"cover" * 40)
        self.artifact = artifact_pipeline.register_artifact(self.file)

    def pick(self, page: Page, selector: str, path: Path) -> None:
        found = page.cmd("Runtime.evaluate", expression=f"document.querySelector({json.dumps(selector)})")
        page.cmd("DOM.setFileInputFiles", files=[str(path)], objectId=found["result"]["objectId"])

    def upload(self, browser: str, selector: str, picked: Path = None, dialog_error: str = "",
               pick: bool = True, held: Path = None, meanwhile: str = "", helper_error: str = "") -> dict:
        """held: the file the input already has. meanwhile: what the page does while the file is being chosen.
        helper_error: the Chrome companion ends with it, whatever happened to the file."""
        if not hasattr(self, "file"):
            self.upload_file()
        page = self.page = self.open("upload_inputs.html")
        tools = Tools(page, self.url)
        if held:
            self.pick(page, selector, held)
            page.js("document.getElementById('log').textContent=''")

        def dialog(**_kwargs):
            page.js(meanwhile or "0")
            if pick:
                self.pick(page, selector, picked or self.file)
            if dialog_error:
                raise artifact_pipeline.ArtifactError(dialog_error, "panel")
            return {"ok": True, "mode": "open", "selected": True, "panel_closed": True}

        def bridge(_tab, css_selector, path, timeout_s):
            # What the companion does: set the file, then look at the input once.
            page.js(meanwhile or "0")
            if pick:
                self.pick(page, css_selector, picked or Path(path))
            if helper_error:
                raise HTTPException(504, {"ok": False, "error": helper_error, "message": "no answer"})
            shown = page.js("(()=>{const el=document.querySelector(" + json.dumps(css_selector) + ");"
                            "const f=el&&el.files&&el.files[0];"
                            "return f?JSON.stringify({count:el.files.length,name:f.name,size:f.size}):''})()")
            if not shown:
                raise HTTPException(502, {"ok": False, "error": "chrome_set_file_input_failed", "retryable": True,
                                          "message": "file_input_not_set"})
            return {"ok": True, "metadata": shown}

        @contextmanager
        def lease(*_args, **_kwargs):
            yield tools.target
        with ExitStack() as stack:
            for name, value in {
                "_tab_lease": lease, "_execute_js_for_target": lambda _b, js, _t, timeout_s: page.js(js),
                "ask_confirmation": lambda *_a, **_k: {"ok": True, "confirmed": True},
                "_run_osascript": lambda *_a, **_k: "42",
                "_prepare_safari_upload_tab": lambda _t: {"changed": False},
                "wait_for_file_dialog": lambda *_a, **_k: True, "drive_native_file_dialog": dialog,
            }.items():
                stack.enter_context(patch.object(tools_browser, name, value))
            stack.enter_context(patch.object(tools_browser.chrome_background_bridge, "request_set_file_input",
                                             side_effect=bridge))
            return tools_browser.browser_upload_artifact(
                tools.settings, browser, selector, self.artifact["artifact_id"], str(self.file),
                tab_handle=Tools.HANDLE, preserve_focus=False)

    def refused(self, *args, **kwargs) -> dict:
        with self.assertRaises(HTTPException) as raised:
            self.upload(*args, **kwargs)
        return raised.exception.detail

    def test_a_page_that_takes_the_file_and_clears_its_input_is_a_success(self) -> None:
        for browser in ("Safari", "Google Chrome"):
            for selector, how in (("#keeps", "file_input"), ("#empties", "page_received_file"),
                                  ("#replaced", "page_received_file")):
                with self.subTest(browser=browser, selector=selector):
                    out = self.upload(browser, selector)
                    self.assertTrue(out["ok"], out)
                    self.assertEqual(how, out["upload_confirmed_by"])
                    self.assertEqual((1, 200), (out["file_input"]["count"], out["file_input"]["size"]))
                    if selector != "#keeps":
                        self.assertIn("uploaded kapak", self.page.js("document.getElementById('log').textContent"))

    def test_a_different_file_is_still_refused_and_named(self) -> None:
        self.upload_file()
        other = self.file.with_name("other.png")
        other.write_bytes(b"x")
        for browser in ("Safari", "Google Chrome"):
            for selector in ("#keeps", "#empties"):
                with self.subTest(browser=browser, selector=selector):
                    detail = self.refused(browser, selector, picked=other)
                    self.assertEqual("artifact_upload_identity_mismatch", detail["error"])
                    self.assertEqual({"name": "other.png", "size": 1}, detail["page_file"])

    def test_no_evidence_is_never_called_a_success(self) -> None:
        # Nothing reached the page, or the page went away with the only proof.
        for selector, pick in (("#keeps", False), ("#reloads", True)):
            with self.subTest(selector=selector):
                detail = self.refused("Safari", selector, pick=pick)
                self.assertEqual("artifact_upload_unconfirmed", detail["error"])
                self.assertFalse(detail["retryable"])

    def test_a_panel_reported_as_stuck_does_not_undo_a_file_the_page_has(self) -> None:
        self.assertTrue(self.upload("Safari", "#empties", dialog_error="FILE_DIALOG_DID_NOT_CLOSE")["ok"])
        detail = self.refused("Safari", "#empties", dialog_error="FILE_DIALOG_DID_NOT_CLOSE", pick=False)
        self.assertEqual("FILE_DIALOG_DID_NOT_CLOSE", detail["reason_code"])

    def twin(self) -> Path:
        """Another file with the same name and the same size."""
        if not hasattr(self, "file"):
            self.upload_file()
        folder = self.file.parent / "twin"
        folder.mkdir(exist_ok=True)
        twin = folder / self.file.name
        twin.write_bytes(b"OTHER" * 40)
        os.utime(twin, (1_600_000_000, 1_600_000_000))
        return twin

    def log(self) -> str:
        return self.page.js("document.getElementById('log').textContent")

    def test_a_cancelled_panel_is_no_success_because_the_file_was_there_before(self) -> None:
        self.upload_file()
        for held, selection in ((self.file, "already_selected"), (self.twin(), "selection_unconfirmed")):
            with self.subTest(selection=selection):
                detail = self.refused("Safari", "#keeps", held=held, pick=False, dialog_error="FILE_DIALOG_NOT_FOUND")
                self.assertEqual("FILE_DIALOG_NOT_FOUND", detail["reason_code"])
                self.assertEqual((selection, "not_checked"), (detail["selection"], detail["server_upload"]))

    def test_a_panel_that_picked_nothing_is_no_success_because_the_file_was_there_before(self) -> None:
        self.upload_file()
        for held, selection in ((self.file, "already_selected"), (self.twin(), "selection_unconfirmed")):
            with self.subTest(selection=selection), patch.object(tools_browser, "_UPLOAD_CONFIRM_WAIT_S", 0.5):
                detail = self.refused("Safari", "#keeps", held=held, pick=False)
                self.assertEqual("artifact_upload_" + selection, detail["error"])
                self.assertEqual((selection, "not_checked", False),
                                 (detail["selection"], detail["server_upload"], detail["retryable"]))
                self.assertEqual((self.file.name, 200), (detail["page_file"]["name"], detail["page_file"]["size"]))

    def test_a_helper_that_never_answered_is_no_success_because_the_file_was_there_before(self) -> None:
        self.upload_file()
        timeout = "chrome_background_transport_timeout"
        with patch.object(tools_browser, "_UPLOAD_CONFIRM_WAIT_S", 0.5):
            for held, selection in ((self.file, "already_selected"), (self.twin(), "selection_unconfirmed")):
                with self.subTest(selection=selection):
                    detail = self.refused("Google Chrome", "#keeps", held=held, pick=False, helper_error=timeout)
                    self.assertEqual((timeout, selection), (detail["error"], detail["selection"]))
            detail = self.refused("Google Chrome", "#keeps", pick=False, helper_error=timeout)
            self.assertEqual(timeout, detail["error"])
            self.assertNotIn("selection", detail)
        self.assertTrue(self.upload("Google Chrome", "#keeps", helper_error=timeout)["ok"])

    def test_the_same_file_picked_again_is_a_success_that_says_the_page_was_not_told(self) -> None:
        self.upload_file()
        for browser, more in (("Safari", {}), ("Safari", {"dialog_error": "FILE_DIALOG_DID_NOT_CLOSE"}),
                              ("Google Chrome", {"helper_error": "chrome_background_transport_timeout"})):
            with self.subTest(browser=browser, **more):
                out = self.upload(browser, "#keeps", held=self.file, **more)
                self.assertEqual((True, "selected", "not_checked"),
                                 (out["ok"], out["selection"], out["server_upload"]))
                # A browser sends no change event for a file the input already has.
                self.assertEqual("", self.log())
                self.assertIn("change event", out["warnings"][0])

    def test_a_new_file_in_place_of_its_twin_is_a_success(self) -> None:
        for browser in ("Safari", "Google Chrome"):
            with self.subTest(browser=browser):
                out = self.upload(browser, "#keeps", held=self.twin())
                self.assertEqual((True, "selected"), (out["ok"], out["selection"]))
                self.assertNotIn("warnings", out)
                text = self.page.cmd("Runtime.evaluate", awaitPromise=True,
                                     expression="document.querySelector('#keeps').files[0].text()")
                self.assertEqual("cover" * 40, text["result"]["value"])

    def test_a_page_that_draws_its_input_again(self) -> None:
        # A new input element that carries the old file over is not a new selection...
        self.upload_file()
        with patch.object(tools_browser, "_UPLOAD_CONFIRM_WAIT_S", 0.5):
            detail = self.refused("Safari", "#keeps", held=self.file, pick=False, meanwhile="redraw('keeps')")
        self.assertEqual("already_selected", detail["selection"])
        # ...and one that takes the new file over is.
        for held in (None, self.twin()):
            for browser in ("Safari", "Google Chrome"):
                with self.subTest(browser=browser, held=bool(held)):
                    out = self.upload(browser, "#redrawn", held=held)
                    self.assertEqual((True, "selected"), (out["ok"], out["selection"]))

    def test_the_answer_never_claims_the_site_has_the_file(self) -> None:
        for browser in ("Safari", "Google Chrome"):
            for selector in ("#keeps", "#empties"):
                with self.subTest(browser=browser, selector=selector):
                    out = self.upload(browser, selector)
                    self.assertEqual(("selected", "not_checked"), (out["selection"], out["server_upload"]))

    def test_the_page_can_not_see_the_receipt_in_its_globals(self) -> None:
        self.upload("Safari", "#keeps")
        self.assertEqual([], self.page.js("Object.keys(window).filter((key) => /mcp/i.test(key))"))


if __name__ == "__main__":
    unittest.main()
