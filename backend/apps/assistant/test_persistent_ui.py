import shutil
import subprocess
from pathlib import Path

from django.test import SimpleTestCase


class PersistentChatConcurrencyTests(SimpleTestCase):
    def test_saved_send_retries_exact_request_and_preserves_edits(self):
        runtime = shutil.which("node") or shutil.which("nodejs")
        if not runtime:
            jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
            runtime = str(jsc) if jsc.is_file() else None
        if not runtime:
            self.skipTest("No existing JavaScript runtime is available")
        template = (Path(__file__).resolve().parents[2] / "templates/assistant/chat.html").read_text()
        helpers = template.split("  function savedAttemptKey(id)", 1)[1].split(
            "  function apiMessage", 1
        )[0]
        request = template.split("  function apiMessage", 1)[1].split(
            "  function chooseSaved", 1
        )[0]
        send = template.split("  async function sendMessage(message) {", 1)[1].split(
            '  readEnabled.addEventListener("change"', 1
        )[0]
        script = r"""
const output = typeof print === "function" ? print : console.log;
function assert(value, message) { if (!value) throw new Error(message); }
let savedId = "one", savedVersion = 4, savedAttempt = null, savedAttemptStorageError = false;
let isSending = false, pendingAction = null, savedProposalDecisionPending = false;
let confirmResult = true, loaded = 0, errors = [], rendered = [], uuidCount = 0;
const savedBase = "/conversations/", csrfToken = "synthetic";
const crypto = {randomUUID() { uuidCount++; return `00000000-0000-4000-8000-${String(uuidCount).padStart(12, "0")}`; }};
const data = new Map();
let storageBroken = false;
const sessionStorage = {
  getItem(key) { if (storageBroken) throw new Error("storage"); return data.get(key) || null; },
  setItem(key, value) { if (storageBroken) throw new Error("storage"); data.set(key, value); },
  removeItem(key) { if (storageBroken) throw new Error("storage"); data.delete(key); }
};
const input = {value: "", focus() {}}, sendButton = {}, newChatButton = {};
const errorBanner = {}, quickPrompts = {querySelectorAll: () => []};
const chatLog = {scrollTop: 0, scrollHeight: 0, append() {}, querySelector: () => null};
const document = {
  getElementById() { return null; },
  createElement() { return {remove() {}}; }
};
const thinkingSelect = {}, thinkingStatus = {};
function confirm() { return confirmResult; }
function showError(message) { errors.push(message); }
function renderMessage(message) { rendered.push(message); }
function showPendingAction() {}
function showReasoning() {}
function describeRequestedThinking() { return ""; }
function showWelcomeIfEmpty() {}
function setProposalBusy() {}
async function loadSaved() { loaded++; }
const requests = [];
function fetch(url, options) {
  return new Promise((resolve, reject) => requests.push({url, options, resolve, reject}));
}
function take() { const request = requests.shift(); assert(request, "missing request"); return request; }
function reply(request, ok, body) {
  request.resolve({ok, json: async () => body});
}
""" + "\nfunction savedAttemptKey(id)" + helpers + "\nfunction apiMessage" + request + "\nasync function sendMessage(message) {" + send + r"""
(async () => {
  input.value = "original";
  storageBroken = true;
  await sendMessage(input.value);
  assert(requests.length === 0 && !savedAttempt && errors.at(-1).includes("No message was sent"),
    "storage failure did not fail closed");
  storageBroken = false;

  const first = sendMessage(input.value);
  const firstRequest = take(), payload = JSON.parse(firstRequest.options.body);
  assert(payload.message === "original" && payload.version === 4 && uuidCount === 2,
    "initial payload incorrect");
  // Simulate a server commit whose response is lost; the backend regression
  // separately checks that replaying this ID creates no second turn.
  const completed = new Map([[payload.request_id, firstRequest.options.body]]);
  firstRequest.reject(new Error("network lost"));
  await first;
  assert(savedAttempt && data.has(savedAttemptKey("one")) && rendered.length === 0,
    "ambiguous send was not retained or rendered optimistically");

  input.value = "edited draft";
  confirmResult = false;
  await sendMessage(input.value);
  assert(requests.length === 0, "different draft was sent without confirmation");
  confirmResult = true;
  savedVersion = 99;
  const retry = sendMessage(input.value);
  const secondRequest = take();
  assert(secondRequest.options.body === firstRequest.options.body, "retry changed exact payload");
  assert(completed.size === 1 && completed.get(payload.request_id) === secondRequest.options.body,
    "lost-response retry did not address the committed request");
  await sendMessage("another concurrent submit");
  assert(requests.length === 0, "concurrent submission was accepted");
  reply(secondRequest, true, {data: {}});
  await retry;
  assert(input.value === "edited draft" && !savedAttempt && !data.has(savedAttemptKey("one")),
    "successful retry lost edits or retained completed attempt");
  assert(loaded === 1 && rendered.length === 0, "success did not load authoritative history");

  input.value = "second";
  savedVersion = 5;
  const unresolved = sendMessage(input.value), thirdRequest = take();
  reply(thirdRequest, false, {error: {code: "turn_busy", message: "Busy."}});
  await unresolved;
  const stored = data.get(savedAttemptKey("one"));
  assert(stored && savedAttempt, "busy response discarded attempt");
  savedId = "two"; savedAttempt = null; input.value = "";
  readSavedAttempt();
  assert(!savedAttempt && input.value === "", "attempt crossed conversations");
  savedId = "one"; readSavedAttempt();
  assert(input.value === "second" && JSON.stringify(savedAttempt) === stored, "reload did not restore attempt");
  pendingAction = {proposal_id: "proposal"};
  const terminal = sendMessage(input.value), fourthRequest = take();
  assert(fourthRequest.options.body === stored, "proposal prevented exact retry");
  reply(fourthRequest, false, {error: {code: "request_interrupted", message: "Interrupted."}});
  await terminal;
  assert(!savedAttempt && !data.has(savedAttemptKey("one")) && input.value === "second",
    "terminal retry did not preserve input and clear attempt");

  pendingAction = null; input.value = "unreadable"; savedVersion = 6;
  const unreadable = sendMessage(input.value), badResponse = take();
  badResponse.resolve({ok: true, json: async () => { throw new Error("private response"); }});
  await unreadable;
  assert(savedAttempt && !errors.at(-1).includes("private response"),
    "unreadable response discarded attempt or exposed its contents");
  const retryUnreadable = sendMessage(input.value), afterBad = take();
  storageBroken = true;
  reply(afterBad, true, {data: {}});
  await retryUnreadable;
  assert(savedAttempt && data.has(savedAttemptKey("one")), "storage removal failure lost attempt");
  storageBroken = false;
  const finishUnreadable = sendMessage(input.value), finishBad = take();
  assert(finishBad.options.body === badResponse.options.body, "storage failure changed request");
  reply(finishBad, true, {data: {}});
  await finishUnreadable;
  assert(!savedAttempt, "successful recovery did not clear attempt");

  for (const code of ["provider_failed", "turn_failed"]) {
    pendingAction = null;
    input.value = `original ${code}`;
    const failing = sendMessage(input.value), failedRequest = take();
    const failedPayload = JSON.parse(failedRequest.options.body);
    if (code === "turn_failed") input.value = "edited while waiting";
    reply(failedRequest, false, {error: {code, terminal: true, message: "Failed."}});
    await failing;
    const draft = code === "turn_failed" ? "edited while waiting" : `original ${code}`;
    assert(input.value === draft && !savedAttempt && requests.length === 0,
      "terminal failure lost draft or silently resubmitted");
    assert(errors.at(-1).includes("failed") && errors.at(-1).includes("send again") &&
      !errors.at(-1).includes("same request ID"), "terminal failure advice was inaccurate");
    const retryNew = sendMessage(input.value), fresh = take();
    const freshPayload = JSON.parse(fresh.options.body);
    assert(freshPayload.request_id !== failedPayload.request_id && freshPayload.message === draft,
      "explicit new send did not use a new ID and preserved draft");
    reply(fresh, true, {data: {}});
    await retryNew;
  }

  input.value = "ambiguous provider";
  const ambiguous = sendMessage(input.value), ambiguousRequest = take();
  reply(ambiguousRequest, false, {error: {code: "provider_failed", message: "Failed."}});
  await ambiguous;
  assert(savedAttempt && errors.at(-1).includes("same request ID"),
    "unconfirmed provider error discarded retry identity");
  const ambiguousRetry = sendMessage(input.value), ambiguousAgain = take();
  assert(ambiguousAgain.options.body === ambiguousRequest.options.body,
    "unconfirmed failure changed retry payload");
  reply(ambiguousAgain, false, {error: {code: "request_failed", message: "Failed."}});
  await ambiguousRetry;
  assert(!savedAttempt && input.value === "ambiguous provider",
    "confirmed prior failure did not preserve draft");

  input.value = "archived original";
  const archivedSend = sendMessage(input.value), archivedRequest = take();
  input.value = "edited archived draft";
  reply(archivedRequest, false, {error: {code: "conversation_archived", terminal: true}});
  await archivedSend;
  assert(!savedAttempt && !data.has(savedAttemptKey("one")) &&
    input.value === "edited archived draft" && requests.length === 0,
    "archived send lost edited draft, retained attempt, or automatically resent");
  assert(errors.at(-1).includes("archived") && errors.at(-1).includes("No message was sent"),
    "archived send did not report the confirmed no-turn result");

  input.value = "ambiguous archived";
  const unconfirmedArchive = sendMessage(input.value), unconfirmedRequest = take();
  reply(unconfirmedRequest, false, {error: {code: "conversation_archived"}});
  await unconfirmedArchive;
  assert(savedAttempt, "unconfirmed archive discarded attempt");
  const confirmedArchive = sendMessage(input.value), confirmedRequest = take();
  assert(confirmedRequest.options.body === unconfirmedRequest.options.body, "archive retry changed ID");
  reply(confirmedRequest, false, {error: {code: "conversation_archived", terminal: true}});
  await confirmedArchive;
  assert(!savedAttempt && input.value === "ambiguous archived", "archive retry lost draft");

  input.value = "terminal storage failure";
  const storageFail = sendMessage(input.value), storageRequest = take();
  storageBroken = true;
  reply(storageRequest, false, {error: {code: "provider_failed", terminal: true}});
  await storageFail;
  assert(savedAttempt && errors.at(-1).includes("Could not clear"),
    "terminal storage failure discarded the request");
  storageBroken = false;
  const afterStorage = sendMessage(input.value), storageRetry = take();
  assert(storageRetry.options.body === storageRequest.options.body,
    "storage failure changed the retry identity");
  reply(storageRetry, false, {error: {code: "request_failed", message: "Failed."}});
  await afterStorage;
  assert(!savedAttempt && input.value === "terminal storage failure", "terminal retry lost draft");

  input.value = "authentication failure";
  const authFail = sendMessage(input.value), authRequest = take();
  reply(authRequest, false, {error: {code: "session_unavailable", message: "Sign in."}});
  await authFail;
  assert(savedAttempt && errors.at(-1).includes("same request ID"), "auth failure lost identity");
  const afterAuth = sendMessage(input.value), authRetry = take();
  assert(authRetry.options.body === authRequest.options.body, "auth retry changed payload");
  reply(authRetry, false, {error: {code: "request_interrupted", message: "Interrupted."}});
  await afterAuth;

  pendingAction = null; input.value = "in flight"; savedVersion = 6;
  const old = sendMessage(input.value), oldRequest = take();
  savedId = "two"; savedAttempt = null; input.value = "new conversation draft";
  reply(oldRequest, true, {data: {}});
  await old;
  assert(input.value === "new conversation draft" && !data.has(savedAttemptKey("one")),
    "old response changed the new conversation");

  savedId = "one"; savedVersion = 6; savedAttempt = null; input.value = "stale failure";
  const staleFailure = sendMessage(input.value), staleRequest = take();
  savedId = "two"; savedAttempt = null; input.value = "other draft";
  reply(staleRequest, false, {error: {code: "provider_failed", terminal: true}});
  await staleFailure;
  assert(input.value === "other draft" && data.has(savedAttemptKey("one")),
    "stale failure changed another conversation or discarded its retry");
  savedId = "one"; readSavedAttempt();
  const afterSwitch = sendMessage(input.value), switchedRetry = take();
  assert(switchedRetry.options.body === staleRequest.options.body, "switch changed retry identity");
  reply(switchedRetry, false, {error: {code: "request_failed", message: "Failed."}});
  await afterSwitch;
  assert(!savedAttempt && input.value === "stale failure", "switch recovery lost the original draft");

  savedId = "two";
  input.value = "archived stale";
  const staleArchive = sendMessage(input.value), staleArchiveRequest = take();
  savedId = "one"; savedAttempt = null; input.value = "current draft";
  reply(staleArchiveRequest, false, {error: {code: "conversation_archived", terminal: true}});
  await staleArchive;
  assert(input.value === "current draft" && data.has(savedAttemptKey("two")),
    "stale archived response crossed conversations");

  savedId = "two";
  data.set(savedAttemptKey("two"), "invalid json");
  readSavedAttempt();
  assert(savedAttemptStorageError, "corrupt recovery record was silently ignored");
  output("SAVED SEND TEST PASSED");
})().catch(error => output("SAVED SEND TEST FAILED: " + error.stack));
"""
        result = subprocess.run(
            [runtime, "-e", script], capture_output=True, text=True, timeout=20, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SAVED SEND TEST PASSED", result.stdout, result.stdout + result.stderr)

    def test_saved_loads_are_fenced_and_version_consistent(self):
        runtime = shutil.which("node") or shutil.which("nodejs")
        if not runtime:
            jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
            runtime = str(jsc) if jsc.is_file() else None
        if not runtime:
            self.skipTest("No existing JavaScript runtime is available")

        template = (Path(__file__).resolve().parents[2] / "templates/assistant/chat.html").read_text()
        refresh = template.split("  async function refreshSavedList() {", 1)[1].split(
            "  async function loadSaved()", 1
        )[0]
        load = template.split("  async function loadSaved() {", 1)[1].split(
            '  savedSelect.addEventListener("change"', 1
        )[0]
        confirm = template.split("  async function confirmPendingAction() {", 1)[1].split(
            "  async function cancelPendingAction()", 1
        )[0]
        script = r"""
const output = typeof print === "function" ? print : console.log;
function assert(value, message) { if (!value) throw new Error(message); }
let savedId = "conversation", savedVersion = 1, savedLoadGeneration = 0;
let savedStatusRevision = 0, savedProposalDecisionPending = false, savedListGeneration = 0;
let savedAttempt = null, isSending = false;
const savedBase = "/conversations/", proposalBase = "/proposals/";
const savedStatus = {textContent: ""}, input = {}, sendButton = {};
function Option(text, value) { this.text = text; this.value = value; }
const savedSelect = {
  options: [], value: "",
  replaceChildren(option) { this.options = [option]; },
  add(option) { this.options.push(option); },
};
const prompt = {}, quickPrompts = {querySelectorAll: () => [prompt]};
const elements = {};
const document = {getElementById(id) { return elements[id] ||= {}; }};
let pendingAction = {proposal_id: "proposal"};
const card = {querySelector: () => ({disabled: false})};
const chatLog = {
  messages: [],
  querySelector: () => pendingAction ? card : null,
  replaceChildren() { this.messages = []; },
};
function renderMessage(message) { chatLog.messages.push(message.content); }
function showWelcomeIfEmpty() {}
function showPendingAction(action) { pendingAction = action; input.disabled = sendButton.disabled = !!action; }
function setProposalBusy() {}
function isCurrentProposal(id) { return !!pendingAction && pendingAction.proposal_id === id; }
function clearProposalError() {}
function showProposalError(message) { throw new Error(message); }
const requests = [];
function savedRequest(url, body) {
  return new Promise((resolve, reject) => requests.push({url, body, resolve, reject}));
}
function take(url) {
  const request = requests.shift();
  assert(request && request.url === url, `Expected ${url}, got ${request && request.url}`);
  return request;
}
async function tick() { await Promise.resolve(); await Promise.resolve(); }
function detail(version, proposals = []) {
  return {data: {version, proposals, turn_state: "idle"}};
}
const proposal = {id: "proposal", status: "pending", name: "food",
  events: [], expires_at: "later"};
""" + "\nasync function refreshSavedList() {" + refresh + "\nasync function loadSaved() {" + load + "\nasync function confirmPendingAction() {" + confirm + r"""
(async () => {
  // A refresh begins while confirmation is in flight; its history arrives last.
  const decision = confirmPendingAction();
  const post = take("/proposals/proposal/confirm/");
  assert(post.body.version === 1 && post.body.confirm === true, "confirmation payload changed");
  const old = loadSaved();
  take("/conversations/conversation/").resolve(detail(1, [proposal]));
  await tick();
  const oldHistory = take("/conversations/conversation/history/");
  post.resolve({data: {status: "executed"}});
  await tick();
  take("/conversations/conversation/").resolve(detail(2));
  await tick();
  take("/conversations/conversation/history/").resolve({
    version: 2, data: [{content: "confirmed"}], next: null
  });
  await decision;
  oldHistory.resolve({version: 1, data: [{content: "old"}], next: null});
  await old;
  assert(savedVersion === 2 && !pendingAction, "old pending proposal replaced confirmation");
  assert(chatLog.messages.join() === "confirmed", "old history replaced confirmed history");

  // An old request error must not disable or overwrite the newer successful load.
  const failing = loadSaved();
  const staleDetail = take("/conversations/conversation/");
  const current = loadSaved();
  take("/conversations/conversation/").resolve(detail(3));
  await tick();
  take("/conversations/conversation/history/").resolve({
    version: 3, data: [{content: "current"}], next: null
  });
  await current;
  const status = savedStatus.textContent;
  staleDetail.reject(new Error("delayed error"));
  await failing;
  assert(savedVersion === 3 && !input.disabled && savedStatus.textContent === status,
    "stale error overwrote newer success");

  const delayedDetailLoad = loadSaved();
  const delayedDetail = take("/conversations/conversation/");
  const newerLoad = loadSaved();
  take("/conversations/conversation/").resolve(detail(3));
  await tick();
  take("/conversations/conversation/history/").resolve({
    version: 3, data: [{content: "current"}], next: null
  });
  await newerLoad;
  delayedDetail.resolve(detail(1, [proposal]));
  await delayedDetailLoad;
  assert(requests.length === 0 && !pendingAction && savedVersion === 3,
    "stale detail started a history load or replaced newer state");

  // A list error begun during loading must not replace the completed load status.
  const loading = loadSaved();
  const latestDetail = take("/conversations/conversation/");
  const listing = refreshSavedList();
  const listRequest = take("/conversations/");
  latestDetail.resolve(detail(3));
  await tick();
  take("/conversations/conversation/history/").resolve({
    version: 3, data: [{content: "current"}], next: null
  });
  await loading;
  const loadedStatus = savedStatus.textContent;
  listRequest.reject(new Error("delayed list error"));
  await listing;
  assert(savedStatus.textContent === loadedStatus, "list error replaced newer load status");
  const listSuccess = refreshSavedList();
  take("/conversations/").resolve({data: [], next: null});
  await listSuccess;
  assert(savedSelect.value === savedId &&
    savedSelect.options.some(option => option.value === savedId),
    "selected conversation was lost during list refresh");

  // Every page, not just the first, must match the detail version.
  const mismatch = loadSaved();
  take("/conversations/conversation/").resolve(detail(4, [proposal]));
  await tick();
  take("/conversations/conversation/history/").resolve({
    version: 4, data: [{content: "partial"}], next: 200
  });
  await tick();
  take("/conversations/conversation/history/?after=200").resolve({
    version: 5, data: [{content: "inconsistent"}], next: null
  });
  await mismatch;
  assert(savedVersion === null && input.disabled && sendButton.disabled && prompt.disabled,
    "mismatch did not disable actions");
  assert(!pendingAction && chatLog.messages.join() === "current", "mixed history was displayed");
  assert(savedStatus.textContent.includes("changed while loading") &&
    savedStatus.textContent.includes("Refresh"), "missing explicit refresh error");

  const missingVersion = loadSaved();
  take("/conversations/conversation/").resolve(detail(undefined, [proposal]));
  await missingVersion;
  assert(savedVersion === null && input.disabled &&
    savedStatus.textContent.includes("version is unavailable"),
    "missing version was accepted");
  assert(requests.length === 0, "unexpected requests");
  output("CONCURRENCY TEST PASSED");
})().catch(error => output("CONCURRENCY TEST FAILED: " + error.stack));
"""
        result = subprocess.run(
            [runtime, "-e", script], capture_output=True, text=True, timeout=20, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CONCURRENCY TEST PASSED", result.stdout, result.stdout + result.stderr)
