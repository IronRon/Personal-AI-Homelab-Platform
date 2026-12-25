"""Deterministic polling tests against the actual script, without a browser or network."""
import json
import shutil
import subprocess
from pathlib import Path

from django.test import SimpleTestCase


SCRIPT = Path(__file__).parent / 'static' / 'video_editor' / 'guided-status.js'
JSC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'


class GuidedStatusJavaScriptTests(SimpleTestCase):
    def test_polling_with_fake_dom_clock_and_fetch(self):
        node = shutil.which('node') or shutil.which('nodejs')
        runtime = node or (JSC if Path(JSC).is_file() else None)
        if not runtime:
            self.skipTest('No installed Node or JavaScriptCore runtime')
        harness = r"""
const check = (v, m) => { if (!v) throw new Error(m); };
class Element {
  constructor(id) {
    this.id = id; this.dataset = {}; this.hidden = false; this.children = [];
    this._text = ''; this.listeners = {}; this.value = ''; this.parent = null;
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text; }
  set innerHTML(value) { throw new Error('unsafe HTML insertion'); }
  replaceChildren(...children) { this.children = children; children.forEach(c => c.parent = this); }
  contains(element) {
    for (let e = element; e; e = e.parent) if (e === this) return true;
    return false;
  }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  querySelector(selector) { return selector === 'input[name="revision"]' ? this.revision : null; }
  removeAttribute(name) { if (name === 'value') this.value = ''; }
}
function fixture(withDecision = false, initial = 'running', settlesOnAbort = false) {
  const ids = ['guided-status', 'guided-status-text', 'guided-status-live', 'guided-progress',
    'guided-progress-label', 'guided-status-error', 'guided-warnings', 'guided-warnings-list',
    'guided-phases', 'guided-controls-notice', 'guided-decision-notice', 'guided-download',
    'guided-tracks', 'guided-cancel'];
  const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
  elements['guided-status'].dataset = {statusUrl: '/status', state: initial};
  elements['guided-cancel'].revision = {value: '1'};
  if (withDecision) {
    elements['guided-decision'] = new Element('guided-decision');
    elements['guided-decision'].revision = {value: '1'};
  }
  let time = 0, next = 1;
  const timers = new Map(), requests = [], handlers = {};
  globalThis.document = {
    hidden: false, activeElement: null,
    getElementById: id => elements[id] || null,
    createElement: tag => new Element(tag),
    addEventListener: (name, fn) => { handlers[name] = fn; },
  };
  globalThis.window = {
    setTimeout: (fn, delay) => { const id = next++; timers.set(id, {at: time + delay, fn}); return id; },
    clearTimeout: id => timers.delete(id),
  };
  // Explicitly model both cooperative and abort-ignoring transports. Merely
  // setting signal.aborted does NOT settle a fake fetch.
  globalThis.AbortController = class {
    constructor() { this.signal = {aborted: false, listeners: []}; }
    abort() {
      this.signal.aborted = true;
      this.signal.listeners.forEach(fn => fn());
    }
  };
  globalThis.fetch = (url, options) => {
    check(url === '/status' && options.credentials === 'same-origin' && options.cache === 'no-store', 'fetch contract');
    check(!requests.some(r => !r.done || r.bodyPending), 'overlapping requests');
    check(options.signal && !options.signal.aborted, 'missing live abort signal');
    return new Promise((resolve, reject) => {
      const request = {resolve, reject, done: false, signal: options.signal};
      requests.push(request);
      options.signal.listeners.push(() => {
        if (settlesOnAbort && !request.done) {
          request.done = true;
          reject(new Error('aborted'));
        }
      });
    });
  };
  eval(SOURCE);
  async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
  async function advance(ms) {
    const end = time + ms;
    while (true) {
      const due = [...timers.entries()].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      timers.delete(due[0]); time = due[1].at; due[1].fn(); await flush();
    }
    time = end; await flush();
  }
  async function respond(data, ok = true) {
    const request = requests.find(r => !r.done);
    check(request, 'missing request'); request.done = true;
    request.resolve({ok, json: async () => data}); await flush();
  }
  async function reject() {
    const request = requests.find(r => !r.done);
    check(request, 'missing request'); request.done = true; request.reject(new Error('offline')); await flush();
  }
  async function pendingBody(rejectsOnAbort = false) {
    const request = requests.find(r => !r.done);
    check(request, 'missing request'); request.done = true; request.bodyPending = true;
    let finish;
    request.resolve({ok: true, json: () => new Promise((resolve, reject) => {
      finish = resolve;
      if (rejectsOnAbort) request.signal.listeners.push(() => {
        request.bodyPending = false;
        reject(new Error('body aborted'));
      });
    })});
    await flush();
    return async data => { request.bodyPending = false; finish(data); await flush(); };
  }
  async function visibility(hidden) { document.hidden = hidden; handlers.visibilitychange(); await flush(); }
  return {elements, requests, timers, advance, respond, reject, pendingBody, visibility};
}
function status(overrides = {}) {
  return Object.assign({
    status: 'running', revision: 1, message: 'Working', progress: null, error: '',
    warnings: [], decision: null,
    flags: {can_cancel: true, can_retry: false, can_edit_tracks: false, has_recorded_output: false},
    phases: [{name: 'analysis', status: 'running', message: '', error: ''}],
  }, overrides);
}
async function main() {
  const f = fixture();
  const e = f.elements;
  await f.advance(14999); check(f.requests.length === 0, '15 second interval');
  await f.advance(1); check(f.requests.length === 1, 'initial request');
  await f.visibility(true); await f.advance(10000);
  check(f.requests.length === 1, 'hidden polling');
  await f.visibility(false); await f.advance(0);
  check(f.requests.length === 1, 'return overlaps pending request');
  await f.respond(status({message: '<img src=x onerror=alert(1)>', revision: 2,
    warnings: ['<b>warning</b>'], error: '<script>error</script>',
    phases: [{name: 'draft', status: 'failed', message: '<x>', error: '<y>'}]}));
  check(e['guided-progress-label'].textContent === 'Progress not available', 'no invented progress');
  check(e['guided-status-text'].textContent.includes('<img'), 'safe status text');
  check(e['guided-status-error'].textContent === '<script>error</script>', 'safe error text');
  check(e['guided-warnings-list'].children[0].textContent === '<b>warning</b>', 'safe warning text');
  check(e['guided-phases'].children[0].textContent === 'draft — failed: <x>: <y>', 'phase text');
  check(e['guided-cancel'].revision.value === '1', 'cancel revision changed');
  check(!e['guided-controls-notice'].hidden, 'stale control notice');
  await f.advance(0); check(f.requests.length === 2, 'return refresh');
  await f.respond(status({status: 'awaiting_decision', revision: 3, decision: {kind: 'roles'},
    flags: {can_cancel: true, can_retry: true, can_edit_tracks: false, has_recorded_output: false}}));
  check(!e['guided-decision-notice'].hidden && !e['guided-controls-notice'].hidden, 'missing forms link');
  await f.advance(15000); check(f.requests.length === 3, 'awaiting decision is polled');
  await f.reject();
  check(e['guided-status-live'].textContent.includes('stale'), 'visible stale status');
  await f.advance(29999); check(f.requests.length === 3, 'first backoff');
  await f.advance(1); check(f.requests.length === 4, 'first retry');
  await f.respond(null, false);
  await f.advance(59999); check(f.requests.length === 4, 'second backoff');
  await f.advance(1); check(f.requests.length === 5, 'second retry');
  await f.reject(); await f.advance(120000); check(f.requests.length === 6, 'bounded retry');
  await f.reject(); await f.advance(120000); check(f.requests.length === 7, 'backoff cap');
  await f.respond(status({status: 'completed', revision: 5, progress: 100,
    flags: {can_cancel: false, can_retry: false, can_edit_tracks: true, has_recorded_output: true}}));
  check(!e['guided-download'].hidden && !e['guided-tracks'].hidden, 'completed controls');
  check(e['guided-progress-label'].textContent === '100%', 'real progress');
  check(e['guided-status-live'].textContent.includes('Status updated'), 'recovery status');
  await f.advance(500000); await f.visibility(true); await f.visibility(false); await f.advance(0);
  check(f.requests.length === 7, 'completed must stop');

  const g = fixture(true, 'awaiting_decision'), d = g.elements;
  const focused = new Element('input'); focused.parent = d['guided-decision'];
  focused.value = 'user entered'; document.activeElement = focused;
  await g.advance(15000);
  await g.respond(status({status: 'awaiting_decision', revision: 2, decision: {kind: 'sources'}}));
  check(d['guided-decision'].revision.value === '1', 'decision revision changed');
  check(focused.value === 'user entered' && document.activeElement === focused, 'focus or input lost');
  check(!d['guided-decision-notice'].hidden, 'stale decision link');
  const noticeLink = new Element('link'); noticeLink.parent = d['guided-decision-notice'];
  document.activeElement = noticeLink;
  await g.advance(15000);
  await g.respond(status({status: 'awaiting_decision', revision: 1, decision: {kind: 'sources'}}));
  check(!d['guided-decision-notice'].hidden && document.activeElement === noticeLink, 'focused link hidden');
  document.activeElement = focused;
  d['guided-decision-notice'].listeners.focusout(); await g.advance(0);
  check(d['guided-decision-notice'].hidden, 'obsolete link remains after blur');
  for (const finalState of ['failed', 'cancelled']) {
    const h = fixture();
    await h.advance(15000); await h.respond(status({status: finalState}));
    await h.advance(500000); await h.visibility(true); await h.visibility(false); await h.advance(0);
    check(h.requests.length === 1, finalState + ' must stop');
  }
  // A fetch with no response is aborted at the deadline, then retried with
  // backoff. Hidden pages remain paused, including after timeout settlement.
  const a = fixture(true, 'awaiting_decision', true);
  const input = new Element('input'); input.parent = a.elements['guided-decision'];
  input.value = 'unsaved choice'; document.activeElement = input;
  await a.advance(15000);
  await a.advance(29999);
  check(!a.requests[0].signal.aborted, 'timeout too early');
  await a.advance(1);
  check(a.requests[0].signal.aborted && a.requests[0].done, 'never responding fetch not aborted');
  check(a.elements['guided-status-live'].textContent.includes('stale'), 'timeout stale warning');
  check(a.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'settled timeout retry copy');
  check(a.elements['guided-decision'].revision.value === '1' &&
    input.value === 'unsaved choice' && document.activeElement === input, 'timeout changed form or focus');
  await a.advance(29999); check(a.requests.length === 1, 'timeout backoff too short');
  await a.advance(1); check(a.requests.length === 2, 'timeout retry missing');
  await a.respond(status());
  await a.advance(15000); check(a.requests.length === 3, 'successful retry resets interval');
  await a.visibility(true); await a.advance(30000);
  check(a.requests[2].signal.aborted, 'hidden outstanding timeout missing');
  await a.advance(500000); check(a.requests.length === 3, 'timeout restarted hidden polling');
  check(a.elements['guided-status-live'].textContent.includes('paused') &&
    !a.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'hidden retry copy');
  await a.visibility(false); await a.advance(0);
  check(a.requests.length === 4, 'timeout hidden resume missing');
  await a.respond(status({status: 'cancelled'}));
  await a.advance(500000); check(a.requests.length === 4 && a.timers.size === 0, 'timeout cleared on terminal');

  // Abort-ignoring fetch stays actually in flight. Visibility and elapsed
  // backoff must not create another fetch. Its late terminal response is
  // discarded; only a subsequent fresh response may stop polling.
  const b = fixture();
  await b.advance(15000); await b.advance(30000);
  check(b.requests[0].signal.aborted && !b.requests[0].done, 'fake must not assume abort settlement');
  check(b.elements['guided-status-live'].textContent.includes('stale'), 'abort-ignoring stale warning');
  const waitingCopy = b.elements['guided-status-live'].textContent;
  check(waitingCopy.includes('timed out') && waitingCopy.includes('Waiting for the request to end') &&
    waitingCopy.includes('Refresh status') && !waitingCopy.includes('Retrying automatically'), 'unsettled timeout copy');
  await b.visibility(true); await b.visibility(false); await b.advance(120000);
  check(b.requests.length === 1, 'aborted unsettled request overlapped');
  await b.advance(1000000);
  check(b.requests.length === 1 && b.timers.size === 0 &&
    b.elements['guided-status-live'].textContent === waitingCopy, 'never-settling fetch promised retry');
  await b.respond(status({status: 'completed', message: 'late response', progress: 100}));
  check(b.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'actual retry not announced');
  check(!b.elements['guided-status-text'].textContent.includes('late response'), 'late aborted response rendered');
  await b.advance(29999); check(b.requests.length === 1, 'late response bypassed backoff');
  await b.advance(1); check(b.requests.length === 2, 'retry after actual settlement missing');
  await b.respond(status({status: 'completed'}));
  await b.advance(500000);
  check(b.requests.length === 2 && b.timers.size === 0, 'retry terminal/deadline cleanup');

  const c = fixture();
  await c.advance(15000);
  const finishBody = await c.pendingBody();
  await c.advance(30000);
  check(c.requests[0].signal.aborted, 'body reading must share deadline');
  check(c.elements['guided-status-live'].textContent.includes('stale'), 'body timeout stale warning');
  check(c.elements['guided-status-live'].textContent.includes('Waiting for the request to end') &&
    !c.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'pending body timeout copy');
  await c.visibility(true); await c.visibility(false); await c.advance(120000);
  check(c.requests.length === 1, 'unsettled aborted body overlapped');
  await finishBody(status({status: 'failed', message: 'late body'}));
  check(!c.elements['guided-status-text'].textContent.includes('late body'), 'late body rendered');
  await c.advance(30000); check(c.requests.length === 2, 'body timeout retry missing');
  await c.respond(status({status: 'completed'}));
  await c.advance(500000); check(c.timers.size === 0, 'body timeout timers leaked');

  const bodyAbort = fixture();
  await bodyAbort.advance(15000);
  await bodyAbort.pendingBody(true);
  await bodyAbort.advance(30000);
  check(bodyAbort.requests[0].signal.aborted && !bodyAbort.requests[0].bodyPending, 'body did not reject on abort');
  check(bodyAbort.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'aborted body retry copy');
  await bodyAbort.advance(29999); check(bodyAbort.requests.length === 1, 'aborted body doubled backoff or retried early');
  await bodyAbort.advance(1); check(bodyAbort.requests.length === 2, 'aborted body retry missing');
  check(bodyAbort.elements['guided-status-live'].textContent.includes('Checking status again') &&
    !bodyAbort.elements['guided-status-live'].textContent.includes('Retrying automatically'), 'active retry copy');
  await bodyAbort.respond(status({status: 'completed'}));
  await bodyAbort.advance(500000); check(bodyAbort.timers.size === 0, 'aborted body terminal cleanup');
  printResult('PASS');
}
main().catch(e => failResult(e.stack || String(e)));
"""
        adapters = (
            "const printResult = s => console.log(s);"
            "const failResult = s => { console.error(s); process.exitCode = 1; };\n"
            if node else
            "const printResult = s => print(s);"
            "const failResult = s => { print(s); quit(1); };\n"
        )
        program = adapters + 'const SOURCE = ' + json.dumps(SCRIPT.read_text(encoding='utf-8')) + ';\n' + harness
        result = subprocess.run(
            [runtime, '-e', program],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('PASS', result.stdout)
