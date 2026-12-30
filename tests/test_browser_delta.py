import copy
import unittest
from mcp_server import browser_delta

class BrowserDeltaTests(unittest.TestCase):
    def setUp(self):
        browser_delta._CACHE.clear()
    def payload(self,obs):
        return {"observation_id":obs,"url":"https://fixture.test","scope":"interactive","viewport":{"w":900,"h":800},"elements":[{"element_id":f"e{i}","text":"Fixture element "+str(i),"role":"button","ready":True,"content":"x"*100} for i in range(20)],"state_mode":"full","element_count":20}
    def test_only_changes_and_removals_without_retaining_values(self):
        key=("owner","tab")
        old=self.payload("old"); browser_delta.diff_payload(old,key)
        new=self.payload("new"); new["elements"][0]["ready"]=False;new["elements"].pop(1)
        out=browser_delta.diff_payload(new,key,"old")
        self.assertEqual(out["state_mode"],"delta")
        self.assertEqual([r["element_id"] for r in out["elements"]],["e0"])
        self.assertEqual(out["delta"]["removed_element_ids"],["e1"])
        self.assertNotIn("Fixture element",repr(browser_delta._CACHE))
    def test_different_owner_or_tab_returns_full(self):
        old=self.payload("old");browser_delta.diff_payload(old,("owner","tab"))
        self.assertEqual(browser_delta.diff_payload(self.payload("new"),("other","tab"),"old")["state_mode"],"full")
        self.assertEqual(browser_delta.diff_payload(self.payload("new"),("owner","other"),"old")["state_mode"],"full")
    def test_modal_change_returns_full(self):
        key=("owner","tab");old=self.payload("old");browser_delta.diff_payload(old,key)
        new=self.payload("new");new["modal_scope"]={"active":True}
        self.assertEqual(browser_delta.diff_payload(new,key,"old")["state_mode"],"full")
    def test_truncated_scan_does_not_claim_removed(self):
        key=("owner","tab");browser_delta.diff_payload(self.payload("old"),key)
        new=self.payload("new");new["scan_complete"]=False
        self.assertEqual(browser_delta.diff_payload(new,key,"old")["state_mode"],"full")
