"""Synthetic tests for per-tab admission deadlines; no real browser is used."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
import time
import unittest
from pathlib import Path

from fastapi import HTTPException
from mcp_server.chrome_background_bridge import ChromeBackgroundBridge, EXPECTED_COMPANION_FEATURES

ROOT = Path(__file__).resolve().parents[1]
BACKGROUND = ROOT / "menu_app/ChromeVisualCompanion/background.js"
HARNESS = ROOT / "tests/fixtures/chrome_queue_admission.js"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ChromeQueueAdmissionWorkerTests(unittest.TestCase):
    def test_synthetic_admission_and_evaluation(self) -> None:
        proc = subprocess.run(
            ["node", str(HARNESS), str(BACKGROUND)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("11/11 synthetic queue/evaluate tests PASS", proc.stdout)


class Socket:
 def __init__(self,b):self.b=b;self.calls=[];self.error=None;self.reply=True
 async def send_json(self,m):
  self.calls.append(dict(m))
  if not self.reply:return
  data={"type":"result","request_id":m["request_id"],"ok":not self.error,"result":"fixture"}
  if self.error:data["error"]=self.error
  self.b.handle_message(data)
 async def close(self,**kwargs):pass
class ChromeQueueAdmissionBridgeTests(unittest.TestCase):
 def setUp(self):
  self.loop=asyncio.new_event_loop()
  self.th=threading.Thread(target=self.loop.run_forever,daemon=True);self.th.start()
  self.b=ChromeBackgroundBridge();self.s=Socket(self.b)
  self.b._attach(self.s,self.loop,sorted(EXPECTED_COMPANION_FEATURES),"fixture")
 def tearDown(self):
  self.loop.call_soon_threadsafe(self.loop.stop);self.th.join(2);self.loop.close()
 def test_deadline_for_tab_request(self):
  start=time.time()
  self.assertEqual(self.b.request_execute_js(71,"1",timeout_s=2),"fixture")
  msg=self.s.calls[-1];self.assertIsInstance(msg.get("deadline_unix_ms"),int)
  self.assertGreaterEqual(msg["deadline_unix_ms"],int((start+1.6)*1000))
  self.assertLessEqual(msg["deadline_unix_ms"],int((time.time()+1.8)*1000))
 def test_open_tab_legacy_wire_format(self):
  self.b._request("open_tab",{"url":"https://example.invalid"},timeout_s=2)
  self.assertNotIn("deadline_unix_ms",self.s.calls[-1])
 def test_queue_rejection_nonretryable(self):
  for error in ("chrome_tab_queue_deadline_expired","chrome_execute_js_deadline_before_dispatch","chrome_tab_queue_stale_connection"):
   self.s.error=error
   with self.assertRaises(HTTPException) as e:self.b.request_execute_js(71,"1",timeout_s=2)
   self.assertEqual(e.exception.detail["error"],error)
   self.assertIs(e.exception.detail["retryable"],False)
   self.assertIs(e.exception.detail["outcome_unknown"],False)
   self.assertEqual(self.b._pending,{})
 def test_dialog_contract_unchanged(self):
  self.s.error="browser_dialog_open"
  with self.assertRaises(HTTPException) as e:self.b.request_execute_js(71,"1",timeout_s=2)
  self.assertFalse(e.exception.detail["retryable"])
  self.assertNotIn("outcome_unknown",e.exception.detail)
 def test_invalid_timeout_never_registers_pending_or_sends(self):
  for value in (float("inf"),float("-inf"),float("nan"),1e308,"invalid"):
   with self.assertRaises(HTTPException) as e:self.b.request_execute_js(71,"1",timeout_s=value)
   self.assertEqual(e.exception.detail["error"],"invalid_chrome_rpc_timeout")
   self.assertEqual(self.b._pending,{})
   self.assertEqual(self.s.calls,[])
 def test_oversized_finite_timeout_no_reply_never_dispatches(self):
  self.s.reply=False
  oversized=threading.TIMEOUT_MAX+1.0
  self.assertGreater(oversized,threading.TIMEOUT_MAX)
  for kind,payload in (("execute_js",{"chrome_tab_id":71,"js":"1"}),("open_tab",{"url":"https://example.invalid"})):
   with self.subTest(kind=kind):
    with self.assertRaises(HTTPException) as e:
     self.b._request(kind,payload,timeout_s=oversized)
    self.assertEqual(e.exception.detail["error"],"invalid_chrome_rpc_timeout")
    self.assertFalse(e.exception.detail["retryable"])
    self.assertEqual(self.b._pending,{})
    self.assertEqual(self.s.calls,[])
 def test_valid_platform_limit_with_immediate_reply(self):
  self.assertEqual(self.b.request_execute_js(71,"1",timeout_s=threading.TIMEOUT_MAX),"fixture")
  self.assertEqual(len(self.s.calls),1)
  self.assertEqual(self.b._pending,{})
 def test_timeout_normalized_once(self):
  class Once:
   def __init__(self):self.calls=0
   def __float__(self):
    self.calls+=1
    if self.calls!=1:raise AssertionError("timeout converted twice")
    return 2.0
  timeout=Once()
  self.assertEqual(self.b.request_execute_js(71,"1",timeout_s=timeout),"fixture")
  self.assertEqual(timeout.calls,1)
  self.assertEqual(self.b._pending,{})
