'use strict';

try { importScripts('bridge_config.js'); } catch (_) {}

const CONFIG = globalThis.MAC_MCP_CHROME_BRIDGE || {};
const PORT = Number(CONFIG.port || 0);
const TOKEN = String(CONFIG.token || '');
const RECONNECT_MS = Math.max(250, Math.min(Number(CONFIG.reconnect_ms || 1000), 10000));
// While the server is down, wait longer after each failed attempt, up to the alarm period.
const MAX_RECONNECT_MS = 30000;
// Capabilities the server may rely on; an older companion simply does not list them.
const FEATURES = ['dialogs', 'gestures', 'alarm_reconnect', 'tab_queue', 'dialog_memory', 'dialog_session_hold', 'keys', 'frames', 'open_window', 'open_tab_window', 'print_pdf'];
const MAX_GESTURE_STEPS = 80;
const DIALOG_TEXT_LIMIT = 300;
let socket = null;
let reconnectTimer = null;
let pingTimer = null;
let failedAttempts = 0;
// When the server last answered on the current socket, and when that socket was opened. A socket that
// stays OPEN or CONNECTING on this side after the server lost it would otherwise block every reconnect.
let lastHeardAt = 0;
let socketStartedAt = 0;
const STALE_MS = 30000;
const CONNECTING_MS = 10000;

function socketAlive() {
  if (!socket) return false;
  if (socket.readyState === WebSocket.OPEN) return Date.now() - lastHeardAt < STALE_MS;
  if (socket.readyState === WebSocket.CONNECTING) return Date.now() - socketStartedAt < CONNECTING_MS;
  return false;
}

// Lifecycle notes that survive worker restarts and ride along with hello, so the server log shows
// why the companion went quiet (woken or not, attempts skipped, close codes).
const DIAG_KEY = 'mac_mcp_bridge_diag';
let diagChain = Promise.resolve();

function note(event, detail) {
  if (!chrome.storage || !chrome.storage.local) return;
  const entry = Object.assign({t: Date.now(), e: String(event).slice(0, 16)}, detail || {});
  diagChain = diagChain.then(() => chrome.storage.local.get(DIAG_KEY)).then((stored) => {
    const list = Array.isArray(stored && stored[DIAG_KEY]) ? stored[DIAG_KEY] : [];
    list.push(entry);
    return chrome.storage.local.set({[DIAG_KEY]: list.slice(-40)});
  }).catch(() => {});
}

function recentNotes() {
  return diagChain.then(() => chrome.storage.local.get(DIAG_KEY))
    .then((stored) => (Array.isArray(stored && stored[DIAG_KEY]) ? stored[DIAG_KEY] : []))
    .catch(() => []);
}

function clearTimers() {
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = null;
  if (pingTimer) clearInterval(pingTimer);
  pingTimer = null;
}

function reconnectDelay() {
  const ceiling = Math.min(RECONNECT_MS * 2 ** Math.min(failedAttempts, 10), MAX_RECONNECT_MS);
  // Jitter keeps several Chrome profiles from retrying in lockstep.
  return Math.round(ceiling * (0.5 + Math.random() * 0.5));
}

function scheduleReconnect() {
  if (!PORT || !TOKEN || reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect('timer');
  }, reconnectDelay());
}

function send(payload) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(payload));
  return true;
}

// A new window that does not bring Chrome to the front: Chrome activates itself for every
// window opened from outside (AppleScript, --new-window, a cold launch), which on macOS
// also switches the person's display to that window's desktop.
async function handleOpenWindow(message) {
  const requestId = String(message.request_id || '');
  const url = String(message.url || '');
  if (!requestId || (url && !/^https?:\/\//i.test(url))) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_request'});
    return;
  }
  try {
    const win = await chrome.windows.create({url: url || undefined, focused: false, type: 'normal'});
    const tab = win && Array.isArray(win.tabs) ? win.tabs[0] : null;
    send({
      type: 'result', request_id: requestId, ok: true,
      chrome_window_id: win.id, chrome_tab_id: tab ? tab.id : null, focused: win.focused === true,
      url: (tab && (tab.pendingUrl || tab.url)) || url
    });
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false,
      error: 'chrome_windows_create_failed', message: String(error && error.message || error || 'unknown')
    });
  }
}

async function handleOpenTab(message) {
  const requestId = String(message.request_id || '');
  const url = String(message.url || '');
  if (!requestId || !/^https?:\/\//i.test(url)) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_request'});
    return;
  }
  try {
    let win = null;
    const wanted = message.window_id;
    if (Number.isInteger(wanted)) {
      // The window Mac MCP asked for (its AppleScript id is this id), never another one in its place.
      try { win = await chrome.windows.get(wanted); } catch (_) {}
      if (!win || win.type !== 'normal') {
        send({type: 'result', request_id: requestId, ok: false, error: 'chrome_window_not_found', message: 'The requested Chrome window is not open.'});
        return;
      }
    } else {
      try {
        win = await chrome.windows.getLastFocused({windowTypes: ['normal']});
      } catch (_) {}
    }
    if (!win || !Number.isInteger(win.id) || win.id < 0) {
      send({type: 'result', request_id: requestId, ok: false, error: 'no_normal_chrome_window', message: 'Chrome has no normal window available for background work.'});
      return;
    }
    const tab = await chrome.tabs.create({url, active: false, windowId: win.id});
    if (tab.active === true) {
      try { await chrome.tabs.remove(tab.id); } catch (_) {}
      send({type: 'result', request_id: requestId, ok: false, error: 'chrome_created_active_tab', message: 'Chrome unexpectedly activated the requested background tab.'});
      return;
    }
    send({
      type: 'result', request_id: requestId, ok: true,
      chrome_tab_id: tab.id, chrome_window_id: tab.windowId,
      index: tab.index, active: false, url: tab.url || url
    });
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false,
      error: 'chrome_tabs_create_failed', message: String(error && error.message || error || 'unknown')
    });
  }
}


// Tabs this companion currently holds a debugger session on.
const ourSessions = new Set();
// One operation per tab at a time: a new request waits until the previous one has detached,
// so it never meets this companion's own session ("Another debugger is already attached").
const tabQueues = new Map();

// Deadlines are admission limits, NOT cancellation of an already-dispatched RPC.
function makeTabAdmission(message, isCurrent) {
  const d = message.deadline_unix_ms;
  const wall = typeof d === 'number' && Number.isFinite(d) ? d : null;
  const mono = wall === null ? null : performance.now() + Math.max(0, wall - Date.now());
  function blocked() {
    if (!isCurrent()) return 'chrome_tab_queue_stale_connection';
    if (wall !== null && (Date.now() >= wall || performance.now() >= mono))
      return 'chrome_tab_queue_deadline_expired';
    return null;
  }
  function refuse(reason, beforeEvaluation = false) {
    // Never send a queued result to a replacement websocket.
    if (!isCurrent()) return;
    if (beforeEvaluation && reason === 'chrome_tab_queue_deadline_expired')
      reason = 'chrome_execute_js_deadline_before_dispatch';
    send({type: 'result', request_id: String(message.request_id || ''), ok: false,
      error: reason, retryable: false, outcome_unknown: false,
      message: beforeEvaluation ? 'The requested JavaScript was not dispatched. Inspect the target before a fresh request.' :
        'Queued operation was not dispatched. Inspect the target before a fresh request.'});
  }
  return {blocked, refuse, delay: wall === null ? null : Math.max(0, mono - performance.now())};
}

function cleanTabQueue(tabId, queue) {
  if (!queue.running && !queue.waiting.length && tabQueues.get(tabId) === queue)
    tabQueues.delete(tabId);
}

function drainTabQueue(tabId, queue) {
  if (queue.running) return;
  while (queue.waiting.length) {
    const job = queue.waiting.shift();
    if (job.phase !== 'queued') continue;
    const reason = job.admission && job.admission.blocked();
    if (reason) { job.cancel(reason); continue; }
    queue.running = true;
    // Keep the exclusive slot until the actual handler settles, including its finally block.
    // In particular, never race Runtime.evaluate against a timer and detach early.
    Promise.resolve().then(() => {
      if (job.phase !== 'queued') return;
      const error = job.admission && job.admission.blocked();
      if (error) { job.cancel(error); return; }
      job.phase = 'running';
      if (job.timer !== undefined) clearTimeout(job.timer);
      return job.work();
    }).then(job.resolve, job.reject).finally(() => {
      queue.running = false;
      drainTabQueue(tabId, queue);
    });
    return;
  }
  cleanTabQueue(tabId, queue);
}

function withTab(tabId, work, admission = null) {
  let queue = tabQueues.get(tabId);
  if (!queue) { queue = {running: false, waiting: []}; tabQueues.set(tabId, queue); }
  const done = new Promise((resolve, reject) => {
    const job = {phase: 'queued', timer: undefined, work, admission, resolve, reject};
    job.cancel = (reason) => {
      if (job.phase !== 'queued') return;
      job.phase = 'cancelled';
      if (job.timer !== undefined) clearTimeout(job.timer);
      const index = queue.waiting.indexOf(job);
      if (index >= 0) queue.waiting.splice(index, 1);
      try { if (admission) admission.refuse(reason); } catch (_) {}
      resolve();
      cleanTabQueue(tabId, queue);
    };
    const reason = admission && admission.blocked();
    if (reason) { job.cancel(reason); return; }
    queue.waiting.push(job);
    // Expired waiters are removed even if a predecessor never settles.
    if (admission && admission.delay !== null && admission.delay <= 2147483647)
      job.timer = setTimeout(() => job.cancel('chrome_tab_queue_deadline_expired'), admission.delay);
    drainTabQueue(tabId, queue);
  });
  // Callers deliberately dispatch with void; prevent an unhandled rejection.
  done.catch(() => {});
  return done;
}

function debuggerAttach(target) {
  return new Promise((resolve, reject) => {
    chrome.debugger.attach(target, '1.3', () => {
      const err = chrome.runtime.lastError;
      if (!err) { ourSessions.add(target.tabId); resolve(); return; }
      const text = String(err.message || 'debugger_attach_failed');
      // Our own session survived an earlier call (e.g. a detach that a dialog held up): reuse it.
      if (/already attached/i.test(text) && ourSessions.has(target.tabId)) resolve();
      else reject(new Error(text));
    });
  });
}

function debuggerDetach(target) {
  // A session held for an unanswered dialog stays; detaching it would lose the dialog.
  if (heldSessions.has(target.tabId)) return Promise.resolve();
  return new Promise((resolve) => {
    // A tab showing a native dialog can hold a detach; never let that block the next request.
    const timer = setTimeout(resolve, 1500);
    chrome.debugger.detach(target, () => {
      void chrome.runtime.lastError;
      ourSessions.delete(target.tabId);
      clearTimeout(timer);
      resolve();
    });
  });
}

chrome.debugger.onDetach.addListener((source) => {
  if (source && source.tabId != null) { ourSessions.delete(source.tabId); releaseSession(source.tabId); }
});
chrome.tabs.onRemoved.addListener((tabId) => releaseSession(tabId));

function debuggerCommand(target, method, params) {
  return new Promise((resolve, reject) => {
    chrome.debugger.sendCommand(target, method, params || {}, (result) => {
      const err = chrome.runtime.lastError;
      if (err) reject(new Error(err.message || 'debugger_command_failed'));
      else resolve(result || {});
    });
  });
}

// Dialogs seen and not yet answered, per tab. Chrome does not repeat the opening event to a
// new session, so later calls probe briefly instead of hanging behind the dialog.
const openDialogs = new Map();
const DIALOG_PROBE_MS = 700;
// Only the debugger session that saw a dialog open can answer it, so that session stays
// attached until the dialog is answered, the tab goes away, or this cap passes.
const DIALOG_SESSION_CAP_MS = 30 * 60 * 1000;
const heldSessions = new Map();

function holdSession(tabId, params) {
  openDialogs.set(tabId, params);
  if (heldSessions.has(tabId)) return;
  heldSessions.set(tabId, setTimeout(() => {
    heldSessions.delete(tabId);
    openDialogs.delete(tabId);
    void debuggerDetach({tabId});
  }, DIALOG_SESSION_CAP_MS));
}

function releaseSession(tabId) {
  const timer = heldSessions.get(tabId);
  if (timer) clearTimeout(timer);
  heldSessions.delete(tabId);
  openDialogs.delete(tabId);
}

function enablePage(target) {
  // Bounded: a page held by a dialog must not stall the request before it can be reported.
  return Promise.race([
    debuggerCommand(target, 'Page.enable', {}).catch(() => {}),
    new Promise((resolve) => setTimeout(resolve, 500))
  ]);
}

async function resolveFrame(target, selector) {
  // Finds one child frame whose URL contains the selector and returns where to evaluate in it:
  // a same-process frame's default Runtime context, or a cross-site (out-of-process) frame's session.
  const needle = String(selector || '').toLowerCase();
  const contexts = [];
  const attached = [];
  const listener = (source, method, params) => {
    if (!source || source.tabId !== target.tabId) return;
    if (method === 'Runtime.executionContextCreated' && !source.sessionId) contexts.push(params.context || {});
    if (method === 'Target.attachedToTarget') attached.push(params || {});
  };
  chrome.debugger.onEvent.addListener(listener);
  let tree = null;
  try {
    await debuggerCommand(target, 'Runtime.enable', {});
    tree = await debuggerCommand(target, 'Page.getFrameTree', {});
    await debuggerCommand(target, 'Target.setAutoAttach', {autoAttach: true, waitForDebuggerOnStart: false, flatten: true});
    await new Promise((resolve) => setTimeout(resolve, 200));
  } finally {
    chrome.debugger.onEvent.removeListener(listener);
  }
  const frames = [];
  (function walk(node) {
    if (!node) return;
    if (node.frame && node.frame.parentId) frames.push({id: node.frame.id, url: String(node.frame.url || '')});
    (node.childFrames || []).forEach(walk);
  })(tree && tree.frameTree);
  const remote = attached.filter((item) => item.targetInfo && item.targetInfo.type === 'iframe')
    .map((item) => ({sessionId: item.sessionId, url: String(item.targetInfo.url || ''), frameId: item.targetInfo.targetId}));
  const remoteIds = new Set(remote.map((item) => item.frameId));
  const candidates = remote.filter((item) => item.url.toLowerCase().includes(needle))
    .concat(frames.filter((item) => !remoteIds.has(item.id) && item.url.toLowerCase().includes(needle)));
  if (candidates.length !== 1) {
    const known = remote.map((item) => item.url).concat(frames.filter((item) => !remoteIds.has(item.id)).map((item) => item.url));
    const error = new Error(candidates.length ? 'frame_ambiguous' : 'frame_not_found');
    error.frames = known.slice(0, 10).map((url) => url.slice(0, 200));
    throw error;
  }
  const pick = candidates[0];
  if (pick.sessionId) return {evalTarget: {tabId: target.tabId, sessionId: pick.sessionId}, url: pick.url, process: 'out_of_process'};
  const context = contexts.find((ctx) => ctx.auxData && ctx.auxData.frameId === pick.id && ctx.auxData.isDefault);
  if (!context) {
    const error = new Error('frame_context_unavailable');
    error.frames = [pick.url.slice(0, 200)];
    throw error;
  }
  return {evalTarget: target, contextId: context.id, url: pick.url, process: 'same_process'};
}

function dialogWatcher(tabId) {
  // Resolves when the page shows (or already shows) a native alert/confirm/prompt/beforeunload dialog.
  let listener = null;
  const promise = new Promise((resolve) => {
    listener = (source, method, params) => {
      if (source.tabId === tabId && method === 'Page.javascriptDialogOpening') resolve(params || {});
    };
    chrome.debugger.onEvent.addListener(listener);
  });
  return {promise, stop: () => { if (listener) chrome.debugger.onEvent.removeListener(listener); }};
}

function dialogResult(requestId, tabId, params) {
  return {
    type: 'result', request_id: requestId, ok: false, error: 'browser_dialog_open', chrome_tab_id: tabId,
    message: 'A native browser dialog is open on this tab; nothing else can run until it is answered.',
    dialog: {
      dialog_type: String(params.type || 'alert'),
      message: String(params.message || '').slice(0, DIALOG_TEXT_LIMIT),
      default_prompt: String(params.defaultPrompt || '').slice(0, DIALOG_TEXT_LIMIT),
      url: String(params.url || '').slice(0, 500)
    }
  };
}

async function handleExecuteJs(message, admission = null) {
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  const js = String(message.js || '');
  if (!requestId || !Number.isInteger(tabId) || tabId < 0 || !js || js.length > 8000000) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_execute_js_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  let keepSession = false;
  const watcher = dialogWatcher(tabId);
  function refusedBeforeEvaluation() {
    const reason = admission && admission.blocked();
    if (!reason) return false;
    admission.refuse(reason, true);
    return true;
  }
  try {
    if (refusedBeforeEvaluation()) return;
    const tab = await chrome.tabs.get(tabId);
    if (refusedBeforeEvaluation()) return;
    if (tab.active === true) { /* active is allowed; transport itself never activates it */ }
    await debuggerAttach(target);
    attached = true;
    if (refusedBeforeEvaluation()) return;
    // Page.enable also reports a dialog that was already open before we attached.
    await enablePage(target);
    if (refusedBeforeEvaluation()) return;
    const known = openDialogs.get(tabId);
    if (known) {
      // A trivial script answers at once unless the dialog still blocks the page.
      const probe = debuggerCommand(target, 'Runtime.evaluate', {expression: '1', returnByValue: true});
      const state = await Promise.race([
        probe.then(() => 'clear', () => 'clear'),
        watcher.promise.then(() => 'blocked'),
        new Promise((resolve) => setTimeout(() => resolve('blocked'), DIALOG_PROBE_MS))
      ]);
      if (state === 'blocked') { keepSession = true; send(dialogResult(requestId, tabId, known)); return; }
      releaseSession(tabId);
    }
    let evalTarget = target;
    const evalParams = {expression: js, returnByValue: true, awaitPromise: true, userGesture: false};
    let frameInfo = null;
    if (typeof message.frame === 'string' && message.frame) {
      try {
        const resolved = await resolveFrame(target, message.frame);
        evalTarget = resolved.evalTarget;
        if (resolved.contextId != null) evalParams.contextId = resolved.contextId;
        frameInfo = {url: resolved.url.slice(0, 500), process: resolved.process};
      } catch (error) {
        const code = String(error && error.message || 'frame_not_found');
        send({
          type: 'result', request_id: requestId, ok: false,
          error: /^frame_/.test(code) ? code : 'frame_resolution_failed',
          message: /^frame_/.test(code) ? 'No single child frame matches that frame selector.' : code,
          frames: error && error.frames ? error.frames : []
        });
        return;
      }
    }
    if (refusedBeforeEvaluation()) return;
    const evaluation = debuggerCommand(evalTarget, 'Runtime.evaluate', evalParams).then((out) => ({out}));
    const first = await Promise.race([evaluation, watcher.promise.then((dialog) => ({dialog}))]);
    if (first.dialog) {
      evaluation.catch(() => {});
      keepSession = true;
      holdSession(tabId, first.dialog);
      send(dialogResult(requestId, tabId, first.dialog));
      return;
    }
    const out = first.out;
    if (out.exceptionDetails) {
      const detail = out.exceptionDetails.exception && out.exceptionDetails.exception.description;
      throw new Error(detail || out.exceptionDetails.text || 'runtime_evaluate_failed');
    }
    const remote = out.result || {};
    let value = remote.value;
    if (value === undefined || value === null) value = '';
    else if (typeof value === 'object') value = JSON.stringify(value);
    else value = String(value);
    send({type: 'result', request_id: requestId, ok: true, result: value, chrome_tab_id: tabId, frame: frameInfo});
  } catch (error) {
    send({type: 'result', request_id: requestId, ok: false, error: 'chrome_debugger_evaluate_failed', message: String(error && error.message || error || 'unknown')});
  } finally {
    watcher.stop();
    if (attached && !keepSession) { try { await debuggerDetach(target); } catch (_) {} }
  }
}

async function handleDialog(message) {
  // Answers an open dialog only on an explicit accept/dismiss decision from the caller.
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  if (!requestId || !Number.isInteger(tabId) || tabId < 0 || typeof message.accept !== 'boolean') {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_dialog_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  const watcher = dialogWatcher(tabId);
  try {
    await chrome.tabs.get(tabId);
    await debuggerAttach(target);
    attached = true;
    await enablePage(target);
    const seen = await Promise.race([watcher.promise, new Promise((resolve) => setTimeout(() => resolve(null), 400))]);
    const params = {accept: message.accept};
    if (typeof message.prompt_text === 'string') params.promptText = message.prompt_text.slice(0, 2000);
    await debuggerCommand(target, 'Page.handleJavaScriptDialog', params);
    const answered = seen || openDialogs.get(tabId) || null;
    releaseSession(tabId);
    send({
      type: 'result', request_id: requestId, ok: true, chrome_tab_id: tabId, accepted: message.accept,
      dialog: answered ? {
        dialog_type: String(answered.type || answered.dialog_type || ''),
        message: String(answered.message || '').slice(0, DIALOG_TEXT_LIMIT)
      } : null
    });
  } catch (error) {
    const text = String(error && error.message || error || 'unknown');
    if (/no dialog/i.test(text)) releaseSession(tabId);
    send({
      type: 'result', request_id: requestId, ok: false,
      error: /no dialog/i.test(text) ? 'no_dialog_open' : 'chrome_dialog_failed', message: text
    });
  } finally {
    watcher.stop();
    if (attached) { try { await debuggerDetach(target); } catch (_) {} }
  }
}

async function handleGesture(message) {
  // A trusted pointer sequence (hover, drag); the button is always released, even on failure.
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  const steps = Array.isArray(message.steps) ? message.steps : [];
  const valid = steps.length > 0 && steps.length <= MAX_GESTURE_STEPS && steps.every((step) => step && (
    (['move', 'down', 'up'].includes(step.type) && Number.isFinite(Number(step.x)) && Number.isFinite(Number(step.y))
      && Number(step.x) >= 0 && Number(step.y) >= 0)
    || (step.type === 'key' && typeof step.key === 'string' && step.key.length > 0 && step.key.length <= 32)));
  if (!requestId || !Number.isInteger(tabId) || tabId < 0 || !valid) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_gesture_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  let pressed = null;
  let done = 0;
  try {
    await chrome.tabs.get(tabId);
    await debuggerAttach(target);
    attached = true;
    await debuggerCommand(target, 'Emulation.setFocusEmulationEnabled', {enabled: true});
    for (const step of steps) {
      const x = Number(step.x), y = Number(step.y);
      if (step.type === 'key') {
        // Trusted key press for canvas apps; text makes printable keys produce input.
        const key = String(step.key), code = String(step.code || ''), keyCode = Number(step.key_code || 0);
        const modifiers = Math.max(0, Math.min(Number(step.modifiers || 0), 15));
        const text = typeof step.text === 'string' ? step.text.slice(0, 4) : '';
        await debuggerCommand(target, 'Input.dispatchKeyEvent', {
          type: text ? 'keyDown' : 'rawKeyDown', key, code, windowsVirtualKeyCode: keyCode, modifiers, text
        });
        await debuggerCommand(target, 'Input.dispatchKeyEvent', {
          type: 'keyUp', key, code, windowsVirtualKeyCode: keyCode, modifiers
        });
        done += 1;
        continue;
      }
      if (step.type === 'move') {
        await debuggerCommand(target, 'Input.dispatchMouseEvent', {
          type: 'mouseMoved', x, y, button: pressed ? 'left' : 'none', buttons: pressed ? 1 : 0, pointerType: 'mouse'
        });
      } else if (step.type === 'down') {
        await debuggerCommand(target, 'Input.dispatchMouseEvent', {
          type: 'mousePressed', x, y, button: 'left', buttons: 1, clickCount: 1, pointerType: 'mouse'
        });
        pressed = {x, y};
      } else {
        await debuggerCommand(target, 'Input.dispatchMouseEvent', {
          type: 'mouseReleased', x, y, button: 'left', buttons: 0, clickCount: 1, pointerType: 'mouse'
        });
        pressed = null;
      }
      done += 1;
      const delay = Math.max(0, Math.min(Number(step.delay_ms || 0), 1000));
      if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
    }
    send({type: 'result', request_id: requestId, ok: true, chrome_tab_id: tabId, steps_done: done});
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false, error: 'chrome_gesture_failed', steps_done: done,
      message: String(error && error.message || error || 'unknown')
    });
  } finally {
    if (attached) {
      if (pressed) {
        try {
          await debuggerCommand(target, 'Input.dispatchMouseEvent', {
            type: 'mouseReleased', x: pressed.x, y: pressed.y, button: 'left', buttons: 0, clickCount: 1, pointerType: 'mouse'
          });
        } catch (_) {}
      }
      try { await debuggerCommand(target, 'Emulation.setFocusEmulationEnabled', {enabled: false}); } catch (_) {}
      try { await debuggerDetach(target); } catch (_) {}
    }
  }
}


async function handleDispatchMouse(message) {
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  const x = Number(message.x);
  const y = Number(message.y);
  const clickCount = Number(message.click_count) === 2 ? 2 : 1;
  if (!requestId || !Number.isInteger(tabId) || tabId < 0 || !Number.isFinite(x) || !Number.isFinite(y) || x < 0 || y < 0) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_dispatch_mouse_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  try {
    await chrome.tabs.get(tabId);
    await debuggerAttach(target);
    attached = true;
    await debuggerCommand(target, 'Emulation.setFocusEmulationEnabled', {enabled: true});
    await debuggerCommand(target, 'Input.dispatchMouseEvent', {
      type: 'mouseMoved', x, y, button: 'none', buttons: 0, pointerType: 'mouse'
    });
    for (let index = 1; index <= clickCount; index += 1) {
      await debuggerCommand(target, 'Input.dispatchMouseEvent', {
        type: 'mousePressed', x, y, button: 'left', buttons: 1, clickCount: index, pointerType: 'mouse'
      });
      await debuggerCommand(target, 'Input.dispatchMouseEvent', {
        type: 'mouseReleased', x, y, button: 'left', buttons: 0, clickCount: index, pointerType: 'mouse'
      });
    }
    send({type: 'result', request_id: requestId, ok: true, chrome_tab_id: tabId, dispatched: true, click_count: clickCount});
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false,
      error: 'chrome_dispatch_mouse_failed', message: String(error && error.message || error || 'unknown')
    });
  } finally {
    if (attached) {
      try { await debuggerCommand(target, 'Emulation.setFocusEmulationEnabled', {enabled: false}); } catch (_) {}
      try { await debuggerDetach(target); } catch (_) {}
    }
  }
}


async function handleSetFileInput(message) {
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  const selector = String(message.css_selector || '');
  const filePath = String(message.file_path || '');
  if (!requestId || !Number.isInteger(tabId) || tabId < 0 || !selector || selector.length > 10000 || !filePath || filePath.length > 4096 || filePath.includes('\0')) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_set_file_input_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  try {
    await chrome.tabs.get(tabId);
    await debuggerAttach(target);
    attached = true;
    const expression = `document.querySelector(${JSON.stringify(selector)})`;
    const lookup = await debuggerCommand(target, 'Runtime.evaluate', {
      expression, returnByValue: false, awaitPromise: false, userGesture: false
    });
    if (lookup.exceptionDetails) throw new Error(lookup.exceptionDetails.text || 'file_input_lookup_failed');
    const remote = lookup.result || {};
    if (!remote.objectId) throw new Error('file_input_not_found');
    await debuggerCommand(target, 'DOM.setFileInputFiles', {
      files: [filePath], objectId: remote.objectId
    });
    const verifyExpr = `(()=>{const el=document.querySelector(${JSON.stringify(selector)});const f=el&&el.files&&el.files[0];return f?JSON.stringify({count:el.files.length,name:f.name,size:f.size,lastModified:f.lastModified}):''})()`;
    const verify = await debuggerCommand(target, 'Runtime.evaluate', {
      expression: verifyExpr, returnByValue: true, awaitPromise: false, userGesture: false
    });
    if (verify.exceptionDetails) throw new Error(verify.exceptionDetails.text || 'file_input_verify_failed');
    const metadata = String((verify.result || {}).value || '');
    if (!metadata) throw new Error('file_input_not_set');
    send({type: 'result', request_id: requestId, ok: true, chrome_tab_id: tabId, metadata});
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false,
      error: 'chrome_set_file_input_failed', message: String(error && error.message || error || 'unknown')
    });
  } finally {
    if (attached) { try { await debuggerDetach(target); } catch (_) {} }
  }
}

// The tab as Chrome prints it, without a print dialog and without activating the tab (#137).
const PRINT_PDF_MAX_CHARS = 15000000;

async function handlePrintPdf(message) {
  const requestId = String(message.request_id || '');
  const tabId = Number(message.chrome_tab_id);
  if (!requestId || !Number.isInteger(tabId) || tabId < 0) {
    send({type: 'result', request_id: requestId, ok: false, error: 'invalid_print_pdf_request'});
    return;
  }
  const target = {tabId};
  let attached = false;
  try {
    await chrome.tabs.get(tabId);
    await debuggerAttach(target);
    attached = true;
    const out = await debuggerCommand(target, 'Page.printToPDF', {printBackground: true, preferCSSPageSize: true});
    const data = String(out.data || '');
    if (!data) throw new Error('empty_pdf');
    if (data.length > PRINT_PDF_MAX_CHARS) {
      send({type: 'result', request_id: requestId, ok: false, error: 'pdf_too_large', message: 'The PDF is larger than the bridge carries.'});
      return;
    }
    send({type: 'result', request_id: requestId, ok: true, chrome_tab_id: tabId, data});
  } catch (error) {
    send({
      type: 'result', request_id: requestId, ok: false,
      error: 'chrome_print_pdf_failed', message: String(error && error.message || error || 'unknown')
    });
  } finally {
    if (attached) { try { await debuggerDetach(target); } catch (_) {} }
  }
}

function connect(trigger) {
  const why = typeof trigger === 'string' ? trigger : 'event';
  if (!PORT || !TOKEN) { note('skip', {why, r: 'no_config'}); return; }
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    if (socketAlive()) {
      if (why !== 'alarm') note('skip', {why, r: socket.readyState === WebSocket.OPEN ? 'open' : 'connecting'});
      return;
    }
    // Open on this side, silent on the other: drop it and connect again now.
    note('stale', {why, state: socket.readyState});
    const old = socket;
    socket = null;
    clearTimers();
    try { old.close(); } catch (_) {}
  }
  // An alarm or page wake during a backoff wait leaves the retry to the pending timer.
  if (trigger !== 'timer' && reconnectTimer) note('skip', {why, r: 'backoff'});
  if (trigger !== 'timer' && reconnectTimer) return;
  clearTimers();
  note('connect', {why});
  const ws = new WebSocket(`ws://127.0.0.1:${PORT}/chrome-background-bridge`);
  let accepted = false;
  socket = ws;
  socketStartedAt = Date.now();
  ws.addEventListener('open', () => {
    lastHeardAt = Date.now();
    send({type: 'hello', token: TOKEN, features: FEATURES, version: chrome.runtime.getManifest().version});
    void recentNotes().then((notes) => { if (notes.length) send({type: 'diag', notes}); });
    // Chrome stops an idle extension worker even while this socket is open; an extension API call
    // every 20 seconds counts as activity and keeps the bridge alive between requests.
    pingTimer = setInterval(() => {
      if (!socketAlive()) { connect('stale'); return; }
      send({type: 'ping'});
      try { chrome.runtime.getPlatformInfo(() => void chrome.runtime.lastError); } catch (_) {}
    }, 20000);
  });
  ws.addEventListener('message', (event) => {
    if (socket === ws) lastHeardAt = Date.now();
    let message = null;
    try { message = JSON.parse(String(event.data || '')); } catch (_) { return; }
    // Only a server that accepted the token resets the backoff.
    if (message && message.type === 'hello_ack') { accepted = true; failedAttempts = 0; return; }
    if (message && message.type === 'open_tab') { void handleOpenTab(message); return; }
    if (message && message.type === 'open_window') { void handleOpenWindow(message); return; }
    const handlers = {
      execute_js: handleExecuteJs, dispatch_mouse: handleDispatchMouse, set_file_input: handleSetFileInput,
      handle_dialog: handleDialog, gesture: handleGesture, print_pdf: handlePrintPdf
    };
    const handler = message && handlers[message.type];
    if (handler) {
      const admission = makeTabAdmission(message, () => socket === ws && ws.readyState === WebSocket.OPEN);
      void withTab(Number(message.chrome_tab_id), () => handler(message, admission), admission);
    }
  });
  ws.addEventListener('close', (event) => {
    note('close', {code: event.code, clean: event.wasClean, accepted});
    // A socket already replaced (dropped as stale) must not stop its successor's timers.
    if (socket !== ws) return;
    socket = null;
    if (!accepted) failedAttempts += 1;
    clearTimers();
    scheduleReconnect();
  });
  ws.addEventListener('error', () => {
    note('error', {state: ws.readyState});
    try { ws.close(); } catch (_) {}
  });
}

note('worker_start');
chrome.runtime.onStartup.addListener(() => connect('startup'));
chrome.runtime.onInstalled.addListener(() => connect('installed'));
// A restarted server closes the socket while Chrome may have no page loading to wake this
// worker; a periodic alarm wakes it so it reconnects on its own.
if (chrome.alarms) {
  chrome.alarms.create('mac-mcp-reconnect', {periodInMinutes: 0.5});
  chrome.alarms.onAlarm.addListener((alarm) => { if (alarm && alarm.name === 'mac-mcp-reconnect') connect('alarm'); });
}
chrome.runtime.onMessage.addListener((message) => {
  if (message && message.type === 'mac_mcp_bridge_wake') connect('page');
});
connect('start');
