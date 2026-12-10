#!/usr/bin/env node
"use strict";
// Run the actual editor code with deterministic socket, clock and DOM stubs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../editor/static/app.js"), "utf8")
  .replace(/\ninit\(\);\s*$/, "\n");

function harness() {
  const elements = new Map(), listeners = new Map(), timers = new Map(), sockets = [];
  let timerId = 0;
  const ctx = new Proxy({}, { get: (o, k) => o[k] || (() => {}), set: (o, k, v) => (o[k] = v, true) });
  function element(id = "") {
    return {
      id, disabled: false, hidden: true, value: "15", checked: false, dataset: {}, style: {}, children: [],
      classList: { toggle() {} }, getContext: () => ctx, addEventListener() {},
      appendChild(child) { this.children.push(child); },
      removeChild(child) { this.children.splice(this.children.indexOf(child), 1); },
      get childElementCount() { return this.children.length; },
      get firstChild() { return this.children[0]; },
      set innerHTML(v) { this.children = []; },
      get innerHTML() { return ""; },
    };
  }
  const get = id => {
    if (!elements.has(id)) elements.set(id, element(id));
    return elements.get(id);
  };
  const controls = ["btnUpload", "btnStream", "btnSendFrame", "btnStatus", "flipA", "devSpeed", "devBright"]
    .map(get);
  get("flipA").disabled = true; // Existing disabled states must survive a transfer.
  const disconnect = element("disconnectA"); disconnect.dataset.disconnect = "left";
  const context = vm.createContext({
    console, Uint16Array, Uint8Array, URLSearchParams, Date,
    btoa: s => Buffer.from(s, "binary").toString("base64"),
    atob: s => Buffer.from(s, "base64").toString("binary"),
    location: { search: "", hostname: "bridge.test", port: "", host: "bridge.test" },
    document: {
      getElementById: get, createElement: () => element(),
      querySelectorAll: sel => sel === "button, input, select, textarea" ? controls
        : sel === "[data-disconnect]" ? [disconnect] : [],
      addEventListener: (type, fn) => listeners.set(type, fn),
    },
    window: { addEventListener() {} }, fetch: () => new Promise(() => {}),
    setTimeout: (fn, delay) => { const id = ++timerId; timers.set(id, { fn, delay }); return id; },
    clearTimeout: id => timers.delete(id), setInterval: () => 0, clearInterval() {},
    WebSocket: class {
      constructor() { this.readyState = 1; this.sent = []; sockets.push(this); }
      send(raw) { const msg = JSON.parse(raw); this.sent.push(msg); this.respond?.(msg); }
    },
  });
  vm.runInContext(source + `\nthis.api = {
    uploadAll, streamAll, streamSingle, handleMsg, doConnect, sendWS, connectWS, wireUI,
    frameToWire, flipSides, wireToFrame, loadProject,
    setFrames(list) { frames = list; cur = 0; },
    get active() { return activeTransfer; }, get socket() { return ws; },
    get assigned() { return devAssign; }, get flips() { return devFlip; },
    get frames() { return frames; }
  };`, context);
  const api = context.api;
  api.setFrames([new Uint16Array(800), new Uint16Array(800)]);
  api.wireUI();
  api.connectWS();
  const socket = sockets[0];
  socket.onopen();
  const logs = () => get("log").children;
  function expire(delay) {
    const timer = [...timers.entries()].find(([, t]) => t.delay === delay);
    assert.ok(timer, `expected live ${delay}ms timer`);
    timers.delete(timer[0]); timer[1].fn();
  }
  function event(type, id) {
    const ev = { target: get(id), prevented: false, stopped: false,
      preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
    listeners.get(type)?.(ev);
    if (!ev.stopped && type === "click") get(id).onclick?.(ev);
    return ev;
  }
  return { api, socket, get, logs, timers, expire, event, context, sockets, disconnect };
}
const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
const types = h => h.socket.sent.map(m => m.t);
function immediate(h, done = true) {
  h.socket.respond = m => {
    if (m.t === "upload_begin") h.api.handleMsg({ t: "upload_ready" });
    if (m.t === "upload_frame" || m.t === "anim_frame") h.api.handleMsg({ t: "frame_ok", i: m.i });
    if (m.t === "upload_end") h.api.handleMsg({ t: "upload_done", ok: done });
    if (m.t === "anim_start") h.api.handleMsg({ t: "anim_started", fps: m.fps });
  };
}
const tests = [];
const test = (name, run) => tests.push([name, run]);

test("fast synchronous ready/frame/completion ACKs and no double-send", async () => {
  const h = harness(); immediate(h);
  await h.api.uploadAll();
  assert.deepEqual(types(h), ["status", "upload_begin", "upload_frame", "upload_frame", "upload_end"]);
  assert.ok(h.socket.sent.every(m => typeof m === "object" && m.t));
  assert.equal(h.api.active, null);
  assert.equal(h.timers.size, 0);
  assert.equal(h.get("btnUpload").disabled, false);
  assert.equal(h.get("flipA").disabled, true);
  assert.ok(h.logs().some(l => l.className === "ok" && l.textContent.includes("upload done")));
});

test("upload waits for ready; wrong and duplicate ACKs do not advance", async () => {
  const h = harness(); const upload = h.api.uploadAll();
  await flush(); assert.deepEqual(types(h), ["status", "upload_begin"]);
  h.api.handleMsg({ t: "frame_ok", i: 0 });
  h.api.handleMsg({ t: "status_result", devices: {} });
  h.api.handleMsg({ t: "done", op: "upload" });
  await flush(); assert.deepEqual(types(h), ["status", "upload_begin"]);
  h.api.handleMsg({ t: "upload_ready" }); await flush();
  assert.deepEqual(types(h), ["status", "upload_begin", "upload_frame"]);
  h.api.handleMsg({ t: "frame_ok", i: 1 }); await flush();
  assert.equal(types(h).filter(t => t === "upload_frame").length, 1);
  h.api.handleMsg({ t: "frame_ok", i: 0 }); await flush();
  h.api.handleMsg({ t: "frame_ok", i: 0 }); await flush();
  assert.equal(types(h).at(-1), "upload_frame");
  h.api.handleMsg({ t: "frame_ok", i: 1 }); await flush();
  assert.equal(types(h).at(-1), "upload_end");
  assert.ok(h.api.active);
  h.api.handleMsg({ t: "upload_done", ok: true }); await upload;
});

test("failed begin sends no frames", async () => {
  const h = harness(); h.socket.respond = m => {
    if (m.t === "upload_begin") h.api.handleMsg({ t: "upload_ready", ok: false, msg: "no device" });
  };
  await h.api.uploadAll();
  assert.deepEqual(types(h), ["status", "upload_begin"]);
  assert.equal(h.api.active, null); assert.equal(h.timers.size, 0);
});

test("server errors abort instead of becoming success via status or late ACK", async () => {
  const h = harness(); const upload = h.api.uploadAll();
  h.api.handleMsg({ t: "upload_ready" }); await flush();
  h.api.handleMsg({ t: "error", msg: "invalid frame" });
  h.api.handleMsg({ t: "status_result", devices: { left: { connected: true, address: "AA" } } });
  h.api.handleMsg({ t: "frame_ok", i: 0 });
  h.api.handleMsg({ t: "upload_done", ok: true });
  await upload;
  assert.deepEqual(types(h), ["status", "upload_begin", "upload_frame"]);
  assert.equal(h.timers.size, 0);
  assert.ok(!h.logs().some(l => l.className === "ok" && l.textContent.includes("upload done")));
});

test("finite ready and frame waits; no automatic resend", async () => {
  for (const delay of [10000, 2500]) {
    const h = harness(); const upload = h.api.uploadAll();
    if (delay === 2500) { h.api.handleMsg({ t: "upload_ready" }); await flush(); }
    h.expire(delay); await upload;
    assert.equal(h.api.active, null); assert.equal(h.timers.size, 0);
    assert.equal(types(h).includes("upload_end"), false);
    assert.equal(types(h).filter(t => t === "upload_frame").length, delay === 2500 ? 1 : 0);
  }
});

test("socket close cancels; reconnect requests status without resuming", async () => {
  const h = harness(); const upload = h.api.uploadAll();
  h.api.handleMsg({ t: "upload_ready" }); await flush();
  h.socket.readyState = 3; h.socket.onclose(); await upload;
  assert.equal(h.api.active, null);
  assert.match(h.get("addrLeft").textContent, /disconnected/);
  h.expire(2000); const fresh = h.sockets[1]; fresh.onopen();
  assert.deepEqual(fresh.sent, [{ t: "status" }]);
  h.socket.onmessage({ data: JSON.stringify({ t: "upload_done", ok: true }) });
  assert.ok(!h.logs().some(l => l.className === "ok" && l.textContent.includes("upload done")));
});

test("upload blocks streams, assignments, other device sends and timeline input", async () => {
  const h = harness(); const upload = h.api.uploadAll();
  await h.api.uploadAll(); await h.api.streamAll(); await h.api.streamSingle();
  h.api.doConnect("left", "BB", false);
  assert.equal(h.api.assigned.left, null);
  assert.equal(h.api.sendWS({ t: "anim_stop" }), false);
  assert.equal(h.event("click", "tlAdd").stopped, true);
  assert.equal(h.event("keydown", "gridCanvas").prevented, true);
  assert.equal(h.event("pointerdown", "gridCanvas").stopped, true);
  assert.equal(h.event("change", "flipB").stopped, true);
  assert.equal(h.api.frames.length, 2);
  h.event("click", "btnStatus");
  assert.deepEqual(types(h), ["status", "upload_begin", "status"]);
  h.api.handleMsg({ t: "error", msg: "cancel" }); await upload;
  assert.equal(h.event("click", "tlAdd").stopped, false);
  assert.equal(h.api.frames.length, 3);
});

test("upload_done false presents failure and releases transaction", async () => {
  const h = harness(); immediate(h, false); await h.api.uploadAll();
  assert.equal(h.api.active, null); assert.equal(h.get("progressWrap").hidden, true);
  assert.ok(h.logs().some(l => l.className === "error" && l.textContent.includes("upload failed")));
  assert.ok(!h.logs().some(l => l.className === "ok" && l.textContent.includes("upload done")));
});

test("stream transactions send once and await actual start", async () => {
  for (const operation of ["streamAll", "streamSingle"]) {
    const h = harness(); immediate(h); await h.api[operation]();
    assert.deepEqual(types(h), operation === "streamAll"
      ? ["status", "anim_begin", "anim_frame", "anim_frame", "anim_start"]
      : ["status", "anim_begin", "anim_frame", "anim_start"]);
    assert.equal(h.api.active, null); assert.equal(h.get("btnStreamStop").hidden, false);
  }
  const h = harness(); h.socket.respond = m => {
    if (m.t === "anim_frame") h.api.handleMsg({ t: "frame_ok", i: m.i });
  };
  const stream = h.api.streamSingle(); await flush(); assert.ok(h.api.active);
  h.api.handleMsg({ t: "error", msg: "start failed" }); await stream;
  assert.equal(h.get("btnStreamStop").hidden, true);
  assert.ok(!h.logs().some(l => l.className === "ok" && l.textContent.includes("sent to device")));
});

test("assignment connecting/failed/address states and pending assignment exclusion", async () => {
  const h = harness();
  h.api.doConnect("right", "F159", false);
  assert.equal(h.get("addrRight").textContent, "F159 · connecting");
  h.api.handleMsg({ t: "status_result", devices: { right: {} } });
  assert.equal(h.get("addrRight").textContent, "F159 · connecting");
  await h.api.uploadAll(); assert.equal(types(h).includes("upload_begin"), false);
  h.api.handleMsg({ t: "connect_result", slot: "right", ok: true, address: "F159" });
  assert.equal(h.get("addrRight").textContent, "F159");
  h.api.handleMsg({ t: "status_result", devices: { right: { connected: true } } });
  assert.equal(h.get("addrRight").textContent, "F159");
  h.api.doConnect("left", "AA", false); h.expire(30000);
  assert.equal(h.get("addrLeft").textContent, "AA · failed");
  h.api.handleMsg({ t: "connect_result", slot: "right", ok: false });
  assert.equal(h.get("addrRight").textContent, "F159 · failed");
  h.api.handleMsg({ t: "status_result", devices: { left: { connected: true, address: "AA" }, right: { connected: true, sim: true } } });
  assert.equal(h.get("addrLeft").textContent, "AA");
  assert.equal(h.get("addrRight").textContent, "virtual curtain");
});

test("device completion and stream start waits are finite", async () => {
  const h = harness();
  h.socket.respond = m => {
    if (m.t === "upload_begin") h.api.handleMsg({ t: "upload_ready" });
    if (m.t === "upload_frame") h.api.handleMsg({ t: "frame_ok", i: m.i });
  };
  const upload = h.api.uploadAll(); await flush();
  assert.equal(types(h).at(-1), "upload_end");
  h.expire(180000); await upload;
  assert.equal(h.api.active, null); assert.equal(h.timers.size, 0);
  assert.ok(!h.logs().some(l => l.className === "ok" && l.textContent.includes("upload done")));
  h.socket.respond = m => {
    if (m.t === "anim_frame") h.api.handleMsg({ t: "frame_ok", i: m.i });
  };
  const stream = h.api.streamSingle(); await flush();
  h.expire(10000); await stream;
  assert.equal(h.api.active, null); assert.equal(h.get("btnStreamStop").hidden, true);
});

test("default-on mirrors, independent opt-out and canonical packing", async () => {
  const h = harness(); const f = new Uint16Array(800);
  for (let y = 0; y < 20; y++) for (let x = 0; x < 40; x++) f[y * 40 + x] = y * 40 + x + 1;
  const original = [...f];
  assert.equal(h.api.flips.left, true); assert.equal(h.api.flips.right, true);
  const defaultMirrored = h.api.flipSides(f);
  h.api.setFrames([f]); immediate(h); await h.api.uploadAll();
  const payload = Buffer.from(h.socket.sent.find(m => m.t === "upload_frame").b64, "base64");
  assert.deepEqual([...payload], [...h.api.frameToWire(defaultMirrored)]);
  const raw = h.api.frameToWire(f);
  for (let x = 0; x < 40; x++) for (let y = 0; y < 20; y++) {
    const off = 2 * (x * 20 + y), word = f[y * 40 + x];
    assert.equal(raw[off], word >> 8); assert.equal(raw[off + 1], word & 255);
  }
  assert.deepEqual([...h.api.wireToFrame(raw)], original);
  for (const [left, right] of [[true, true], [true, false], [false, true], [false, false]]) {
    h.get("flipA").onchange({ target: { checked: left } });
    h.get("flipB").onchange({ target: { checked: right } });
    assert.equal(h.api.flips.left, left); assert.equal(h.api.flips.right, right);
    const mirrored = h.api.flipSides(f);
    for (let y = 0; y < 20; y++) for (let x = 0; x < 40; x++) {
      const sourceX = x < 20 ? (left ? 19 - x : x) : (right ? 59 - x : x);
      assert.equal(mirrored[y * 40 + x], f[y * 40 + sourceX], `mirror ${left}/${right} at ${x},${y}`);
    }
    assert.deepEqual([...f], original);
    assert.deepEqual([...h.api.flipSides(mirrored)], original);
  }
  assert.equal(h.api.flipSides(f), f);
});

test("a project read completing during upload cannot replace timeline", async () => {
  const h = harness(); let reader;
  h.context.FileReader = class { constructor() { reader = this; } readAsText() {} };
  h.api.loadProject({}); const upload = h.api.uploadAll();
  reader.result = JSON.stringify({ frames: [Buffer.alloc(1600).toString("base64")] });
  reader.onload(); assert.equal(h.api.frames.length, 2);
  h.api.handleMsg({ t: "error", msg: "cancel" }); await upload;
});

(async () => {
  for (const [name, run] of tests) { await run(); console.log(`ok - ${name}`); }
  console.log(`PASS ${tests.length} deterministic editor transfer regressions`);
})().catch(error => { console.error(error); process.exitCode = 1; });
