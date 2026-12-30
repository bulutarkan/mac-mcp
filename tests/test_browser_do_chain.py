"""browser_do through several pages: every read comes back, and a step that failed says what to use instead."""
from __future__ import annotations

import tests._state_isolation  # noqa: F401  (must precede mcp_server imports)
import asyncio
import json
import os
import time
import unittest
from unittest.mock import patch

import mcp_server.main as main
from mcp_server import browser_tabs
from mcp_server import tools_browser_agent as agent
from tests.test_core_catalog_descriptions import _build_mcp


def _read(name: str, text: str = "") -> dict:
    return {"type": "read", "ok": True, "text": text or f"text of {name}", "complete": True,
            "url": f"https://a.test/{name}", "title": name}


class _BrowserDoCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mcp = _build_mcp()

    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {"MAC_MCP_PERMISSION_PROFILE": "trusted"}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _call(self, arguments: dict, results: list, ok: bool = True, **more) -> tuple:
        with patch.object(main, "browser_act", return_value={"ok": ok, "actions": results, **more}) as act:
            result = asyncio.run(self.mcp.call_tool(
                "browser_do", {"description": "Read pages", "browser": "Safari", "tab_handle": "t-1", **arguments}))
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text), act.call_args.kwargs["actions"]


class BrowserDoChainTests(_BrowserDoCase):
    def test_every_read_of_a_chain_comes_back_with_its_page(self) -> None:
        long = "word " * 3_000
        out, sent = self._call(
            {"actions": [{"type": "read"}, {"type": "click", "query": "B"}, {"type": "read", "max_chars": 900}]},
            [_read("a", long), {"type": "click", "ok": True}, _read("b")])
        self.assertEqual([("https://a.test/a", long), ("https://a.test/b", "text of b")],
                         [(page["url"], page["text"]) for page in out["reads"]])
        self.assertNotIn("read", out)
        self.assertEqual([20_000, 900], [action["max_chars"] for action in sent if action["type"] == "read"])

    def test_one_read_keeps_its_shape_and_length(self) -> None:
        out, sent = self._call({"actions": [{"type": "read"}]}, [_read("a")])
        self.assertEqual({"text": "text of a", "complete": True}, out["read"])
        self.assertNotIn("reads", out)
        self.assertNotIn("max_chars", sent[0])

    def test_the_same_field_of_two_pages_is_not_overwritten(self) -> None:
        def page(name: str) -> dict:
            return {"type": "extract", "ok": True, "data": {"h1": name}, "url": f"https://a.test/{name}", "title": name}

        fields = [{"name": "h1", "selector": "h1"}]
        out, _ = self._call(
            {"actions": [{"type": "extract", "fields": fields}, {"type": "click", "query": "B"},
                         {"type": "extract", "fields": fields}]},
            [page("a"), {"type": "click", "ok": True}, page("b")])
        self.assertEqual({"h1": "b"}, out["data"])
        self.assertEqual([{"url": "https://a.test/a", "title": "a", "data": {"h1": "a"}}], out["earlier_data"])

    def test_a_broken_chain_says_which_target_and_what_is_there(self) -> None:
        near = [{"element_id": "e_1", "role": "link", "text": "Perga"}]
        out, _ = self._call(
            {"actions": [{"type": "read"}, {"type": "click", "selector": "a.x"}, {"type": "read"}]},
            [_read("a"), {"type": "click", "ok": False, "error": "target_not_found", "selector": "a.x",
                          "message": "Nothing matches", "near_matches": near}], ok=False)
        self.assertEqual("text of a", out["read"]["text"])
        self.assertEqual([{"type": "click", "error": "target_not_found", "selector": "a.x",
                           "message": "Nothing matches", "near_matches": near}], out["errors"])

    def test_a_page_that_never_came_says_what_did_not_run(self) -> None:
        out, _ = self._call(
            {"actions": [{"type": "read"}, {"type": "click", "query": "B"}, {"type": "read"}]},
            [_read("a"), {"type": "click", "ok": True, "page_ready": False, "navigation_pending": True},
             {"type": "read", **agent._NAVIGATION_NOT_FINISHED}], ok=False)
        self.assertFalse(out["ok"])
        self.assertEqual("text of a", out["read"]["text"])
        self.assertEqual([("read", "NAVIGATION_NOT_FINISHED")],
                         [(row["type"], row["reason_code"]) for row in out["errors"]])
        self.assertIn("Do not repeat the step before", out["errors"][0]["message"])

    def _opened(self, arguments: dict) -> dict:
        """The browser_open_url call a browser_do(url=...) makes."""
        done = {"ok": True, "actions": [_read("b")]}
        with patch.object(main, "browser_act", return_value=done), \
                patch.object(main, "browser_open_url", return_value={"ok": True, "tab_handle": "t-1", "created_native_id": "102", "lease_generation": 0}) as opened, \
                patch.object(main, "browser_close_tab", return_value={"ok": True}):
            asyncio.run(self.mcp.call_tool("browser_do", {
                "description": "Open a page", "browser": "Safari", "url": "https://a.test/b",
                "actions": [{"type": "read"}], **arguments}))
        return opened.call_args.kwargs

    def test_a_url_goes_to_the_named_tab_and_to_a_new_one_only_without_it(self) -> None:
        for arguments, new_tab in (({"tab_handle": "t-1"}, False), ({}, True),
                                   ({"tab_handle": "t-1", "new_tab": True}, True), ({"close_after": True}, True)):
            with self.subTest(arguments=arguments):
                self.assertEqual(new_tab, self._opened(arguments)["new_tab"])


def _extract(name: str, **data) -> dict:
    return {"type": "extract", "ok": True, "data": data, "url": f"https://a.test/{name}", "title": name.upper()}


_CLICK = {"type": "click", "ok": True}


class BrowserDoSourceTests(_BrowserDoCase):
    """Every value says which page it is from, also when one answer joins several pages."""

    def _pages(self, *results: dict, **more) -> dict:
        return self._call({"actions": [{"type": "extract", "fields": [{"name": "x", "selector": "x"}]}]},
                          list(results), **more)[0]

    def test_values_of_several_pages_name_their_page(self) -> None:
        out = self._pages(_extract("a", price="1"), _CLICK, _extract("b", rating="4.5"), _CLICK, _extract("c", price="3"))
        self.assertEqual({"price": "3", "rating": "4.5"}, out["data"])
        self.assertEqual([{"url": "https://a.test/b", "title": "B", "fields": ["rating"]},
                          {"url": "https://a.test/c", "title": "C", "fields": ["price"]}], out["data_sources"])
        # A's price is A's, not that of the page read just before C.
        self.assertEqual([{"url": "https://a.test/a", "title": "A", "data": {"price": "1"}}], out["earlier_data"])
        self.assertEqual("https://a.test/c", out["url"])

    def test_values_replaced_at_once_keep_their_own_pages(self) -> None:
        out = self._pages(_extract("a", price="1", rating="4"), _CLICK, _extract("b", price="2"), _CLICK,
                          _extract("c", price="3", rating="5"))
        self.assertEqual([("https://a.test/a", {"price": "1"}), ("https://a.test/b", {"price": "2"}),
                          ("https://a.test/a", {"rating": "4"})],
                         [(row["url"], row["data"]) for row in out["earlier_data"]])
        self.assertNotIn("data_sources", out)

    def test_one_page_needs_no_sources(self) -> None:
        out = self._pages(_extract("a", price="1"), _extract("a", rating="4"), progress={"url": "https://a.test/a"})
        for key in ("data_sources", "earlier_data", "final_url"):
            self.assertNotIn(key, out)

    def test_the_page_the_tab_ended_on_is_named_when_it_is_another(self) -> None:
        for more in ({"progress": {"url": "https://a.test/b", "title": "b"}},
                     {"state": {"url": "https://a.test/b", "title": "b"}}):
            with self.subTest(more=more):
                out, _ = self._call({"actions": [{"type": "read"}, {"type": "click", "query": "B"}],
                                     "return_state": "compact" if "state" in more else "none"},
                                    [_read("a"), _CLICK], **more)
                self.assertEqual("https://a.test/a", out["url"], "url stays the page the answer was read from")
                self.assertEqual("https://a.test/b", out["final_url"])

    def test_a_last_click_whose_page_never_came_says_so(self) -> None:
        out, _ = self._call({"actions": [{"type": "click", "query": "B"}]},
                            [{**_CLICK, "page_ready": False, "navigation_pending": True}],
                            progress={"url": "https://a.test/a"})
        self.assertTrue(out["navigation_pending"])


class BrowserDoSizeTests(_BrowserDoCase):
    """Page text has its own limit; status, errors and the current data keep theirs beside it."""

    ERROR = {"type": "click", "ok": False, "error": "selector_ambiguous", "reason_code": "SELECTOR_AMBIGUOUS",
             "selector": "a.card", "message": "Several elements match. " * 8,
             "near_matches": [{"element_id": f"e_{n}", "role": "link", "text": f"Card {n} " + "x" * 80} for n in range(8)]}

    def test_reads_without_a_length_share_one_default(self) -> None:
        for count in (2, 10, 11, 20):
            with self.subTest(reads=count):
                out, sent = self._call({"actions": [{"type": "read"}] * count}, [_read(str(n)) for n in range(count)])
                self.assertEqual({40_000 // count}, {action["max_chars"] for action in sent})
                self.assertEqual(count, len(out["reads"]))

    def test_a_length_the_caller_named_is_kept(self) -> None:
        actions = [{"type": "read", "max_chars": 100_000}, *[{"type": "read"}] * 19]
        _, sent = self._call({"actions": actions}, [_read("a")])
        self.assertEqual([100_000] + [2_000] * 19, [action["max_chars"] for action in sent])

    def test_an_error_beside_long_reads_is_kept_whole(self) -> None:
        for size in (2_000, 7_000, 40_000):
            for reads in (1, 2):
                with self.subTest(size=size, reads=reads):
                    out, _ = self._call({"actions": [{"type": "read"}]},
                                        [_read(str(n), "w" * size) for n in range(reads)] + [self.ERROR], ok=False)
                    self.assertEqual([{key: value for key, value in self.ERROR.items() if key != "ok"}], out["errors"])
                    self.assertFalse(out["ok"])
                    pages = [out["read"]] if reads == 1 else out["reads"]
                    self.assertEqual([size] * reads, [len(page["text"]) for page in pages])

    def test_data_beside_a_long_read_is_kept(self) -> None:
        out, _ = self._call({"actions": [{"type": "read"}]},
                            [_read("a", "w" * 40_000), _CLICK, _extract("b", about="v" * 6_000)])
        self.assertEqual("v" * 6_000, out["data"]["about"])

    def test_an_error_never_gives_way_to_data(self) -> None:
        out, _ = self._call({"actions": [{"type": "read"}]},
                            [_extract("a", **{f"f{n}": ["z" * 3_000] * 6 for n in range(20)}), self.ERROR], ok=False,
                            unconfirmed_actions=[1])
        self.assertLessEqual(main._browser_json_bytes(out), main._BROWSER_DO_OUTPUT_BUDGET_BYTES)
        self.assertEqual("selector_ambiguous", out["errors"][0]["error"])
        self.assertEqual("a.card", out["errors"][0]["selector"])
        self.assertTrue(out["output_truncated"])
        self.assertEqual("t-1", out["tab_handle"])
        self.assertEqual([1], out["unconfirmed_actions"])
        self.assertIn("mutation_dispatched", out)

    def test_many_large_errors_stay_bounded_and_keep_the_last(self) -> None:
        rows = [{**self.ERROR, "query": f"q{n}", "message": "m" * 3_000} for n in range(20)]
        out, _ = self._call({"actions": [{"type": "read"}]}, [_extract("a", price="7.300 TL"), *rows], ok=False)
        self.assertLessEqual(main._browser_json_bytes(out), main._BROWSER_DO_OUTPUT_BUDGET_BYTES)
        self.assertEqual("q19", out["errors"][-1]["query"])
        self.assertEqual({"price": "7.300 TL"}, out["data"])

    def test_earlier_values_never_cost_the_current_ones(self) -> None:
        for pages in (2, 20):
            with self.subTest(pages=pages):
                out, _ = self._call({"actions": [{"type": "read"}]},
                                    [_extract(str(n), about=f"{n} " + "v" * 6_000) for n in range(pages)])
                self.assertEqual(f"{pages - 1} " + "v" * 6_000, out["data"]["about"])
                rows = out["earlier_data"]
                self.assertEqual(f"https://a.test/{pages - 2}", rows[-1]["url"])
                self.assertTrue(rows[-1]["data"]["about"].startswith(f"{pages - 2} v"))
                self.assertTrue(out["earlier_data_truncated"])
                self.assertLessEqual(main._browser_json_bytes(out), main._BROWSER_DO_OUTPUT_BUDGET_BYTES * 3 // 2 + 200)

    def test_earlier_values_that_fit_are_whole(self) -> None:
        out, _ = self._call({"actions": [{"type": "read"}]}, [_extract(str(n), about=f"{n} " + "v" * 700) for n in range(5)])
        self.assertEqual([f"{n} " + "v" * 700 for n in range(4)], [row["data"]["about"] for row in out["earlier_data"]])
        self.assertNotIn("earlier_data_truncated", out)


class SelectorTargetTests(unittest.TestCase):
    def test_text_selectors_become_css_and_words(self) -> None:
        split = agent._split_text_selector
        self.assertEqual(("nav a", "Docs"), split('nav a:has-text("Docs")'))
        self.assertEqual(("a", "It's here"), split("""a:contains("It's here")"""))
        self.assertEqual("Docs", split("text=Docs")[1])
        for css in ("#about > a", "a[href='/wiki/Perga']", 'li:has-text("A") a'):
            self.assertEqual((css, ""), split(css))

    def test_selector_is_a_target_only_where_it_names_the_element(self) -> None:
        for typ in ("click", "type", "select", "key", "hover"):
            self.assertTrue(agent._has_locator({"type": typ, "selector": "#a"}), typ)
        for typ in ("wait", "scan", "extract", "autocomplete_many", "read"):
            self.assertFalse(agent._has_locator({"type": typ, "selector": "#a"}), typ)

    def test_a_click_that_worked_loses_its_diagnostics_and_a_failed_one_keeps_them(self) -> None:
        key = sorted(agent._STEP_DIAGNOSTICS)[0]
        out = agent.compact_act_response({"ok": False, "actions": [
            {"type": "click", "ok": True, "outcome": "confirmed", key: 1},
            {"type": "click", "ok": False, "outcome": "failed", key: 1}]})
        self.assertNotIn(key, out["actions"][0])
        self.assertIn(key, out["actions"][1])


class OwnOpenTabTests(unittest.TestCase):
    def setUp(self) -> None:
        browser_tabs._LOGICAL_LEASES.clear()
        self.addCleanup(browser_tabs._LOGICAL_LEASES.clear)
        rows = {handle: {"tab_handle": handle, "browser": browser, "url": url} for handle, browser, url in (
            ("mine", "Safari", "https://docs.a.test/one"), ("persons", "Safari", "https://a.test/two"),
            ("borrowed", "Safari", "https://a.test/three"), ("others", "Safari", "https://a.test/four"),
            ("chrome", "Google Chrome", "https://a.test/five"), ("elsewhere", "Safari", "https://b.test/"))}
        patcher = patch.object(browser_tabs, "registry_snapshot", return_value=rows)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _lease(self, handle: str, owner: str, created: bool, seen: float = 0.0) -> None:
        now = time.time()
        browser_tabs._LOGICAL_LEASES[handle] = {
            "owner": owner, "created": created, "last_seen_at": now + seen, "expires_at": now + 600}

    def _offered(self, owner, **kwargs):
        with patch.object(browser_tabs, "_logical_owner", return_value=(owner, None, None)):
            return browser_tabs.own_open_tab_on_site("Safari", "https://a.test/next", **kwargs)

    def test_only_a_tab_this_agent_opened_itself_on_the_site_is_offered(self) -> None:
        # Held but not opened by it, another agent's, another browser's and another site's tab; "persons" has no lease.
        self._lease("borrowed", "agent:a1", False, 5)
        self._lease("others", "agent:a2", True, 5)
        self._lease("chrome", "agent:a1", True, 5)
        self._lease("elsewhere", "agent:a1", True, 5)
        self.assertIsNone(self._offered("agent:a1"))
        self._lease("mine", "agent:a1", True)
        self.assertEqual({"tab_handle": "mine", "url": "https://docs.a.test/one"}, self._offered("agent:a1"))
        self.assertIsNone(self._offered("agent:a1", exclude="mine"), "not the tab just opened")
        self.assertIsNone(self._offered(None), "a caller that is not a known agent gets no hint")


if __name__ == "__main__":
    unittest.main()
