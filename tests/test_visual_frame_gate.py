from unittest import TestCase
from mcp_server import visual_frame_gate,tools_browser_agent as agent
class VisualFrameGateTests(TestCase):
    def setUp(self):visual_frame_gate._CACHE.clear()
    def test_reference_keeps_original_image_observation(self):
        k=("owner","tab")
        visual_frame_gate.remember(k,"first","a"*64,"first")
        visual_frame_gate.remember(k,"second","a"*64,"first")
        self.assertEqual(visual_frame_gate.previous(k,"second"),("a"*64,"first"))
        self.assertIsNone(visual_frame_gate.previous(("other","tab"),"first"))
    def test_js_uses_exact_digest_only_after_fresh_capture(self):
        script=agent._dom_capture_start_js("viewport",None,previous_digest="a"*64)
        self.assertIn("h2c(target,opts).then",script)
        self.assertIn('crypto.subtle.digest("SHA-256"',script)
        self.assertIn("digest===priorDigest",script)
        self.assertIn("frame_unchanged=true",script)
