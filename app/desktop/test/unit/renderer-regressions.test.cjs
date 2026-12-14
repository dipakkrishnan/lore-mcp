// Regression tests for P0/P1 desktop renderer and main-process behavior.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const read = (/** @type {string} */ name) => readFileSync(join(__dirname, "..", "..", "src", name), "utf8");

/** Minimal DOM node sufficient to exercise renderer classes and handlers without Electron. */
function makeNode(tag = "div", className = "") {
  /** @type {Record<string, Function[]>} */
  const listeners = {};
  const classes = new Set(className.split(/\s+/).filter(Boolean));
  /** @type {any} */
  const node = {
    tagName: tag.toUpperCase(),
    className,
    classList: {
      add: (/** @type {string} */ c) => classes.add(c),
      remove: (/** @type {string} */ c) => classes.delete(c),
      toggle: (/** @type {string} */ c, /** @type {boolean | undefined} */ force) => (force === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : force ? classes.add(c) : classes.delete(c)),
      contains: (/** @type {string} */ c) => classes.has(c)
    },
    dataset: /** @type {Record<string, string>} */ ({}),
    attributes: /** @type {Record<string, string>} */ ({}),
    children: /** @type {any[]} */ ([]),
    hidden: false,
    disabled: false,
    value: "",
    textContent: "",
    innerHTML: "",
    href: "",
    target: "",
    rel: "",
    title: "",
    focused: false,
    submitted: 0,
    setAttribute(/** @type {string} */ k, /** @type {string} */ v) { this.attributes[k] = v; },
    getAttribute(/** @type {string} */ k) { return this.attributes[k]; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = [...items]; },
    addEventListener(/** @type {string} */ type, /** @type {Function} */ fn) { (listeners[type] ??= []).push(fn); },
    dispatch(/** @type {string} */ type, /** @type {any} */ event = {}) { for (const fn of listeners[type] ?? []) fn(event); },
    focus() { this.focused = true; },
    requestSubmit() { this.submitted++; },
    querySelectorAll() { return []; },
    querySelector() { return null; }
  };
  return node;
}

/** Extract a contiguous slice of renderer.js from startMarker up to (not including) endMarker. */
function sliceBetween(/** @type {string} */ source, /** @type {string} */ startMarker, /** @type {string} */ endMarker) {
  const from = source.indexOf(startMarker);
  const to = source.indexOf(endMarker, from);
  assert.ok(from >= 0 && to > from, `Could not slice between ${startMarker} and ${endMarker}`);
  return source.slice(from, to);
}

test("BidPage: card property reflects match.bid.card, approved state links to bid URL, and approve() isolates bid id & recovers on failure", async () => {
  const source = read("renderer.js");
  const { Inbox } = require("../../src/inbox.js");
  const bidPageSource = sliceBetween(source, "class BidPage {", "const bidPage = new BidPage();");
  /** @type {Array<{original: any, approve: boolean, candidate: any}>} */
  const decided = [];
  let failDecide = false;
  let resolveDecide = /** @type {(() => void) | null} */ (null);
  let candidates = /** @type {any[]} */ ([]);
  let renders = 0;

  const ctx = {
    Inbox,
    el: (/** @type {string} */ tag, /** @type {string} */ cls = "", /** @type {string} */ text = "") => {
      const n = makeNode(tag, cls);
      if (text) n.textContent = text;
      return n;
    },
    glyph: (/** @type {string} */ name, /** @type {string} */ cls = "glyph") => makeNode("span", `${cls} g-${name}`),
    chip: (/** @type {string} */ label) => { const n = makeNode("span", "chip"); n.textContent = label; return n; },
    signal: () => makeNode("span", "signal"),
    mark: (/** @type {string} */ cls) => makeNode("span", cls),
    button: (/** @type {string} */ label, /** @type {string} */ cls, /** @type {Function} */ onClick) => {
      const b = makeNode("button", cls);
      b.textContent = label;
      b.addEventListener("click", onClick);
      return b;
    },
    outLink: (/** @type {string} */ label, /** @type {string} */ href) => {
      const a = makeNode("a", "link-btn");
      a.textContent = label;
      a.href = href;
      a.target = "_blank";
      a.rel = "noreferrer";
      return a;
    },
    provenance: () => ({ marks: makeNode("span") }),
    fit: () => {},
    render: () => { renders++; },
    show: () => {},
    load: async () => {},
    act: async (/** @type {Function} */ fn) => fn(),
    tell: () => {},
    reason: (_e, fallback) => fallback,
    openMemory: () => {},
    decide: async (/** @type {any} */ original, /** @type {boolean} */ approve, /** @type {any} */ candidate) => {
      decided.push({ original, approve, candidate });
      if (resolveDecide) await new Promise((r) => { const done = resolveDecide; resolveDecide = null; done?.(); r(undefined); });
      if (!failDecide) candidates = candidates.filter((c) => c.bid !== original.bid);
    },
    get candidates() { return candidates; },
    snapshot: null,
    inbox: { selected: "", rows: () => [] },
    bidsView: { selected: "", rows: () => [] },
    window: { lore: { dismissBid: async () => {}, draftBid: async () => {} } }
  };

  const BidPage = runInNewContext(`${bidPageSource}\nBidPage;`, ctx);
  const page = new BidPage();

  const makeMatch = (/** @type {Record<string, unknown>} */ over = {}) => ({
    bid: { id: "aaaaaaaaa1", question: "Q?", usd: 40, market: "rl-evals", url: "https://yourlore.dev/b/aaaaaaaaa1", expires: "2099-01-01T00:00:00Z", ...over },
    memories: [{ id: 1, title: "M1" }],
    score: 0.8,
    strength: "strong"
  });

  // 1. Payment property respects card === false vs true/undefined.
  const paymentText = (/** @type {any} */ m) => {
    const side = page.properties(m, new Inbox().bid({ match: m, drafting: false, draft: null, approved: false, dismissed: false }));
    const dl = side.children[0];
    const payment = dl.children.find((/** @type {any} */ item) => item.children[0].textContent === "Payment");
    return payment.children[1].children[0];
  };
  assert.equal(paymentText(makeMatch({ card: false })), "No card on file");
  assert.equal(paymentText(makeMatch({ card: true })), "Card, straight to you");
  assert.equal(paymentText(makeMatch()), "Card, straight to you");

  // 2. Approved ("ready") state includes an external link to match.bid.url when valid http(s), and omits invalid URLs.
  const approvedNodes = page.answer("approved", { match: makeMatch(), drafting: false, draft: null, approved: true, dismissed: false });
  const foot = approvedNodes.at(-1);
  const link = foot.children.find((/** @type {any} */ c) => c.tagName === "A");
  assert.equal(link?.href, "https://yourlore.dev/b/aaaaaaaaa1");
  assert.equal(link?.target, "_blank");

  const unsafeNodes = page.answer("approved", { match: makeMatch({ url: "javascript:alert(1)" }), drafting: false, draft: null, approved: true, dismissed: false });
  assert.equal(unsafeNodes.at(-1).children.find((/** @type {any} */ c) => c.tagName === "A"), undefined);

  // 3. approve() uses draft.bid (not this.id) when switching bids mid-flight, and re-enables button & clears form on failure.
  const draftA = { title: "A", teaser: "TA", content: "CA", kind: "claim", topic: "t", provenance: [1], bid: "aaaaaaaaa1" };
  candidates = [draftA];
  page.id = "aaaaaaaaa1";
  page.approved.set("bbbbbbbbb2", "Keep B intact");
  page.form = { key: JSON.stringify(draftA), node: makeNode("div") };
  const btn = makeNode("button");
  btn.disabled = true;
  failDecide = true;
  /** @type {() => void} */
  let release = () => {};
  ctx.decide = async () => { await new Promise((r) => { release = () => r(undefined); }); };
  const pending = page.approve(draftA, "Edited A", btn);
  // Owner switches to bid B mid-flight!
  page.id = "bbbbbbbbb2";
  release();
  await pending;
  assert.equal(page.approved.get("bbbbbbbbb2"), "Keep B intact", "switching bids mid-flight must not corrupt bid B");
  assert.equal(page.approved.has("aaaaaaaaa1"), false, "failed approval removes bid A's optimistic entry");
  assert.equal(btn.disabled, false, "approve button re-enabled on failure");
  assert.equal(page.form, null, "cached form invalidated on failure so owner can retry");
  assert.ok(renders > 0);
});

test("dictation: seq cancellation stops offscreen mic leaks, guards transcription failure/races, and guards global keydown", async () => {
  const source = read("renderer.js");
  const dictationSource = sliceBetween(source, "const DICTATE_HINT =", "const GUARDED =");

  const appShell = makeNode("div");
  const captureArea = makeNode("div");
  const composer = makeNode("form");
  const input = makeNode("textarea");
  const dictate = makeNode("button");
  const talkBtn = makeNode("button");
  const dictationBox = makeNode("div");
  dictationBox.hidden = true;
  const dictationText = makeNode("span");

  let stops = 0;
  /** @type {Array<() => void>} */
  const micGates = [];
  /** @type {Array<() => void>} */
  const recGates = [];
  /** @type {Array<{resolve: (v: string) => void, reject: (e: Error) => void}>} */
  const txGates = [];
  /** @type {string[]} */
  const told = [];
  const docListeners = /** @type {Record<string, Function[]>} */ ({});

  const ctx = {
    $: (/** @type {string} */ sel) => ({ "#dictate": dictate, "#dictation": dictationBox, "#dictation-text": dictationText }[sel] ?? makeNode()),
    appShell,
    captureArea,
    composer,
    input,
    talkBtn,
    lines: /** @type {any[]} */ ([]),
    detailTask: /** @type {string | null} */ ("capture"),
    view: "inbox",
    busy: null,
    shownRequest: () => null,
    startCapture: async () => {},
    openTask: async () => {},
    fit: () => {},
    tell: (/** @type {string} */ msg) => told.push(msg),
    console: { error: () => {} },
    clearTimeout,
    window: {
      setTimeout,
      lore: {
        microphone: () => new Promise((r) => micGates.push(() => r(true))),
        transcribe: () => new Promise((resolve, reject) => txGates.push({ resolve, reject }))
      }
    },
    navigator: {
      mediaDevices: {
        getUserMedia: () => new Promise((r) => recGates.push(() => r({ getTracks: () => [{ stop: () => { stops++; } }] })))
      }
    },
    AudioContext: class {
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null }; }
      async close() {}
    },
    Float32Array,
    ArrayBuffer,
    DataView,
    Math
  };

  const api = runInNewContext(
    `${dictationSource}\n({ startDictation, finishDictation, cancelDictation, composerVisible, talk, getRecorder: () => recorder, getTranscribing: () => transcribing, getSeq: () => dictationSeq });`,
    ctx
  );

  // 1. Leaving view while awaiting record() immediately stops the mic track and never sets recorder.
  const starting = api.startDictation();
  micGates.shift()?.();
  await new Promise((r) => setImmediate(r));
  await api.cancelDictation(false);
  recGates.shift()?.();
  await starting;
  assert.equal(stops, 1, "recorder stopped immediately when cancelled mid-start");
  assert.equal(api.getRecorder(), null);
  assert.equal(dictate.disabled, false);

  // 2. Normal recording -> finishDictation() failure returns early without overwriting input.value.
  input.value = "Existing notes";
  const s2 = api.startDictation();
  micGates.shift()?.();
  await new Promise((r) => setImmediate(r));
  recGates.shift()?.();
  await s2;
  assert.ok(api.getRecorder(), "recorder active");

  api.talk.kind = "capture";
  const finishing = api.finishDictation();
  await new Promise((r) => setImmediate(r));
  assert.equal(api.getTranscribing(), true);
  // talk.end() during transcription must NOT clear dictationMode("transcribing").
  api.talk.end();
  assert.equal(composer.dataset.mode, "transcribing");
  assert.equal(dictate.disabled, true);
  txGates.shift()?.reject(new Error("whisper crashed"));
  await finishing;
  assert.equal(api.getTranscribing(), false);
  assert.equal(input.value, "Existing notes", "transcription error must not overwrite input.value");
  assert.equal(composer.dataset.mode, undefined);
  assert.equal(dictate.disabled, false);
  assert.ok(told.some((m) => m.includes("couldn't transcribe")));

  // 3. Editing input while transcribing prevents Whisper from clobbering user's edits.
  input.value = "Draft";
  const s3 = api.startDictation();
  micGates.shift()?.();
  await new Promise((r) => setImmediate(r));
  recGates.shift()?.();
  await s3;
  const f3 = api.finishDictation();
  await new Promise((r) => setImmediate(r));
  input.value = "User typed something else";
  txGates.shift()?.resolve("late transcript");
  await f3;
  assert.equal(input.value, "User typed something else", "edited input must not be overwritten");

  // 4. composerVisible() reflects appShell/captureArea/composer hidden flags.
  assert.equal(api.composerVisible(), true);
  captureArea.hidden = true;
  assert.equal(api.composerVisible(), false);
  captureArea.hidden = false;
  appShell.hidden = true;
  assert.equal(api.composerVisible(), false);
  appShell.hidden = false;
  composer.hidden = true;
  assert.equal(api.composerVisible(), false);
});

test("renderer & main contracts: quiet tasks guarded, reading row routes to automations, settle isolates bid drafts, enter waits for ready, allow shows afterConnect", () => {
  const renderer = read("renderer.js");
  const main = read("main.cjs");
  // APP-267 moved the IPC handlers and the agent's callbacks out of main.cjs into ipc.cjs.
  const ipc = read("ipc.cjs");

  // Bug 2: global keydown guards on composerVisible(), and all exit paths cancel dictation unconditionally.
  assert.match(renderer, /if \(recorder && composerVisible\(\) && \(event\.key === "Enter" \|\| event\.key === "Escape"\)\)/);
  assert.match(sliceBetween(renderer, "function closeTask()", "function draftField("), /cancelDictation\(false\)/);
  assert.match(sliceBetween(renderer, "async function startOver(", "function closeTask()"), /cancelDictation\(false\)/);
  assert.match(sliceBetween(renderer, "function show(next)", "async function load()"), /if \(view !== "inbox" \|\| !detailTask\) void cancelDictation\(false\)/);
  assert.match(sliceBetween(renderer, "function enter()", "function opened()"), /cancelDictation\(false\)/);

  // Bug 3: InboxView "reading" routes to automations, never openTask("synthesize"); openTask rejects QUIET_TASKS.
  assert.match(renderer, /case "reading": return \{ open: \(\) => show\("automations"\) \};/);
  assert.doesNotMatch(renderer, /openTask\("synthesize"\)/);
  assert.match(sliceBetween(renderer, "async function openTask(", "async function startOver("), /if \(QUIET_TASKS\.has\(kind\)\) return;/);

  // Bug 6: main agent:status exposes ready: Boolean(agent), enter() checks auth?.ready and sets welcomed in .then().
  const statusHandler = sliceBetween(ipc, 'ipcMain.handle("agent:status"', 'ipcMain.handle("agent:prompt"');
  assert.match(statusHandler, /\{ \.\.\.\(await agent\.status\(\)\), ready: true \} : \{ credentials: \[\], ready: false \}/);
  assert.match(sliceBetween(ipc, 'ipcMain.handle("auth:login"', 'ipcMain.handle("usage:record"'), /\{ \.\.\.auth, ready: true \}/);
  assert.match(sliceBetween(ipc, 'ipcMain.handle("auth:logout"', 'ipcMain.handle("search:query"'), /ready: true/);
  const enterBody = sliceBetween(renderer, "function enter()", "function opened()");
  assert.match(enterBody, /auth\?\.ready/);
  assert.match(enterBody, /\.then\(\(\) => \{ if \(!welcome\.hidden\) welcomed = true; \}\)/);

  // Bug 5 & 7: main watchBids emits changed on bids.changed, and read.judge calls newMemories.update(run).
  assert.match(main, /if \(fresh\.length \|\| bids\.changed\) emit\(\{ type: "changed" \}\);/);
  assert.match(ipc, /await newMemories\.update\(run\);/);

  // Bug 8: AgentSetup.allow() appends afterConnect(app, who) after allowSignIn succeeds.
  const allowBody = sliceBetween(renderer, "allow(asking, app = asking.app, who = asking.name)", "steps(handed, first, installed)");
  assert.match(allowBody, /afterConnect\(app, who\)/);

  // Bug 9: settle() filters left candidates to match bid vs non-bid.
  const decideSettle = sliceBetween(renderer, "async function decide(", "async function goLive()");
  assert.match(decideSettle, /Boolean\(original\.bid\)/);
  assert.match(decideSettle, /left\.some\(\(draft\) => Boolean\(draft\.bid\) === bid\)/);
});

test("enter() waits for auth.ready before calling noticed() and only marks welcomed after noticed() resolves", async () => {
  const source = read("renderer.js");
  const enterSource = sliceBetween(source, "let welcomed = false;", "function opened()");

  const welcome = makeNode("div");
  const appShell = makeNode("div");
  let noticedCalls = 0;
  let shouldReject = true;
  const ctx = {
    auth: /** @type {any} */ ({ credentials: [], ready: false }),
    welcome,
    appShell,
    document: { body: { dataset: {} } },
    render: () => {},
    firstRun: { read: async () => {}, reset: () => {} },
    load: async () => {},
    opened: () => {},
    cancelDictation: async () => {},
    noticed: () => {
      noticedCalls++;
      return shouldReject ? Promise.reject(new Error("cli missing")) : Promise.resolve();
    },
    loads: 0,
    told: new Map(),
    drop: () => {}
  };

  const api = runInNewContext(`${enterSource}\n({ enter, getWelcomed: () => welcomed });`, ctx);

  // Before provisioning finishes (ready: false): noticed() must NOT be called.
  api.enter();
  await new Promise((r) => setImmediate(r));
  assert.equal(noticedCalls, 0);
  assert.equal(api.getWelcomed(), false);

  // Runtime ready, but noticed() rejects transiently: welcomed must remain false so a retry works.
  ctx.auth = { credentials: [], ready: true };
  api.enter();
  await new Promise((r) => setImmediate(r));
  assert.equal(noticedCalls, 1);
  assert.equal(api.getWelcomed(), false);

  // Next enter() succeeds: welcomed becomes true, and a subsequent enter() does not re-call noticed().
  shouldReject = false;
  api.enter();
  await new Promise((r) => setImmediate(r));
  assert.equal(noticedCalls, 2);
  assert.equal(api.getWelcomed(), true);

  api.enter();
  await new Promise((r) => setImmediate(r));
  assert.equal(noticedCalls, 2);
});

test("settle() does not let pending bid drafts block regular draft auto-push", async () => {
  const source = read("renderer.js");
  const settleSource = sliceBetween(source, "async function decide(", "async function goLive()");

  let wentLive = 0;
  let left = /** @type {any[]} */ ([
    { title: "Pending bid answer", teaser: "T", content: "C", kind: "claim", topic: "t", provenance: [1], bid: "aaaaaaaaa1" }
  ]);
  const ctx = {
    approvedThisPass: false,
    candidates: [],
    extraDrafts: [],
    detailTask: null,
    snapshot: { node: { url: "https://store.example", selling: true } },
    pushOffer: false,
    window: {
      lore: {
        decide: async () => {},
        candidates: async () => left,
        extras: async () => []
      }
    },
    act: async (/** @type {Function} */ fn) => { await fn(); return true; },
    say: () => {},
    forSale: () => true,
    goLive: async () => { wentLive++; },
    render: () => {}
  };

  const api = runInNewContext(`${settleSource}\n({ decide, settle });`, ctx);
  const regularDraft = { title: "Regular piece", teaser: "T", content: "C", kind: "claim", topic: "t", provenance: [2] };
  await api.decide(regularDraft, true, regularDraft);
  assert.equal(wentLive, 1, "pending bid draft must not block regular draft auto-push");
});
