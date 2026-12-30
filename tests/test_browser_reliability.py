import unittest
from mcp_server import tools_browser_agent as agent

class SafeActivationTests(unittest.TestCase):
    def candidate(self, **overrides):
        return {**{"tag":"button","role":"combobox","aria_label":"Open date picker","actionable":True,"element_id":"a"},**overrides}

    def test_rescue_only_exact_native_button_combobox(self):
        a={"type":"click"}
        row=self.candidate()
        self.assertEqual(agent._unique_button_activation_rescue(a,"Open date picker","button",None,{"matches":[row]})["element_id"],"a")
        for wrong in (self.candidate(tag="div"), self.candidate(role="textbox"),self.candidate(actionable=False),
                      self.candidate(aria_label="Other date picker"),self.candidate(modal_scope="outside")):
            self.assertIsNone(agent._unique_button_activation_rescue(a,"Open date picker","button",None,{"matches":[wrong]}))
        self.assertIsNone(agent._unique_button_activation_rescue(a,"Open date picker","button",None,{"matches":[row,self.candidate(element_id="b")]}))
        self.assertIsNone(agent._unique_button_activation_rescue(a,"Open date picker","button",None,{"matches":[row],"matches_truncated":True}))
        self.assertIsNone(agent._unique_button_activation_rescue({"type":"type"},"Open date picker","button",None,{"matches":[row]}))
        self.assertIsNone(agent._unique_button_activation_rescue(a,"Delete account","button",None,{"matches":[self.candidate(aria_label="Delete account")]}))

    def test_equal_search_fields_must_be_disambiguated_by_placeholder(self):
        rows=[self.candidate(element_id="a",role="textbox",tag="input",aria_label="Ara",placeholder="Try searching Explorations"),
              self.candidate(element_id="b",role="textbox",tag="input",aria_label="Ara",placeholder="Arayın…")]
        self.assertEqual(len(agent._exact_target_collision({"type":"type"},"Ara",None,rows)),2)
        self.assertEqual(agent._exact_target_collision({"type":"type"},"Arayın…",None,rows),[])

    def test_own_control_name_beats_context_category_match(self):
        rows=[{"element_id":"wrong", "text":"Dil (Platform / cihaz)", "actionable":True},
              {"element_id":"right", "text":"Platform (Platform / cihaz)", "actionable":True}]
        self.assertEqual(agent._own_name_priority(rows,"Platform",None),[rows[1]])

    def test_only_verified_prior_option_can_authorize_popup_escape(self):
        prev={"ok":True,"type":"click","verification":"state_changed","resolved_target":{"role":"option","element_id":"opt"}}
        failed={"ok":False,"error":"element_not_ready","reason_code":"ELEMENT_OCCLUDED"}
        self.assertEqual(agent._selected_popup_candidate(prev,failed),"opt")
        for value in ({"ok":False},{"verification":"dom_mutated"},{"type":"type"},{"resolved_target":{"role":"button","element_id":"opt"}}):
            self.assertIsNone(agent._selected_popup_candidate({**prev,**value},failed))
        self.assertIsNone(agent._selected_popup_candidate(prev,{**failed,"reason_code":"ELEMENT_OUTSIDE_MODAL_SCOPE"}))

    def test_ready_requires_explicit_selector_and_bounded_timeout(self):
        self.assertIsNone(agent._content_ready_problem({"selector":"h1","text":"Expected","timeout_s":3}))
        for bad in ({},{"selector":""},{"selector":"h1","timeout_s":99},{"selector":"h1","text":{}},
                    {"selector":"h1","unexpected":"x"}):
            self.assertIsNotNone(agent._content_ready_problem(bad))
