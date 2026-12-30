from __future__ import annotations
import unittest
from unittest.mock import patch
from mcp_server import tools_ui

FRAME={"x":0,"y":0,"width":100,"height":200}
class ScreenCaptureKitTests(unittest.TestCase):
    def test_targeted_fast_path_uses_resolved_pid_and_frame(self):
        with patch.object(tools_ui,"_resolve_native_window_id",return_value=(7,None,{"frame":FRAME})), \
             patch.object(tools_ui.screen_capture_kit,"enabled",return_value=True), \
             patch.object(tools_ui.screen_capture_kit,"capture",return_value=(b"jpeg","",{"output_width":100,"output_height":200})) as cap, \
             patch.object(tools_ui.tempfile,"mkstemp") as temp:
            data,error,meta=tools_ui._capture_window(5,{"position":FRAME},3)
        self.assertEqual(data,b"jpeg")
        self.assertIsNone(error)
        self.assertEqual(meta["capture_method"],"screen_capture_kit")
        self.assertEqual(cap.call_args.args[:3],(5,7,FRAME))
        temp.assert_not_called()
    def test_changed_target_fails_closed_without_legacy_capture(self):
        with patch.object(tools_ui,"_resolve_native_window_id",return_value=(7,None,{"frame":FRAME})), \
             patch.object(tools_ui.screen_capture_kit,"enabled",return_value=True), \
             patch.object(tools_ui.screen_capture_kit,"capture",return_value=(None,"SCK_TARGET_CHANGED",{})), \
             patch.object(tools_ui.tempfile,"mkstemp") as temp:
            data,error,_=tools_ui._capture_window(5,{"position":FRAME},3)
        self.assertIsNone(data)
        self.assertEqual(error,"SCK_TARGET_CHANGED")
        temp.assert_not_called()
    def test_fallback_rechecks_window_identity(self):
        with patch.object(tools_ui,"_resolve_native_window_id",side_effect=[(7,None,{"frame":FRAME}),(8,None,{"frame":FRAME})]), \
             patch.object(tools_ui.screen_capture_kit,"enabled",return_value=True), \
             patch.object(tools_ui.screen_capture_kit,"capture",return_value=(None,"SCK_CAPTURE_FAILED",{})), \
             patch.object(tools_ui.tempfile,"mkstemp") as temp:
            data,error,_=tools_ui._capture_window(5,{"position":FRAME},3)
        self.assertIsNone(data)
        self.assertEqual(error,"WINDOW_CAPTURE_TARGET_CHANGED")
        temp.assert_not_called()
