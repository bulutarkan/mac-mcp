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
