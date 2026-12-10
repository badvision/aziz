/* Curtain Studio — 40x20 LED curtain editor with house-night preview.
 *
 * Frames are stored as Uint16Array(800), row-major (y*40+x), TSV16 pixels:
 *   hue(7b)<<9 | sat(4b)<<5 | val(5b)   — same as the device wire format.
 * Wire encoding for upload is column-major (x outer, y inner), big-endian.
 */
"use strict";

// ---------------------------------------------------------------- constants
const W = 40, H = 20, N = W * H;
const CELL = 22, PADX = 22, PADY = 34;          // grid view metrics
const GW = W * CELL + PADX * 2, GH = H * CELL + PADY * 2;
// house scene metrics: one curtain ≈ 6 ft × 6 ft (a bit over two windows),
// so 20 LEDs span 6 ft → ~3.6 in pitch; house ≈ 27 ft × 18 ft two-storey.
const HW = 1100, HH = 700;
const PPF = 30;                                  // px per foot in house view
const CW = 6 * PPF;                              // one curtain = 6 ft
const GX = (HW - 2 * CW) / 2, GY = 145, PITCH = CW / 20;
const GROUND_Y = 640;

const $ = (id) => document.getElementById(id);

// -------------------------------------------------------------------- state
let frames = [];              // Uint16Array row-major
let cur = 0;
let fps = 10;
let playing = false;
let playTimer = null;
let tool = "pen";
let color = { r: 255, g: 60, b: 60 };
let view = "grid";
let onion = false;
let undoStack = [], redoStack = [];
// one undo stack, two entry kinds: {f, cur} for single-frame edits and
// {fs, cur} for atomic whole-sequence ops (generators, scroll, scene loads,
// deletes). Undo pops the newest entry of either kind, so pixel edits are
// never shadowed by a big op that happened earlier.
let dirty = true;
let preview = null;           // {type:'line'|'rect', x0,y0,x1,y1}
let painting = false, lastCell = null;
let ws = null, wsOk = false;
let devState = { left: null, right: null };
let powerOn = true;
let stars = null;
let activeTransfer = null;
const pendingConnections = new Set();
const connectionTimers = new Map();


const PALETTE = [
  "#ff3c3c", "#ff8c1a", "#ffd21a", "#3ddc57", "#19d3c5",
  "#1a7cff", "#7c3aff", "#ff3adc", "#ffffff", "#ffe9c4",
  "#8899aa", "#000000",
];

// ------------------------------------------------------------- color utils
function rgbToHsv(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
  let h = 0;
  if (d) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60; if (h < 0) h += 360;
  }
  return [h / 360, max ? d / max : 0, max];
}
function hsvToRgb(h, s, v) {
  const i = Math.floor(h * 6), f = h * 6 - i;
  const p = v * (1 - s), q = v * (1 - f * s), t = v * (1 - (1 - f) * s);
  let r, g, b;
  switch (i % 6) {
    case 0: r = v; g = t; b = p; break; case 1: r = q; g = v; b = p; break;
    case 2: r = p; g = v; b = t; break; case 3: r = p; g = q; b = v; break;
    case 4: r = t; g = p; b = v; break; default: r = v; g = p; b = q; break;
  }
  return [Math.round(r * 255), Math.round(g * 255), Math.round(b * 255)];
}
function rgbToPx(r, g, b) {
  const [h, s, v] = rgbToHsv(r, g, b);
  const hue = Math.round(h * 120) % 120;
  return (hue << 9) | (Math.round(s * 15) << 5) | Math.round(v * 31);
}
// RGB565 (big-endian word) -> editor HSV-packed word, via the editor's own
// packer so round-trips through cssRgb stay exact.
function rgb565ToPx(w) {
  return rgbToPx(((w >> 11) & 31) * 255 / 31, ((w >> 5) & 63) * 255 / 63,
                 (w & 31) * 255 / 31);
}
function pxToRgb(px) {
  const h = ((px >> 9) & 127) / 120, s = ((px >> 5) & 15) / 15, v = (px & 31) / 31;
  return hsvToRgb(h, s, v);   // already 0..255
}
function pxVal(px) { return (px & 31) / 31; }
function cssRgb(px) { const [r, g, b] = pxToRgb(px); return `rgb(${r},${g},${b})`; }

function hexToRgb(hex) {
  const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex);
  return m ? [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)] : [255, 255, 255];
}

// ------------------------------------------------------------- frame store
function newFrame() { return new Uint16Array(N); }
function blankProject() { frames = [newFrame()]; cur = 0; }

function pushUndo() {
  undoStack.push({ f: frames[cur].slice(), cur });
  if (undoStack.length > 60) undoStack.shift();
  redoStack.length = 0;
}
function pushUndoSeq() {
  undoStack.push({ fs: frames.map(f => f.slice()), cur });
  if (undoStack.length > 60) undoStack.shift();
  redoStack.length = 0;
}
function applyUndo(e) {
  if (e.fs) { frames = e.fs; cur = Math.min(e.cur, frames.length - 1); }
  else if (frames[e.cur]) frames[e.cur] = e.f;
}
function snapshotFor(e) {
  return e.fs ? { fs: frames.map(f => f.slice()), cur }
              : { f: frames[e.cur] ? frames[e.cur].slice() : newFrame(), cur: e.cur };
}
function undo() {
  const e = undoStack.pop();
  if (!e) return;
  redoStack.push(snapshotFor(e));
  if (redoStack.length > 60) redoStack.shift();
  applyUndo(e);
  afterEdit();
}
function redo() {
  const e = redoStack.pop();
  if (!e) return;
  undoStack.push(snapshotFor(e));
  applyUndo(e);
  afterEdit();
}
function afterEdit() { dirty = true; renderThumbs(); updateStatus(); scheduleSave(); }

// wire encoding: column-major BE bytes <-> row-major Uint16Array
function frameToWire(f) {
  const buf = new Uint8Array(N * 2);
  for (let x = 0; x < W; x++) for (let y = 0; y < H; y++) {
    const px = f[y * W + x], o = 2 * (x * H + y);
    buf[o] = px >> 8; buf[o + 1] = px & 255;
  }
  return buf;
}
function wireToFrame(buf) {
  const f = new Uint16Array(N);
  for (let x = 0; x < W; x++) for (let y = 0; y < H; y++) {
    const o = 2 * (x * H + y);
    f[y * W + x] = (buf[o] << 8) | buf[o + 1];
  }
  return f;
}
/* Per-side horizontal mirror: a curtain can hang mirrored, so its 20-column
 * half is flipped when packed for the device. Editor space is never flipped —
 * only the wire payload, so the project and previews stay canonical. */
const devFlip = { left: true, right: true };
const devAssign = { left: null, right: null };
function flipSides(f) {
  if (!devFlip.left && !devFlip.right) return f;
  const out = new Uint16Array(N);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const fl = (x < 20 ? devFlip.left : devFlip.right)
      ? (x < 20 ? 19 - x : 59 - x) : x;
    out[y * W + fl] = f[y * W + x];
  }
  return out;
}
function b64(bytes) {
  let s = ""; const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk)
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  return btoa(s);
}
function unb64(str) {
  const s = atob(str), bytes = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) bytes[i] = s.charCodeAt(i);
  return bytes;
}

// ---------------------------------------------------------------- grid view
const gridCv = $("gridCanvas"), gridCx = gridCv.getContext("2d");
gridCv.width = GW; gridCv.height = GH;

function cellAt(ev) {
  const r = gridCv.getBoundingClientRect();
  const x = Math.floor(((ev.clientX - r.left) * (GW / r.width) - PADX) / CELL);
  const y = Math.floor(((ev.clientY - r.top) * (GH / r.height) - PADY) / CELL);
  return [x, y];
}
function inGrid(x, y) { return x >= 0 && x < W && y >= 0 && y < H; }

function paintCell(x, y, px) {
  if (!inGrid(x, y)) return;
  frames[cur][y * W + x] = px;
}
function paintLine(x0, y0, x1, y1, px) {
  // Bresenham
  const dx = Math.abs(x1 - x0), dy = -Math.abs(y1 - y0);
  const sx = x0 < x1 ? 1 : -1, sy = y0 < y1 ? 1 : -1;
  let err = dx + dy;
  for (;;) {
    paintCell(x0, y0, px);
    if (x0 === x1 && y0 === y1) break;
    const e2 = 2 * err;
    if (e2 >= dy) { err += dy; x0 += sx; }
    if (e2 <= dx) { err += dx; y0 += sy; }
  }
}
function floodFill(x, y, px) {
  const f = frames[cur];
  const target = f[y * W + x];
  if (target === px) return;
  const stack = [[x, y]];
  while (stack.length) {
    const [cx, cy] = stack.pop();
    if (!inGrid(cx, cy)) continue;
    const i = cy * W + cx;
    if (f[i] !== target) continue;
    f[i] = px;
    stack.push([cx + 1, cy], [cx - 1, cy], [cx, cy + 1], [cx, cy - 1]);
  }
}

gridCv.addEventListener("pointerdown", (ev) => {
  ev.preventDefault();
  gridCv.setPointerCapture(ev.pointerId);
  const [x, y] = cellAt(ev);
  if (!inGrid(x, y)) return;
  if (tool === "picker" || ev.altKey) {
    const px = frames[cur][y * W + x];
    if (px) { const [r, g, b] = pxToRgb(px); setColorHex(rgbToHex(r, g, b)); }
    return;
  }
  pushUndo();
  if (tool === "pen" || tool === "eraser") {
    painting = true; lastCell = [x, y];
    const px = tool === "pen" ? rgbToPx(color.r, color.g, color.b) : 0;
    paintCell(x, y, px);
    dirty = true;
  } else if (tool === "fill") {
    floodFill(x, y, rgbToPx(color.r, color.g, color.b));
    dirty = true; afterEdit();
  } else if (tool === "line" || tool === "rect") {
    preview = { type: tool, x0: x, y0: y, x1: x, y1: y };
    dirty = true;
  }
});
gridCv.addEventListener("pointermove", (ev) => {
  const [x, y] = cellAt(ev);
  if (painting && (tool === "pen" || tool === "eraser")) {
    const px = tool === "pen" ? rgbToPx(color.r, color.g, color.b) : 0;
    if (lastCell) paintLine(lastCell[0], lastCell[1], x, y, px);
    lastCell = [x, y];
    dirty = true;
  } else if (preview) {
    preview.x1 = x; preview.y1 = y;
    dirty = true;
  }
  updateHover(x, y);
});
window.addEventListener("pointerup", () => {
  if (preview) {
    const px = rgbToPx(color.r, color.g, color.b);
    if (preview.type === "line") {
      paintLine(preview.x0, preview.y0, preview.x1, preview.y1, px);
    } else {
      const x0 = Math.min(preview.x0, preview.x1), x1 = Math.max(preview.x0, preview.x1);
      const y0 = Math.min(preview.y0, preview.y1), y1 = Math.max(preview.y0, preview.y1);
      for (let x = x0; x <= x1; x++) { paintCell(x, y0, px); paintCell(x, y1, px); }
      for (let y = y0; y <= y1; y++) { paintCell(x0, y, px); paintCell(x1, y, px); }
    }
    preview = null; painting = false; lastCell = null;
    dirty = true; afterEdit();
  } else if (painting) {
    painting = false; lastCell = null; afterEdit();
  }
});

function rgbToHex(r, g, b) {
  return "#" + [r, g, b].map(v => v.toString(16).padStart(2, "0")).join("");
}

function renderGrid() {
  const cx = gridCx;
  cx.fillStyle = "#0a0b0f"; cx.fillRect(0, 0, GW, GH);
  const f = frames[cur];

  // onion skin: previous / next frames underneath
  if (onion) {
    for (const [idx, alpha] of [[cur - 1, 0.22], [cur + 1, 0.22]]) {
      if (idx < 0 || idx >= frames.length) continue;
      cx.globalAlpha = alpha;
      const g = frames[idx];
      for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
        const px = g[y * W + x];
        if (!px) continue;
        cx.fillStyle = cssRgb(px);
        cx.fillRect(PADX + x * CELL + 1, PADY + y * CELL + 1, CELL - 2, CELL - 2);
      }
      cx.globalAlpha = 1;
    }
  }

  // cells; with onion on, empty cells stay translucent so the ghost frames
  // underneath show through instead of being overpainted with the panel color
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const px = f[y * W + x];
    cx.fillStyle = px ? cssRgb(px) : onion ? "rgba(19,19,24,0.45)" : "#131318";
    cx.fillRect(PADX + x * CELL + 1, PADY + y * CELL + 1, CELL - 2, CELL - 2);
  }

  // curtain seam at x=20
  cx.strokeStyle = "rgba(255,255,255,0.35)"; cx.setLineDash([4, 4]);
  cx.beginPath(); cx.moveTo(PADX + 20 * CELL, PADY - 6); cx.lineTo(PADX + 20 * CELL, PADY + H * CELL + 6); cx.stroke();
  cx.setLineDash([]);
  cx.fillStyle = "rgba(255,255,255,0.5)"; cx.font = "11px system-ui";
  cx.fillText("A · left curtain", PADX + 2, PADY - 10);
  cx.fillText("B · right curtain", PADX + 20 * CELL + 6, PADY - 10);

  // rulers
  cx.fillStyle = "rgba(255,255,255,0.28)"; cx.font = "10px system-ui";
  for (let x = 0; x <= W; x += 5) cx.fillText(String(x), PADX + x * CELL - 4, PADY + H * CELL + 16);
  for (let y = 0; y <= H; y += 5) cx.fillText(String(y), PADX - 16, PADY + y * CELL + 4);

  // shape preview
  if (preview) {
    cx.strokeStyle = cssRgb(rgbToPx(color.r, color.g, color.b));
    cx.lineWidth = 2; cx.setLineDash([3, 3]);
    if (preview.type === "line") {
      cx.beginPath();
      cx.moveTo(PADX + preview.x0 * CELL + CELL / 2, PADY + preview.y0 * CELL + CELL / 2);
      cx.lineTo(PADX + preview.x1 * CELL + CELL / 2, PADY + preview.y1 * CELL + CELL / 2);
      cx.stroke();
    } else {
      const x0 = Math.min(preview.x0, preview.x1), x1 = Math.max(preview.x0, preview.x1);
      const y0 = Math.min(preview.y0, preview.y1), y1 = Math.max(preview.y0, preview.y1);
      cx.strokeRect(PADX + x0 * CELL + 1, PADY + y0 * CELL + 1,
        (x1 - x0 + 1) * CELL - 2, (y1 - y0 + 1) * CELL - 2);
    }
    cx.setLineDash([]); cx.lineWidth = 1;
  }
}

// ---------------------------------------------------------------- house view
const houseCv = $("houseCanvas"), houseCx = houseCv.getContext("2d");
const glowCache = new Map();

function glowSprite(r, g, b) {
  const key = ((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3);
  let c = glowCache.get(key);
  if (!c) {
    c = document.createElement("canvas"); c.width = c.height = 48;
    const g2 = c.getContext("2d");
    const grad = g2.createRadialGradient(24, 24, 0, 24, 24, 24);
    grad.addColorStop(0, `rgba(${r},${g},${b},0.95)`);
    grad.addColorStop(0.35, `rgba(${r},${g},${b},0.4)`);
    grad.addColorStop(1, `rgba(${r},${g},${b},0)`);
    g2.fillStyle = grad; g2.fillRect(0, 0, 48, 48);
    glowCache.set(key, c);
  }
  return c;
}

function makeStars() {
  let seed = 12345;
  const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  stars = [];
  let guard = 0;
  while (stars.length < 130 && guard++ < 3000) {
    const x = rnd() * HW, y = rnd() * (GROUND_Y - 200);
    // sky above the roof slope, or beside the house (never on roof/facade)
    const onRoof = x > 100 && x < 1000 &&
      y >= 28 + 76 * Math.abs(x - HW / 2) / 433;
    if (!onRoof && (y < 96 || x < 112 || x > 988))
      stars.push({ x, y, r: 0.4 + rnd() * 1.1, ph: rnd() * 6.28, sp: 0.5 + rnd() * 2 });
  }
}

// static scene pre-rendered once; per-frame work is stars, LEDs, light spill
let houseBg = null;

function buildHouseBg() {
  houseBg = document.createElement("canvas");
  houseBg.width = HW; houseBg.height = HH;
  const cx = houseBg.getContext("2d");
  const FX = 145, FW = 810, FY = 100;
  // sky
  const sky = cx.createLinearGradient(0, 0, 0, GROUND_Y);
  sky.addColorStop(0, "#03050c"); sky.addColorStop(0.55, "#081020");
  sky.addColorStop(1, "#0e1830");
  cx.fillStyle = sky; cx.fillRect(0, 0, HW, GROUND_Y);
  // moon, upper left
  const mg = cx.createRadialGradient(92, 66, 3, 92, 66, 64);
  mg.addColorStop(0, "rgba(215,228,255,0.5)"); mg.addColorStop(1, "rgba(215,228,255,0)");
  cx.fillStyle = mg; cx.fillRect(20, 0, 150, 140);
  cx.fillStyle = "#e8eefb"; cx.beginPath(); cx.arc(92, 66, 19, 0, 7); cx.fill();
  cx.fillStyle = "rgba(150,168,200,0.45)";
  cx.beginPath(); cx.arc(87, 61, 4.4, 0, 7); cx.arc(99, 72, 3, 0, 7);
  cx.arc(95, 59, 1.8, 0, 7); cx.fill();
  // ground + walk
  const gr = cx.createLinearGradient(0, GROUND_Y, 0, HH);
  gr.addColorStop(0, "#0c140b"); gr.addColorStop(1, "#040703");
  cx.fillStyle = gr; cx.fillRect(0, GROUND_Y, HW, HH - GROUND_Y);
  cx.fillStyle = "#161c16";
  cx.beginPath(); cx.moveTo(508, GROUND_Y); cx.lineTo(592, GROUND_Y);
  cx.lineTo(636, HH); cx.lineTo(464, HH); cx.closePath(); cx.fill();
  drawPine(cx, 62, GROUND_Y, 170); drawPine(cx, 1042, GROUND_Y, 205);
  // facade + siding
  const fac = cx.createLinearGradient(0, FY, 0, GROUND_Y);
  fac.addColorStop(0, "#1b2230"); fac.addColorStop(1, "#10161f");
  cx.fillStyle = fac; cx.fillRect(FX, FY, FW, GROUND_Y - FY);
  cx.strokeStyle = "rgba(0,0,0,0.3)";
  for (let y = FY + 12; y < GROUND_Y; y += 12) {
    cx.beginPath(); cx.moveTo(FX, y); cx.lineTo(FX + FW, y); cx.stroke();
  }
  cx.strokeStyle = "rgba(255,255,255,0.03)";
  for (let y = FY + 13; y < GROUND_Y; y += 12) {
    cx.beginPath(); cx.moveTo(FX, y); cx.lineTo(FX + FW, y); cx.stroke();
  }
  cx.fillStyle = "rgba(0,0,0,0.35)"; cx.fillRect(FX, 367, FW, 4);
  cx.fillStyle = "rgba(255,255,255,0.07)";
  cx.fillRect(FX, FY, 8, GROUND_Y - FY);
  cx.fillRect(FX + FW - 8, FY, 8, GROUND_Y - FY);
  const es = cx.createLinearGradient(0, FY, 0, FY + 48);
  es.addColorStop(0, "rgba(0,0,0,0.55)"); es.addColorStop(1, "rgba(0,0,0,0)");
  cx.fillStyle = es; cx.fillRect(FX, FY, FW, 48);
  // roof
  cx.fillStyle = "#10141c";
  cx.beginPath(); cx.moveTo(FX - 28, FY + 4); cx.lineTo(HW / 2, 28);
  cx.lineTo(FX + FW + 28, FY + 4); cx.closePath(); cx.fill();
  cx.strokeStyle = "rgba(0,0,0,0.35)";
  for (let i = 1; i < 5; i++) {
    const t = i / 5, yy = FY + 4 - (FY - 24) * t;
    cx.beginPath();
    cx.moveTo(FX - 28 + (HW / 2 - (FX - 28)) * t, yy);
    cx.lineTo(FX + FW + 28 - (FX + FW + 28 - HW / 2) * t, yy);
    cx.stroke();
  }
  cx.strokeStyle = "rgba(255,255,255,0.08)";
  cx.beginPath(); cx.moveTo(FX - 28, FY + 4); cx.lineTo(HW / 2, 28);
  cx.lineTo(FX + FW + 28, FY + 4); cx.stroke();
  cx.fillStyle = "#242c3a"; cx.fillRect(FX - 28, FY + 2, FW + 56, 6);
  // chimney
  cx.fillStyle = "#1b212c"; cx.fillRect(762, 46, 40, 66);
  cx.fillStyle = "#262d3b"; cx.fillRect(757, 40, 50, 8);
  // windows: upper pair flanking the curtains, lower pair lit from inside
  drawWindow(cx, 205, 168, false);
  drawWindow(cx, 805, 168, false);
  drawWindow(cx, 235, 468, true);
  drawWindow(cx, 775, 468, true);
  // door + porch light
  drawDoor(cx, 505, 436);
  cx.fillStyle = "#10141c"; cx.fillRect(604, 466, 8, 14);          // backplate
  cx.fillStyle = "#232a38";                                        // shade
  cx.beginPath(); cx.moveTo(599, 466); cx.lineTo(617, 466);
  cx.lineTo(613, 454); cx.lineTo(603, 454); cx.closePath(); cx.fill();
  cx.fillStyle = "rgba(255,190,90,0.95)";
  cx.beginPath(); cx.arc(608, 469, 2.6, 0, 7); cx.fill();
  const pl = cx.createRadialGradient(608, 470, 1, 608, 470, 34);
  pl.addColorStop(0, "rgba(255,190,90,0.45)"); pl.addColorStop(1, "rgba(255,190,90,0)");
  cx.fillStyle = pl; cx.fillRect(574, 436, 68, 68);
  cx.fillStyle = "#1a201a"; cx.fillRect(497, GROUND_Y - 4, 106, 4);
  // curtain rod + sheer backing + unlit LED dots
  const gw = 2 * CW, gh = CW;
  cx.fillStyle = "#0b0d13"; cx.fillRect(GX - 8, GY - 9, gw + 16, 5);
  cx.fillStyle = "rgba(5,7,11,0.5)"; cx.fillRect(GX - 5, GY - 5, gw + 10, gh + 10);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    cx.fillStyle = "#20222c";
    cx.beginPath();
    cx.arc(GX + x * PITCH + PITCH / 2, GY + y * PITCH + PITCH / 2, 1.4, 0, 7);
    cx.fill();
  }
  // vignette
  const vg = cx.createRadialGradient(HW / 2, HH / 2, HH * 0.5, HW / 2, HH / 2, HH);
  vg.addColorStop(0, "rgba(0,0,0,0)"); vg.addColorStop(1, "rgba(0,0,0,0.4)");
  cx.fillStyle = vg; cx.fillRect(0, 0, HW, HH);
}

function renderHouse(t) {
  const cx = houseCx;
  if (!houseBg) buildHouseBg();
  if (!stars) makeStars();
  cx.drawImage(houseBg, 0, 0);
  for (const s of stars) {
    cx.globalAlpha = 0.3 + 0.45 * Math.abs(Math.sin(t / 1000 * s.sp + s.ph));
    cx.fillStyle = "#cdd8ff";
    cx.fillRect(s.x, s.y, s.r, s.r);
  }
  cx.globalAlpha = 1;

  const f = frames[cur];
  const wash = [[0, 0, 0, 0, 0], [0, 0, 0, 0, 0]];  // r,g,b,vsum,lit per side
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const px = f[y * W + x];
    if (!px) continue;
    const v = pxVal(px);
    const [r, g, b] = pxToRgb(px);
    const w = wash[x < W / 2 ? 0 : 1];
    w[0] += r * v; w[1] += g * v; w[2] += b * v; w[3] += v; w[4]++;
    const lx = GX + x * PITCH + PITCH / 2, ly = GY + y * PITCH + PITCH / 2;
    cx.globalCompositeOperation = "lighter";
    cx.globalAlpha = 0.35 + 0.55 * v;
    cx.drawImage(glowSprite(r, g, b), lx - 11, ly - 11, 22, 22);
    cx.globalCompositeOperation = "source-over";
    cx.globalAlpha = 1;
    const wr = Math.round(r + (255 - r) * 0.45), wg = Math.round(g + (255 - g) * 0.45),
          wb = Math.round(b + (255 - b) * 0.45);
    cx.fillStyle = `rgb(${wr},${wg},${wb})`;
    cx.beginPath(); cx.arc(lx, ly, 1.9, 0, 7); cx.fill();
  }

  // per-curtain wall wash + ground pools from that side's average color
  cx.globalCompositeOperation = "lighter";
  for (let side = 0; side < 2; side++) {
    const w = wash[side];
    if (!w[4]) continue;
    const inv = 1 / w[4];
    const r = w[0] * inv | 0, g = w[1] * inv | 0, b = w[2] * inv | 0;
    const a = Math.min(1, w[3] * inv * 1.5);
    const ccx = GX + (side ? 1.5 : 0.5) * CW, ccy = GY + CW / 2;
    const wg2 = cx.createRadialGradient(ccx, ccy, 20, ccx, ccy, 260);
    wg2.addColorStop(0, `rgba(${r},${g},${b},${0.26 * a})`);
    wg2.addColorStop(1, "rgba(0,0,0,0)");
    cx.fillStyle = wg2; cx.fillRect(ccx - 260, ccy - 260, 520, 520);
    const gy = GROUND_Y + 26;
    const gg = cx.createRadialGradient(ccx, gy, 10, ccx, gy, 220);
    gg.addColorStop(0, `rgba(${r},${g},${b},${0.16 * a})`);
    gg.addColorStop(1, "rgba(0,0,0,0)");
    cx.save(); cx.translate(ccx, gy); cx.scale(1, 0.25); cx.translate(-ccx, -gy);
    cx.fillStyle = gg; cx.fillRect(ccx - 220, gy - 220, 440, 440);
    cx.restore();
  }
  cx.globalCompositeOperation = "source-over";

  cx.fillStyle = "rgba(255,255,255,0.30)"; cx.font = "12px system-ui";
  cx.fillText("12 ft × 6 ft — two 6 ft curtains · ~3.6 in LED pitch", 14, HH - 14);
}
function drawPine(cx, x, baseY, h) {
  cx.fillStyle = "#0a0f0a";
  for (let i = 0; i < 3; i++) {
    const w = h * (0.55 - i * 0.13), y = baseY - h * (0.35 + i * 0.3);
    cx.beginPath(); cx.moveTo(x, y - h * 0.34); cx.lineTo(x - w / 2, y); cx.lineTo(x + w / 2, y);
    cx.closePath(); cx.fill();
  }
  cx.fillRect(x - 4, baseY - 14, 8, 14);
}

function drawWindow(cx, x, y, lit) {
  const w = 90, h = lit ? 120 : 135;
  cx.fillStyle = "#0c0f16"; cx.fillRect(x - 6, y - 6, w + 12, h + 12);
  if (lit) {
    const wg = cx.createLinearGradient(0, y, 0, y + h);
    wg.addColorStop(0, "rgba(255,186,96,0.5)"); wg.addColorStop(1, "rgba(255,150,60,0.28)");
    cx.fillStyle = wg;
  } else {
    cx.fillStyle = "#0f1622";
  }
  cx.fillRect(x, y, w, h);
  if (!lit) {  // faint moon sheen so dark glass isn't a dead rectangle
    const sh = cx.createLinearGradient(x, y, x + w, y + h);
    sh.addColorStop(0, "rgba(160,180,220,0.10)");
    sh.addColorStop(0.4, "rgba(160,180,220,0.02)");
    sh.addColorStop(1, "rgba(160,180,220,0)");
    cx.fillStyle = sh; cx.fillRect(x, y, w, h);
  }
  if (lit) {  // plant silhouette on the sill
    cx.fillStyle = "rgba(20,12,6,0.55)";
    cx.fillRect(x + 10, y + h - 24, 14, 24);
    cx.beginPath(); cx.arc(x + 17, y + h - 28, 9, 0, 7); cx.fill();
  }
  cx.strokeStyle = "#0c0f16"; cx.lineWidth = 3;
  cx.beginPath();
  cx.moveTo(x + w / 2, y); cx.lineTo(x + w / 2, y + h);
  cx.moveTo(x, y + h / 3); cx.lineTo(x + w, y + h / 3);
  cx.moveTo(x, y + 2 * h / 3); cx.lineTo(x + w, y + 2 * h / 3);
  cx.stroke(); cx.lineWidth = 1;
  cx.strokeStyle = "rgba(255,255,255,0.06)"; cx.strokeRect(x, y, w, h);
  if (lit) {
    const hg = cx.createRadialGradient(x + w / 2, y + h / 2, 10, x + w / 2, y + h / 2, 110);
    hg.addColorStop(0, "rgba(255,170,80,0.10)"); hg.addColorStop(1, "rgba(255,170,80,0)");
    cx.fillStyle = hg; cx.fillRect(x - 110, y - 110, w + 220, h + 220);
  }
}

function drawDoor(cx, x, y) {
  cx.fillStyle = "#0c0f16"; cx.fillRect(x - 6, y - 6, 102, 212);
  cx.fillStyle = "#2a2015"; cx.fillRect(x, y, 90, 204);
  cx.strokeStyle = "rgba(0,0,0,0.45)";
  cx.strokeRect(x + 10, y + 12, 70, 76);
  cx.strokeRect(x + 10, y + 100, 70, 80);
  cx.fillStyle = "#c9a86a"; cx.beginPath(); cx.arc(x + 78, y + 106, 3, 0, 7); cx.fill();
}
// --------------------------------------------------------------- main loop
function tick(t) {
  if (view === "house") {
    renderHouse(t || 0);
  } else if (dirty) {
    renderGrid();
    dirty = false;
  }
  requestAnimationFrame(tick);
}

function setPlaying(p) {
  playing = p;
  $("btnPlay").textContent = p ? "⏸ Stop" : "▶ Play";
  if (playTimer) { clearInterval(playTimer); playTimer = null; }
  if (p) {
    playTimer = setInterval(() => {
      cur = (cur + 1) % frames.length;
      dirty = true;
      updateStatus();
    }, 1000 / fps);
  }
}

// ---------------------------------------------------------------- timeline
function renderThumbs() {
  const box = $("thumbs");
  box.innerHTML = "";
  frames.forEach((f, i) => {
    const d = document.createElement("div");
    d.className = "thumb" + (i === cur ? " sel" : "");
    const cv = document.createElement("canvas");
    cv.width = W; cv.height = H;
    const cx = cv.getContext("2d");
    cx.fillStyle = "#000"; cx.fillRect(0, 0, W, H);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const px = f[y * W + x];
      if (px) { cx.fillStyle = cssRgb(px); cx.fillRect(x, y, 1, 1); }
    }
    const idx = document.createElement("span");
    idx.className = "idx"; idx.textContent = i + 1;
    d.appendChild(cv); d.appendChild(idx);
    d.onclick = () => { cur = i; dirty = true; renderThumbs(); updateStatus(); };
    box.appendChild(d);
  });
  $("tlCount").textContent = `${frames.length}/${frameCap()} frames · cap = Max frames setting`;
}

function selectFrame(i) {
  cur = Math.max(0, Math.min(frames.length - 1, i));
  dirty = true; renderThumbs(); updateStatus();
}
/* Device/app frame ceiling: the vendor app caps manual animations at 20
 * frames and longer uploads render garbled. Every edit and import is
 * constrained to it; configurable until the curtains get our own
 * controller. */
function frameCap() {
  const v = Math.round(+$("maxFrames").value);
  return v >= 1 ? Math.min(255, v) : 20;
}
/* Blend falloff weight (0-95): share of the previous smoothed frame each
 * blended frame keeps — exponential falloff across the loop. */
function blendWeight() {
  const v = Math.round(+$("blendW").value);
  return v >= 0 ? Math.min(95, v) : 0;
}
/* Safety net for generated lists: fit an over-cap sequence down (whole
 * cycles, so the wrap stays clean) instead of truncating it. */
function fitToCap(list, mode) {
  const cap = frameCap();
  if (list.length <= cap) return list;
  log(`frame cap ${cap}: fitting ${list.length} frames`, "error");
  return fitScene(list, cap, mode || "interp");
}
function insertFrames(list, at) {
  const cap = frameCap();
  if (frames.length >= cap) {
    log(`frame cap ${cap} reached (Max frames) — raise it to add more`, "error");
    return;
  }
  if (frames.length + list.length > cap) {
    log(`frame cap ${cap}: only ${cap - frames.length} frame(s) fit`, "error");
    list = list.slice(0, cap - frames.length);
  }
  frames.splice(at, 0, ...list);
  selectFrame(at);
  afterEdit();
}

// --------------------------------------------------------------- generators
function hsvPx(hue, sat = 1, val = 1) {
  const [r, g, b] = hsvToRgb(((hue % 360) + 360) % 360 / 360, sat, val);
  return rgbToPx(r, g, b);
}

function genHeart(n = 8) {
  const HEART = [
    "....................", "....................", "....................", "....................",
    "....XXXX....XXXX....", "...XXXXXX..XXXXXX...", "..XXXXXXXXXXXXXXXX..", "..XXXXXXXXXXXXXXXX..",
    "..XXXXXXXXXXXXXXXX..", "...XXXXXXXXXXXXXX...", "....XXXXXXXXXXXX....", ".....XXXXXXXXXX.....",
    "......XXXXXXXX......", ".......XXXXXX.......", "........XXXX........", ".........XX.........",
    "....................", "....................", "....................", "....................",
  ];
  const out = [];
  for (let i = 0; i < n; i++) {
    const scale = 0.75 + 0.25 * Math.sin((i / n) * 2 * Math.PI);
    const f = new Uint16Array(N);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const sx = Math.round((x - W / 2) / scale + 10);
      const sy = Math.round((y - H / 2) / scale + 10);
      if (sx >= 0 && sx < 20 && sy >= 0 && sy < 20 && HEART[sy][sx] === "X")
        f[y * W + x] = hsvPx(350 + i * (360 / n) + x * 3);
    }
    out.push(f);
  }
  return out;
}

function genRainbow(n = 16, radial = false) {
  const out = [];
  for (let i = 0; i < n; i++) {
    const f = new Uint16Array(N);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const hue = radial
        ? Math.hypot(x - W / 2, y - H / 2) * 18 - i * (360 / n)
        : x * (360 / W) * 2 - i * (360 / n) + y * 6;
      f[y * W + x] = hsvPx(hue);
    }
    out.push(f);
  }
  return out;
}

function genSparkle(n = 12, density = 0.06, seed = 1) {
  let s = seed;
  const rnd = () => (s = (s * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  const pts = [];
  for (let i = 0; i < N * density; i++) pts.push([Math.floor(rnd() * W), Math.floor(rnd() * H)]);
  const out = [];
  for (let i = 0; i < n; i++) {
    const f = new Uint16Array(N);
    for (const [x, y] of pts) {
      if ((x * 7 + y * 13 + i * 5) % 3 === 0)
        f[y * W + x] = hsvPx(x * 9 + y * 5 + i * 30, 0.4, 1);
    }
    out.push(f);
  }
  return out;
}

/* Shift a frame; wrap = torus (content re-enters the other side),
 * wrap off = content exits and the frame empties. */
function shiftFrame(src, o, off) {
  const f = new Uint16Array(N);
  const gw = o.wrap ? (o.gutter || 0) : 0;
  const vert = o.dir === "up" || o.dir === "down";
  const PW = W + (vert ? 0 : gw), PH = H + (vert ? gw : 0);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    let sx, sy;
    if (o.dir === "left") { sy = y; sx = x + off; }
    else if (o.dir === "right") { sy = y; sx = x - off; }
    else if (o.dir === "up") { sy = y + off; sx = x; }
    else { sy = y - off; sx = x; }
    if (o.wrap) {
      sx = ((sx % PW) + PW) % PW; sy = ((sy % PH) + PH) % PH;
      if (sx >= W || sy >= H) continue;   // gutter band stays off
    } else if (sx < 0 || sx >= W || sy < 0 || sy >= H) continue;
    f[y * W + x] = src[sy * W + sx];
  }
  return f;
}

/* Blend-mode temporal smoothing, shared by scene blend and scroll blend:
 * exponential falloff — each frame keeps (1 - w) of itself and takes w of
 * the previous smoothed frame, seeding from the last frame so the loop seam
 * blends too. w is the blend weight setting (0 = off). */
function temporalSmooth(out, w) {
  const T = out.length;
  if (!(w > 0) || T < 2) return out;
  const t = Math.min(95, w) / 100;
  const sm = new Array(T);
  let prev = out[T - 1];
  for (let i = 0; i < T; i++) {
    sm[i] = lerpFrame(out[i], prev, t);
    prev = sm[i];
  }
  return sm;
}

/* Scroll fit: exactly T frames over C whole wrap periods, so the loop seam
 * lands on frame 1 no matter what T is; mode interpolates between wrap
 * positions exactly like the A/B scene interp (none / pick / blend).
 * src is a single frame or a whole sequence (resampled over whole cycles). */
function genScroll(src, o) {
  const T = o.steps;
  const vert = o.dir === "up" || o.dir === "down";
  const period = (vert ? H : W) + (o.wrap ? (o.gutter || 0) : 0);
  const seq = Array.isArray(src) ? src : null;
  const n = seq ? seq.length : 1;
  const cyclesSrc = seq ? Math.max(1, Math.round(T / n)) : 1;
  const C = o.wrap ? Math.max(1, Math.round((o.speed * T) / period)) : 0;
  const out = new Array(T);
  for (let i = 0; i < T; i++) {
    let base = src;
    if (seq) {
      const ph = (i * n * cyclesSrc) / T;
      const i0 = Math.floor(ph) % n, t = ph - Math.floor(ph);
      base = t === 0 ? seq[i0] : lerpFrame(seq[i0], seq[(i0 + 1) % n], t);
    }
    const off = o.wrap ? (i * C * period) / T : i * o.speed;
    const i0 = Math.floor(off);
    const t = o.mode === "none" ? 0 : off - i0;
    const f0 = shiftFrame(base, o, i0);
    out[i] = t === 0 ? f0 : lerpFrame(f0, shiftFrame(base, o, i0 + 1), t);
  }
  return o.mode === "blend" ? temporalSmooth(out, blendWeight()) : out;
}

function scaleFrame(src, factor) {
  const f = new Uint16Array(N);
  for (let i = 0; i < N; i++) {
    const px = src[i];
    if (!px) continue;
    const [r, g, b] = pxToRgb(px);
    f[i] = rgbToPx(Math.round(r * factor), Math.round(g * factor), Math.round(b * factor));
  }
  return f;
}

function genFade(src, n = 8, toBlack = true) {
  const out = [];
  for (let i = 0; i < n; i++) {
    let f = i / Math.max(1, n - 1);
    if (!toBlack) f = 1 - f;
    out.push(scaleFrame(src, f));
  }
  return out;
}

function genPulse(src, n = 10) {
  const out = [];
  for (let i = 0; i < n; i++) {
    out.push(scaleFrame(src, 0.35 + 0.65 * Math.abs(Math.sin((i / n) * Math.PI))));
  }
  return out;
}

// --------------------------------------------------------------- marquee
// Rasterize any browser-available font to per-LED coverage on a
// supersampled canvas, then scroll the raster across the 40x20 grid.
// Per-char advance + kerning lets kerning work everywhere (ctx.letterSpacing
// is Chrome-only); AA option maps coverage to brightness (smooth) or
// thresholds it (crisp).
const MQ_FONTS = ["system-ui", "Arial", "Helvetica", "Verdana", "Trebuchet MS",
                  "Georgia", "Times New Roman", "Courier New", "monospace",
                  "Impact", "Comic Sans MS", "cursive", "fantasy"];
const MQ_SS = 8;                        // canvas px per LED

function rasterMarquee(o) {
  const font = `${o.size * MQ_SS}px ${o.family}`;
  const cv = document.createElement("canvas");
  const cx = cv.getContext("2d");
  cx.font = font;
  const chars = [...o.text];
  const kern = o.kern * MQ_SS;
  const ws = chars.map(ch => cx.measureText(ch).width);
  cv.width = Math.ceil(ws.reduce((a, b) => a + b, 0) + kern * Math.max(0, chars.length - 1)) + 2 * MQ_SS;
  cv.height = Math.ceil(o.size * MQ_SS * 1.5);
  cx.font = font;
  cx.textBaseline = "middle";
  cx.fillStyle = "#fff";
  let x = MQ_SS;
  chars.forEach((ch, i) => { cx.fillText(ch, x, cv.height / 2); x += ws[i] + kern; });
  const d = cx.getImageData(0, 0, cv.width, cv.height).data;
  const cw = Math.ceil(cv.width / MQ_SS), ch = Math.ceil(cv.height / MQ_SS);
  const cov = new Float32Array(cw * ch);
  for (let y = 0; y < ch; y++) for (let x2 = 0; x2 < cw; x2++) {
    let s = 0, n = 0;
    for (let sy = 0; sy < MQ_SS; sy++) for (let sx = 0; sx < MQ_SS; sx++) {
      const p = (y * MQ_SS + sy) * cv.width * 4 + (x2 * MQ_SS + sx) * 4 + 3;
      if (p < d.length) { s += d[p]; n++; }
    }
    cov[y * cw + x2] = n ? s / n / 255 : 0;
  }
  return { cov, cw, ch };
}

function genMarquee(o) {
  if (o.dir === "up" || o.dir === "down") return genMarqueeV(o);
  const { cov, cw, ch } = rasterMarquee(o);
  const [r, g, b] = o.rgb;
  // raster edge starts just off-screen and ends fully past the other side
  const start = o.dir === "left" ? W : -cw;
  const end = o.dir === "left" ? -cw : W;
  const n = o.loop > 0 ? Math.max(8, o.loop | 0)
    : Math.max(8, Math.ceil((cw + W) / o.speed));
  const out = [];
  for (let i = 0; i < n; i++) {
    const p = Math.round(start + (end - start) * (i / (n - 1)));
    const f = new Uint16Array(N);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      let rx = x - p + o.offx;
      let ry = y + o.offy;
      if (o.waveAmp && o.waveCyc && cw)
        ry += Math.round(o.waveAmp * Math.sin(2 * Math.PI * o.waveCyc * (rx / cw)));
      if (rx < 0 || ry < 0 || rx >= cw || ry >= ch) continue;
      let v = cov[ry * cw + rx];
      if (!o.aa) v = v > 0.5 ? 1 : 0;
      if (v > 0) f[y * W + x] = rgbToPx(r * v, g * v, b * v);
    }
    out.push(f);
  }
  return out;
}

/* Vertical scrolls: words stacked one per line, stepping one word at a
 * time; scale in/out lerp each word's size for a star-wars crawl. */
function genMarqueeV(o) {
  const words = o.text.split(/\s+/).filter(Boolean);
  if (!words.length) words.push(" ");
  const nW = words.length;
  // words raster at native size; the star-wars trapezoid is applied at
  // render time from each screen row's physical position, so a word keystone
  // continuously as it travels instead of being rescaled once per word
  const rasters = words.map(wd => rasterMarquee({ ...o, text: wd }));
  const gap = 1;
  const stackH = rasters.reduce((a, r) => a + r.ch + gap, 0);
  const stackW = Math.max(...rasters.map(r => r.cw));
  const cov = new Float32Array(stackW * stackH);
  let y0 = 0;
  for (const r of rasters) {
    const xo = Math.floor((stackW - r.cw) / 2);
    for (let y = 0; y < r.ch; y++) for (let x = 0; x < r.cw; x++)
      cov[(y0 + y) * stackW + xo + x] = r.cov[y * r.cw + x];
    y0 += r.ch + gap;
  }

  const down = o.dir === "down";
  const [r, g, b] = o.rgb;
  // continuous per-pixel scroll; words enter one at a time as they rise
  const start = down ? -stackH : H;
  const end = down ? H : -stackH;
  const n = o.loop > 0 ? Math.max(8, o.loop | 0)
    : Math.max(8, Math.ceil((stackH + H) / o.speed));
  const out = [];
  for (let i = 0; i < n; i++) {
    const p = Math.round(start + (end - start) * (i / (n - 1)));
    const f = new Uint16Array(N);
    for (let y = 0; y < H; y++) {
      // trapezoid: scale lerps from scale in at the screen edge content
      // enters (bottom for up, top for down) to scale out at the far edge
      const t = down ? y / (H - 1) : (H - 1 - y) / (H - 1);
      const s = o.scaleA + (o.scaleB - o.scaleA) * t;
      for (let x = 0; x < W; x++) {
        let rx = Math.round((stackW - 1) / 2 + (x + o.offx - (W - 1) / 2) / s);
        const ry = y - p + o.offy;
        if (ry < 0 || ry >= stackH || rx < 0 || rx >= stackW) continue;
        if (o.waveAmp && o.waveCyc)
          rx += Math.round(o.waveAmp * Math.sin(2 * Math.PI * o.waveCyc * (ry / stackH)));
        if (rx < 0 || rx >= stackW) continue;
        let v = cov[ry * stackW + rx];
        if (!o.aa) v = v > 0.5 ? 1 : 0;
        if (v > 0) f[y * W + x] = rgbToPx(r * v, g * v, b * v);
      }
    }
    out.push(f);
  }
  return out;
}

/* Resample a source animation onto exactly T frames so both sides of a
 * combined timeline start and end on their own cycle boundary.
 *  speed  — playback rate vs the other side (0.5 slower / 1 normal / 2
 *           faster): stretches or compresses whole native cycles across T
 *  none   — hard stride, no skipping, end-of-sequence jump remains
 *  interp — whole cycles, nearest source frame per phase: plain clone/drop,
 *           nothing blended between frames
 *  blend  — fractional-phase lerp plus exponential-falloff temporal
 *           smoothing (blend weight setting) */
function fitScene(seq, T, mode, speed) {
  const n = seq.length;
  const s = speed || 1;
  const out = new Array(T);
  if (mode === "none") {
    for (let i = 0; i < T; i++) out[i] = seq[Math.floor(i * s) % n];
    return out;
  }
  const c = Math.max(1, Math.round((T / n) * s));   // whole cycles over T
  const pick = mode === "interp";
  for (let i = 0; i < T; i++) {
    const ph = (i * n * c) / T;                     // whole cycles across T
    const i0 = Math.floor(ph) % n;
    if (pick) { out[i] = seq[Math.round(ph) % n]; continue; }
    const t = ph - Math.floor(ph);
    out[i] = t === 0 ? seq[i0] : lerpFrame(seq[i0], seq[(i0 + 1) % n], t);
  }
  if (mode === "blend") return temporalSmooth(out, blendWeight());
  return out;
}

// ------------------------------------------------------- append / overlap
/* Overlap composite: black in the generated layer is transparent, so the
 * existing frame shows through; anything else replaces it. */
function blendPx(dst, src) {
  const out = new Uint16Array(N);
  for (let i = 0; i < N; i++) out[i] = src[i] || dst[i];
  return out;
}
// ------------------------------------------------- image / GIF import
/* Minimal GIF89a decoder: LZW, interlace, disposal compositing. Transparent
 * pixels keep the previous composite; the curtain flattens onto black. */
function lzwDecode(u, p, minCode, want) {
  const clear = 1 << minCode, eoi = clear + 1;
  let size = minCode + 1, next = eoi + 1;
  const dict = new Array(next);
  for (let i = 0; i < clear; i++) dict[i] = [i];
  dict[clear] = []; dict[eoi] = [];
  const out = [];
  let acc = 0, bits = 0, prev = null, done = false, q = p;
  while (!done && out.length < want) {
    while (bits < size) {
      if (q >= u.length) { done = true; break; }
      acc |= u[q++] << bits; bits += 8;
    }
    if (bits < size) break;
    const code = acc & ((1 << size) - 1);
    acc >>= size; bits -= size;
    if (code === clear) { size = minCode + 1; next = eoi + 1; prev = null; continue; }
    if (code === eoi) break;
    let s;
    if (code < dict.length && dict[code]) s = dict[code];
    else if (code === next && prev) s = prev.concat(prev[0]);
    else break;
    for (const v of s) { out.push(v); if (out.length >= want) break; }
    if (prev) {
      dict[next++] = prev.concat(s[0]);
      if (next === (1 << size) && size < 12) size++;
    }
    prev = s;
  }
  return { out, end: q };
}
function decodeGif(buf) {
  const u = new Uint8Array(buf);
  if (u[0] !== 0x47 || u[1] !== 0x49 || u[2] !== 0x46) throw new Error("not a GIF");
  let p = 6;
  const u16 = () => { const v = u[p] | (u[p + 1] << 8); p += 2; return v; };
  const w = u16(), h = u16();
  const packed = u[p++];
  const bgIdx = u[p++]; u[p++];
  let gct = null;
  if (packed & 0x80) { const n = 2 << (packed & 7); gct = u.slice(p, p + n * 3); p += n * 3; }
  // disposal=2 restores to this colour, not to black
  const bgColor = gct ? [gct[bgIdx * 3], gct[bgIdx * 3 + 1], gct[bgIdx * 3 + 2]] : [0, 0, 0];
  const skip = () => { while (u[p]) p += 1 + u[p]; p++; };
  const comp = new Uint8ClampedArray(w * h * 4);
  const frames = [], delays = [];
  let disp = 0, trans = -1, pendDelay = 0;
  let lastDisp = 0, lastRegion = null, lastBefore = null;
  while (p < u.length) {
    const b = u[p++];
    if (b === 0x3b) break;
    if (b === 0x21) {
      const label = u[p++];
      if (label === 0xf9) {
        const sz = u[p++];
        if (sz >= 4) {
          const pk = u[p];
          disp = (pk >> 2) & 7;
          trans = (pk & 1) ? u[p + 3] : -1;
          pendDelay = u[p + 1] | (u[p + 2] << 8);
        }
        p += sz;
      }
      skip();
      continue;
    }
    if (b !== 0x2c) break;
    const left = u16(), top = u16(), fw = u16(), fh = u16();
    const pk = u[p++];
    const inter = (pk >> 6) & 3;
    let table = gct;
    if (pk & 0x80) { const n = 2 << (pk & 7); table = u.slice(p, p + n * 3); p += n * 3; }
    const minCode = u[p++];
    const chunks = [];
    let total = 0;
    while (u[p]) { const n = u[p]; chunks.push(u.slice(p + 1, p + 1 + n)); total += n; p += 1 + n; }
    p++;
    const data = new Uint8Array(total);
    let off = 0;
    for (const c of chunks) { data.set(c, off); off += c.length; }
    const dec = lzwDecode(data, 0, minCode, fw * fh);
    if (lastRegion) {
      if (lastDisp === 2) {
        for (let y = lastRegion.y; y < lastRegion.y + lastRegion.h && y < h; y++)
          for (let x = lastRegion.x; x < lastRegion.x + lastRegion.w && x < w; x++) {
            const o = (y * w + x) * 4;
            comp[o] = bgColor[0]; comp[o + 1] = bgColor[1]; comp[o + 2] = bgColor[2];
            comp[o + 3] = 255;
          }
      } else if (lastDisp === 3 && lastBefore) comp.set(lastBefore);
    }
    lastBefore = comp.slice();
    const rows = [];
    if (inter) for (const [st, step] of [[0, 8], [4, 8], [2, 4], [1, 2]])
      for (let r = st; r < fh; r += step) rows.push(r);
    else for (let r = 0; r < fh; r++) rows.push(r);
    for (let k = 0; k < dec.out.length; k++) {
      const row = (k / fw) | 0, r = inter ? rows[row] : row, c = k % fw;
      const X = left + c, Y = top + r;
      if (r === undefined || c >= fw || X >= w || Y >= h) continue;
      const ci = dec.out[k];
      const o = (Y * w + X) * 4;
      if (ci === trans) {
        // transparent index means "off" on this curtain, not "keep previous"
        comp[o] = comp[o + 1] = comp[o + 2] = 0;
        comp[o + 3] = 255;
        continue;
      }
      comp[o] = table ? table[ci * 3] : 0;
      comp[o + 1] = table ? table[ci * 3 + 1] : 0;
      comp[o + 2] = table ? table[ci * 3 + 2] : 0;
      comp[o + 3] = 255;
    }
    lastDisp = disp; lastRegion = { x: left, y: top, w: fw, h: fh };
    frames.push(comp.slice());
    delays.push(pendDelay ? pendDelay * 10 : 100);
    disp = 0; trans = -1; pendDelay = 0;
  }
  if (!frames.length) throw new Error("no image frames in GIF");
  return { w, h, frames, delays };
}
function denoiseRGBA(d, sharp, poster) {
  if (sharp > 0) {
    const k = (sharp / 100) * 1.5;
    const blur = new Uint8ClampedArray(d.length);
    for (let y = 0; y < 20; y++) for (let x = 0; x < 40; x++)
      for (let c = 0; c < 3; c++) {
        let s = 0, n = 0;
        for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
          const yy = y + dy, xx = x + dx;
          if (yy < 0 || xx < 0 || yy >= 20 || xx >= 40) continue;
          s += d[(yy * 40 + xx) * 4 + c]; n++;
        }
        blur[(y * 40 + x) * 4 + c] = s / n;
      }
    for (let i = 0; i < 40 * 20; i++) for (let c = 0; c < 3; c++) {
      const o = i * 4 + c;
      d[o] = Math.max(0, Math.min(255, d[o] + k * (d[o] - blur[o])));
    }
  }
  if (poster > 0) {
    const m = poster - 1;
    for (let i = 0; i < d.length; i += 4) for (let c = 0; c < 3; c++)
      d[i + c] = Math.round(d[i + c] / 255 * m) / m * 255;
  }
}
function shrinkRGBA(src, w, h, sharp, poster, sx, sy, ox, oy) {
  sx = sx || 1; sy = sy || 1; ox = ox || 0; oy = oy || 0;
  const a = document.createElement("canvas");
  a.width = w; a.height = h;
  a.getContext("2d").putImageData(new ImageData(src, w, h), 0, 0);
  const b = document.createElement("canvas");
  b.width = 40; b.height = 20;
  const cx = b.getContext("2d");
  cx.imageSmoothingEnabled = true; cx.imageSmoothingQuality = "high";
  cx.drawImage(a, (40 - 40 * sx) / 2 + ox, (20 - 20 * sy) / 2 + oy, 40 * sx, 20 * sy);
  const d = cx.getImageData(0, 0, 40, 20).data;
  denoiseRGBA(d, sharp, poster);
  return d;
}
function rgbaToFrame(rgba) {
  const f = new Uint16Array(N);
  for (let i = 0; i < N; i++) {
    const o = i * 4;
    f[i] = rgbToPx(rgba[o], rgba[o + 1], rgba[o + 2]);
  }
  return f;
}
async function loadImportSource(file) {
  const isGif = /\.gif$/i.test(file.name) || file.type === "image/gif";
  if (isGif) {
    const gif = decodeGif(await file.arrayBuffer());
    return { w: gif.w, h: gif.h, frames: gif.frames, delays: gif.delays, gif: true };
  }
  const bmp = await createImageBitmap(file);
  const cv = document.createElement("canvas");
  cv.width = bmp.width; cv.height = bmp.height;
  const cx = cv.getContext("2d");
  cx.fillStyle = "#000"; cx.fillRect(0, 0, bmp.width, bmp.height);
  cx.drawImage(bmp, 0, 0);
  const rgba = cx.getImageData(0, 0, bmp.width, bmp.height).data;
  const w = bmp.width, h = bmp.height;
  if (bmp.close) bmp.close();
  return { w, h, frames: [rgba], gif: false };
}
function impOpts() {
  return {
    sharp: +$("impSharp").value, poster: +$("impPoster").value,
    sx: +$("impSX").value || 1, sy: +$("impSY").value || 1,
    ox: +$("impOX").value, oy: +$("impOY").value,
    dedupe: $("impDedupe").checked,
  };
}
function impProcess(src, o) {
  const out = [], ms = [];
  for (let fi = 0; fi < src.frames.length; fi++) {
    const f = rgbaToFrame(shrinkRGBA(src.frames[fi], src.w, src.h,
      o.sharp, o.poster, o.sx, o.sy, o.ox, o.oy));
    const dt = src.delays ? src.delays[fi] || 100 : 100;
    if (o.dedupe && out.length && f.every((v, i) => v === out[out.length - 1][i])) {
      ms[ms.length - 1] += dt;   // hold time folds into the kept frame
      continue;
    }
    out.push(f); ms.push(dt);
  }
  return { frames: out, ms };
}
/* Animated preview: GIFs cycle at their own frame delays, stills are static */
let impTimer = 0, impIdx = 0, impPrevFrames = [], impPrevMs = [];
function impStopPreview() { clearTimeout(impTimer); impTimer = 0; }
function impDrawPixels(f) {
  const cv = $("impPrev"), cx = cv.getContext("2d");
  cx.clearRect(0, 0, cv.width, cv.height);
  if (!f) return;
  for (let y = 0; y < 20; y++) for (let x = 0; x < 40; x++) {
    const [r, g, b] = pxToRgb(f[y * 40 + x]);
    cx.fillStyle = `rgb(${r},${g},${b})`;
    cx.fillRect(x * 10, y * 10, 10, 10);
  }
}
function impRefreshPreview(src) {
  impStopPreview();
  impIdx = 0;
  if (!src) { impPrevFrames = []; impPrevMs = []; impDrawPixels(null); return; }
  const res = impProcess(src, impOpts());
  // preview what the import target actually yields, not the raw decode
  let fl = res.frames, ms = res.ms;
  if (fl.length > 1) {
    const T = Math.max(1, Math.min(frameCap(), +$("impFrames").value || fl.length));
    if (T !== fl.length) { fl = fitScene(fl, T, $("impMode").value); ms = fl.map(() => 100); }
  }
  impPrevFrames = fl; impPrevMs = ms;
  const tick = () => {
    if (!impPrevFrames.length) return;
    impDrawPixels(impPrevFrames[impIdx % impPrevFrames.length]);
    const ms = impPrevMs[impIdx % impPrevMs.length] || 100;
    impIdx++;
    impTimer = setTimeout(tick, Math.min(500, Math.max(40, ms)));
  };
  tick();
}
function lerpFrame(a, b, t) {
  const out = new Uint16Array(N);
  for (let i = 0; i < N; i++) {
    const [ar, ag, ab] = pxToRgb(a[i]), [br, bg, bb] = pxToRgb(b[i]);
    out[i] = rgbToPx(ar + (br - ar) * t, ag + (bg - ag) * t, ab + (bb - ab) * t);
  }
  return out;
}
function frameDiff(a, b) {
  let s = 0;
  for (let i = 0; i < N; i++) {
    const [ar, ag, ab] = pxToRgb(a[i]), [br, bg, bb] = pxToRgb(b[i]);
    s += Math.abs(ar - br) + Math.abs(ag - bg) + Math.abs(ab - bb);
  }
  return s / N;
}
/* Repeat `tail` up to `len` frames.  If the sequence is already cyclic
 * (rainbow-style: the wrap jump is no bigger than an ordinary step) exact
 * tiling is smooth and a crossfade would only smear it; otherwise the first
 * w frames of each repeat crossfade (smoothstep) from the previous repeat's
 * tail so the wrap is a clean dissolve instead of a jump. */
function tileFrames(tail, len) {
  const n = tail.length;
  const out = [];
  if (n < 2) { for (let i = 0; i < len; i++) out.push(tail[i % n]); return out; }
  let dTyp = 0, cnt = 0;
  for (let i = 1; i < n; i += 2) { dTyp += frameDiff(tail[i - 1], tail[i]); cnt++; }
  dTyp /= cnt || 1;
  const cyclic = frameDiff(tail[n - 1], tail[0]) <= dTyp * 1.6 + 0.5;
  const w = cyclic ? 0 : Math.min(6, n >> 1);
  for (let i = 0; i < len; i++) {
    const j = i % n;
    let f = tail[j];
    if (!cyclic && i >= n && j < w) {
      let t = (j + 1) / (w + 1);
      t = t * t * (3 - 2 * t);
      f = lerpFrame(tail[n - w + j], tail[j], t);
    }
    out.push(f);
  }
  return out;
}
/* Apply a generated list per the apply-mode select:
 *  append  — insert after the current frame (old behavior)
 *  overlap — composite from the current frame, wrapping within the timeline
 *  extend  — overlap, but repeat (crossfaded) the existing frames first so
 *            the sequence grows to cover the generated list */
function applyGenList(list) {
  pushUndoSeq();
  const mode = $("applyMode").value;
  if (mode === "append") { insertFrames(list, cur + 1); return mode; }
  if (mode === "overlap") {
    // composite from the current frame, wrapping within the timeline;
    // the sequence length never grows. A list longer than the timeline would
    // stack several passes per frame (last write wins, phases scrambled), so
    // it is resampled onto whole cycles of the timeline first.
    const n = frames.length;
    const lay = list.length > n ? fitScene(list, n, "interp") : list;
    for (let i = 0; i < lay.length; i++) {
      const idx = (cur + i) % n;
      frames[idx] = blendPx(frames[idx], lay[i]);
    }
    selectFrame(cur);
    afterEdit();
    return mode;
  }
  const head = frames.slice(0, cur);
  const tail = frames.slice(cur);
  // repeat the existing animation a rounded-up whole number of times so the
  // timeline ends on a cycle boundary instead of truncating mid-cycle; the
  // generated list is resampled onto that same length in whole cycles so it
  // neither restarts mid-timeline nor stops short of it
  const len = tail.length * Math.max(1, Math.ceil(list.length / tail.length));
  const lay = fitScene(list, len, "interp");
  const seg = tileFrames(tail, len).map((f, i) => blendPx(f, lay[i]));
  frames = head.concat(seg);
  frames = fitToCap(frames);
  selectFrame(cur);
  afterEdit();
  return mode;
}

function runGen(name) {
  const src = frames[cur];
  let list = [];
  switch (name) {
    case "heart": list = genHeart(8); break;
    case "rainbow": list = genRainbow(16); break;
    case "rainbowr": list = genRainbow(16, true); break;
    case "sparkle": list = genSparkle(12); break;
    case "fadeout": list = genFade(src, 8, true); break;
    case "fadein": list = genFade(src, 8, false); break;
    case "pulse": list = genPulse(src, 10); break;
    default: return;
  }
  const mode = applyGenList(list);
  log(`generator ${name}: ${list.length} frames (${mode})`);
}

// ---------------------------------------------------------------- websocket
/* The bridge normally lives next to the page (editor/server.py).  ?bridge=
 * ws://host:port points the editor at a remote bridge (e.g. the ESP32).
 * Self-hosted by the ESP32 (HTTP :80, protocol WS :81): no param needed. */
function bridgeUrl() {
  const p = new URLSearchParams(location.search);
  if (p.get("bridge")) return p.get("bridge");
  // default http port shows up as "" in location.port
  if (location.port === "" || location.port === "80")
    return `ws://${location.hostname}:81/`;
  return `ws://${location.host}/ws`;
}

function connectWS() {
  const url = bridgeUrl();
  let socket;
  try { socket = new WebSocket(url); } catch { retryWS(); return; }
  ws = socket;
  socket.onopen = () => {
    if (ws !== socket) return;
    wsOk = true;
    log("bridge connected: " + url);
    sendWS({ t: "status" });
    if (pendingReconnect) {
      const sim = pendingReconnect; pendingReconnect = null;
      for (const slot of ["left", "right"]) {
        if (sim[slot]) doConnect(slot, null, true);
        else if (devAssign[slot]) doConnect(slot, devAssign[slot], false);
      }
    }
  };
  const lost = () => {
    if (ws !== socket) return;
    wsOk = false;
    abortTransfer("bridge disconnected; transfer cancelled");
    for (const slot of pendingConnections) finishConnection(slot);
    for (const slot of ["left", "right"]) updateSlot(slot, false, false, null, "disconnected");
    $("btnStreamStop").hidden = true;
  };
  socket.onclose = () => { lost(); if (ws === socket) retryWS(); };
  socket.onerror = lost;
  socket.onmessage = (ev) => {
    if (ws !== socket) return;
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    handleMsg(m);
  };
}
function retryWS() { setTimeout(connectWS, 2000); }

function sendWS(obj, tx = null) {
  if (activeTransfer && obj.t !== "status" && tx !== activeTransfer) {
    log("transfer in progress; wait before changing the device", "error");
    return false;
  }
  if (tx && (tx.failed || tx.socket !== ws)) return false;
  if (!ws || ws.readyState !== 1) { log("bridge not connected", "error"); return false; }
  try { ws.send(JSON.stringify(obj)); }
  catch { abortTransfer("bridge send failed"); return false; }
  return true;
}

function beginTransfer(kind) {
  if (activeTransfer) { log("transfer already in progress", "error"); return null; }
  if (pendingConnections.size) { log("device assignment in progress; wait before transferring", "error"); return null; }
  if (!ws || ws.readyState !== 1) { log("bridge not connected", "error"); return null; }
  const tx = { kind, socket: ws, failed: false, waits: new Map(), controls: [] };
  activeTransfer = tx;
  setPlaying(false);
  painting = false; preview = null; lastCell = null; dirty = true;
  document.querySelectorAll("button, input, select, textarea").forEach(el => {
    if (el.id === "btnStatus") return;
    tx.controls.push([el, el.disabled]);
    el.disabled = true;
  });
  return tx;
}

function finishTransfer(tx) {
  if (activeTransfer !== tx) return;
  for (const settle of tx.waits.values()) settle(false);
  for (const [el, disabled] of tx.controls) el.disabled = disabled;
  activeTransfer = null;
  $("progressWrap").hidden = true;
}

function abortTransfer(message) {
  const tx = activeTransfer;
  if (!tx || tx.failed) return;
  tx.failed = true;
  log(message, "error");
  for (const settle of tx.waits.values()) settle(false);
}

function waitTransfer(tx, key, timeout) {
  if (tx.failed || tx.socket !== ws) return Promise.resolve(false);
  return new Promise(resolve => {
    const settle = ok => { clearTimeout(to); tx.waits.delete(key); resolve(ok); };
    const to = setTimeout(() => {
      abortTransfer(`${key} timed out; transfer cancelled`);
    }, timeout);
    tx.waits.set(key, settle);
  });
}

async function sendAndWait(tx, key, timeout, make) {
  const ack = waitTransfer(tx, key, timeout);
  // The callback owns sendWS: never send its boolean return value.
  if (tx.failed || !make()) abortTransfer("transfer send failed");
  return await ack && !tx.failed;
}

/* Stop-and-wait: register before sending, accept only this frame's ACK,
 * and never resume a cancelled transfer on a fresh bridge connection. */
async function sendFrames(n, make, tx = activeTransfer) {
  if (!tx) return false;
  for (let i = 0; i < n; i++) {
    if (!await sendAndWait(tx, `frame_ok:${i}`, 2500, () => make(i))) return false;
  }
  return true;
}

function handleMsg(m) {
  switch (m.t) {
    case "scan_result":
      renderScanList(m.devices, m.error);
      break;
    case "connect_result":
      finishConnection(m.slot);
      updateSlot(m.slot, m.ok, m.sim, m.address);
      log(`${m.slot}: ${m.ok ? (m.sim ? "virtual curtain connected" : "connected") : "connect failed"}`, m.ok ? "ok" : "error");
      break;
    case "connecting":
      waitConnection(m.slot);
      updateSlot(m.slot, false, m.sim, m.address, "connecting");
      log(`${m.slot === "left" ? "A" : "B"}: connecting…`, "info");
      break;
    case "progress": {
      if (!activeTransfer || activeTransfer.kind !== "upload" || activeTransfer.failed) break;
      const pct = Math.round((m.i / m.n) * 100);
      $("progressWrap").hidden = false;
      $("progressBar").style.width = pct + "%";
      $("progressTxt").textContent = `${m.slot === "left" ? "A" : "B"} ${m.i}/${m.n}`;
      break;
    }
    case "upload_ready":
      if (!activeTransfer?.waits.has("upload_ready")) break;
      if (m.ok === false) abortTransfer(m.msg || "upload begin rejected");
      else activeTransfer.waits.get("upload_ready")(true);
      break;
    case "upload_done": {
      const tx = activeTransfer;
      const ok = m.ok === true && tx?.kind === "upload" && !tx.failed && tx.waits.has("upload_done");
      if (m.ok === true && !ok) break;
      $("progressWrap").hidden = true;
      if (tx?.kind === "upload" && !ok) abortTransfer(m.error || m.msg || "upload failed on device");
      tx?.waits.get("upload_done")?.(ok);
      log(`${ok ? "upload done" : "upload failed"} ${JSON.stringify(m.stats || {})}`, ok ? "ok" : "error");
      break;
    }
    case "anim_started":
      if (activeTransfer && (activeTransfer.failed || !activeTransfer.waits.has("anim_started"))) break;
      activeTransfer?.waits.get("anim_started")?.(true);
      $("btnStreamStop").hidden = false;
      log(`streaming on device at ${m.fps} fps`, "ok");
      break;
    case "anim_stopped":
      $("btnStreamStop").hidden = true;
      log("device stream stopped", "ok");
      break;
    case "done":
      log(`${m.op} ok`, "ok");
      break;
    case "status_result":
      for (const slot of ["left", "right"]) {
        const d = m.devices?.[slot] || {};
        if (!pendingConnections.has(slot)) updateSlot(slot, d.connected, d.sim, d.address, "disconnected");
        if (d.sim) log(`sim ${slot}: ${d.frames} frames, mode=${d.mode}, playing=${d.playing}`);
      }
      break;
    case "frame_ok":
      if (!activeTransfer?.waits.has(`frame_ok:${m.i}`)) break;
      if (m.ok === false) abortTransfer(m.msg || `frame ${m.i} rejected`);
      else activeTransfer.waits.get(`frame_ok:${m.i}`)(true);
      break;
    case "log": log(m.msg, m.level); break;
    case "error":
      log(m.msg, "error");
      abortTransfer(m.msg || "bridge rejected transfer");
      if (pendingConnections.has(m.slot)) {
        finishConnection(m.slot);
        updateSlot(m.slot, false, false, m.address);
      }
      break;
  }
}

function log(msg, level = "info") {
  const el = $("log");
  const line = document.createElement("div");
  if (level === "error") line.className = "error";
  if (level === "ok") line.className = "ok";
  line.textContent = `${new Date().toLocaleTimeString()}  ${msg}`;
  el.appendChild(line);
  while (el.childElementCount > 200) el.removeChild(el.firstChild);
  el.scrollTop = el.scrollHeight;
}

function renderScanList(devs, err) {
  const box = $("scanList");
  box.innerHTML = "";
  if (err) log("scan: " + err, "error");
  if (!devs.length && !err) log("no IOTBT devices found (powered? connected elsewhere?)");
  for (const d of devs) {
    const row = document.createElement("div");
    row.className = "scanrow";
    row.innerHTML = `<span class="nm">${d.name || d.address}</span><span class="rssi">${d.rssi}</span>`;
    const bA = document.createElement("button");
    bA.className = "mini"; bA.textContent = "→ A";
    bA.onclick = () => doConnect("left", d.address, false);
    const bB = document.createElement("button");
    bB.className = "mini"; bB.textContent = "→ B";
    bB.onclick = () => doConnect("right", d.address, false);
    row.appendChild(bA); row.appendChild(bB);
    box.appendChild(row);
  }
}

function finishConnection(slot) {
  clearTimeout(connectionTimers.get(slot));
  connectionTimers.delete(slot);
  pendingConnections.delete(slot);
}

function waitConnection(slot) {
  finishConnection(slot);
  pendingConnections.add(slot);
  connectionTimers.set(slot, setTimeout(() => {
    finishConnection(slot);
    updateSlot(slot, false, false, null);
    log(`${slot}: connect timed out`, "error");
  }, 30000));
}

function doConnect(slot, address, sim) {
  if (activeTransfer) { log("transfer in progress; assignment unchanged", "error"); return; }
  devAssign[slot] = address;
  waitConnection(slot);
  updateSlot(slot, false, sim, address, "connecting");
  if (!sendWS({ t: "connect", slot, address: sim ? null : address, sim: !!sim })) {
    finishConnection(slot);
    updateSlot(slot, false, sim, address);
  }
}

function updateSlot(slot, ok, sim, address, state = "failed") {
  if (slot !== "left" && slot !== "right") return;
  if (address) devAssign[slot] = address;
  const assigned = address || devAssign[slot];
  const prevSim = devState[slot]?.sim ?? null,
        prevAddr = devState[slot]?.address ?? null;
  devState[slot] = ok ? { sim, address: assigned } : null;
  // the status cycle re-reports every ~0.5 s; only real changes may save
  if ((devState[slot]?.sim ?? null) !== prevSim ||
      (devState[slot]?.address ?? null) !== prevAddr) scheduleSave();
  const el = $(slot === "left" ? "slotLeft" : "slotRight");
  el.classList.toggle("connected", !!ok);
  $(slot === "left" ? "addrLeft" : "addrRight").textContent = ok
    ? (sim ? "virtual curtain" : (assigned || "connected · address unavailable"))
    : ((assigned ? `${assigned} · ` : "") + state);
}

// ------------------------------------------------------------------ actions
async function uploadAll() {
  const n = frames.length;
  if (n > 128) {
    log(`editor upload buffer supports at most 128 frames (got ${n})`, "error");
    return;
  }
  if (n > 19) log(`uploading all ${n} frames unchanged: controller capacity is unverified; 19 Present frames render correctly but the 50-frame file currently renders garbled`, "info");
  const tx = beginTransfer("upload");
  if (!tx) return;
  try {
    const speed = +$("devSpeed").value, brightness = +$("devBright").value;
    if (!await sendAndWait(tx, "upload_ready", 10000,
      () => sendWS({ t: "upload_begin", n, speed, brightness }, tx))) return;
    if (!await sendFrames(n, i => sendWS({
      t: "upload_frame", i, b64: b64(frameToWire(flipSides(frames[i])))
    }, tx), tx)) return;
    $("progressWrap").hidden = false;
    $("progressBar").style.width = "0%";
    $("progressTxt").textContent = "uploading…";
    await sendAndWait(tx, "upload_done", 180000, () => sendWS({ t: "upload_end" }, tx));
  } finally { finishTransfer(tx); }
}

/* Stream: ESP32 loops the timeline over BLE as paint commands. */
/* Device color model: e2 0c paint carries hue+brightness only (no
 * saturation) and the radio budget is ~21 paints per half-frame, so the
 * bridge quantizes each half. deviceFrame is the exact JS port of the
 * bridge's encode_paints and MUST stay in sync with it:
 *   bucket hue (15 x 8 steps) x brightness (8 x 4 steps), keep the 20
 *   fullest buckets, fold every other pixel into its nearest kept bucket
 *   (toroidal hue distance, hue weighted 2x). Off is always its own first
 *   paint (a dropped paint then leaves pixels dark, not ghosted).
 * The editor previews with this AND sends the quantized words; the bridge
 * re-quantizes idempotently. The old 10-hue x 2-brightness LUT here
 * pre-snapped every pixel before send and washed out dark content - it is
 * gone. */
function deviceFrame(words) {
  const HB = 15, BB = 8, MAXP = 20, HALF = 400;
  const out = new Uint16Array(words.length);
  for (let h = 0; h < 2; h++) {
    const base = h * HALF;
    const bcnt = new Int32Array(HB * BB);
    const bword = new Int32Array(HB * BB);
    for (let i = 0; i < HALF; i++) {
      const w = words[base + i];
      if (!w) continue;
      const hb = Math.min(((w >> 9) & 0x7F) / 8 | 0, HB - 1);
      const bb = Math.min((w & 0x1F) / 4 | 0, BB - 1);
      const k = hb * BB + bb;
      bcnt[k]++;
      if (w !== bword[k]) bword[k] = w;
    }
    const keep = new Uint8Array(HB * BB);
    for (let n = 0; n < MAXP; n++) {
      let bi = -1, best = 0;
      for (let k = 0; k < HB * BB; k++)
        if (!keep[k] && bcnt[k] > best) { best = bcnt[k]; bi = k; }
      if (bi < 0) break;
      keep[bi] = 1;
    }
    const fold = new Int16Array(HB * BB);
    for (let a = 0; a < HB; a++)
      for (let b = 0; b < BB; b++) {
        const k = a * BB + b;
        if (keep[k] || !bcnt[k]) { fold[k] = k; continue; }
        let di = -1, bd = 1 << 30;
        for (let c = 0; c < HB; c++)
          for (let d = 0; d < BB; d++) {
            if (!keep[c * BB + d]) continue;
            let dh = Math.abs(a - c); if (dh > HB / 2) dh = HB - dh;
            const dist = dh * dh * 4 + (b - d) * (b - d);
            if (dist < bd) { bd = dist; di = c * BB + d; }
          }
        fold[k] = di;
      }
    for (let i = 0; i < HALF; i++) {
      const w = words[base + i];
      if (!w) { out[base + i] = 0; continue; }
      const hb = Math.min(((w >> 9) & 0x7F) / 8 | 0, HB - 1);
      const bb = Math.min((w & 0x1F) / 4 | 0, BB - 1);
      out[base + i] = bword[fold[hb * BB + bb]];
    }
  }
  return out;
}

async function streamAll() {
  const tx = beginTransfer("stream");
  if (!tx) return;
  try {
    const n = frames.length;
    const fps = Math.max(1, Math.min(25, +$("streamFps").value || 15));
    if (!sendWS({ t: "anim_begin", n }, tx)) return;
    const ok = await sendFrames(n, i => {
      const q = deviceFrame(frames[i]);
      return sendWS({ t: "anim_frame", i, b64: b64(frameToWire(flipSides(q))) }, tx);
    }, tx);
    if (!ok) return;
    await sendAndWait(tx, "anim_started", 10000, () => sendWS({ t: "anim_start", fps }, tx));
  } finally { finishTransfer(tx); }
}

/* One-frame live send: the bridge's anim_begin retires any running stream
 * first, so this replaces the curtain's current display with exactly the
 * editor's current frame until Stop. The controller's RAM path (upload) has
 * no random-access slot write, so a slot patch means re-uploading the
 * timeline; this is the live-preview equivalent. */
async function streamSingle() {
  const tx = beginTransfer("stream");
  if (!tx) return;
  try {
    const fps = Math.max(1, Math.min(25, +$("streamFps").value || 15));
    const q = deviceFrame(frames[cur]);
    if (!sendWS({ t: "anim_begin", n: 1 }, tx)) return;
    if (!await sendFrames(1, () => sendWS({
      t: "anim_frame", i: 0, b64: b64(frameToWire(flipSides(q)))
    }, tx), tx)) return;
    if (await sendAndWait(tx, "anim_started", 10000,
      () => sendWS({ t: "anim_start", fps }, tx)))
      log(`frame ${cur + 1} sent to device (1-frame loop @ ${fps} fps)`, "ok");
  } finally { finishTransfer(tx); }
}

function setColorHex(hex) {
  color = { r: parseInt(hex.slice(1, 3), 16), g: parseInt(hex.slice(3, 5), 16), b: parseInt(hex.slice(5, 7), 16) };
  $("colorPick").value = hex;
  document.querySelectorAll(".sw").forEach(s => s.classList.toggle("sel", s.dataset.c === hex));
  scheduleSave();
}

function buildSwatches() {
  const box = $("swatches");
  for (const c of PALETTE) {
    const s = document.createElement("div");
    s.className = "sw"; s.style.background = c; s.dataset.c = c;
    s.onclick = () => setColorHex(c);
    box.appendChild(s);
  }
}

function updateStatus() {
  $("frameInfo").textContent = `frame ${cur + 1}/${frames.length} · ${W}×${H}`;
}
function updateHover(x, y) {
  $("hint").textContent = inGrid(x, y)
    ? `(${x},${y}) ${frames[cur][y * W + x] ? cssRgb(frames[cur][y * W + x]) : "off"} · curtain ${x < 20 ? "A" : "B"}`
    : "";
}

// project save / load
function saveProject() {
  const proj = {
    v: 1, w: W, h: H, fps,
    frames: frames.map(f => b64(frameToWire(f))),
  };
  const blob = new Blob([JSON.stringify(proj)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "curtain-project.json";
  a.click();
  URL.revokeObjectURL(a.href);
}
function loadProject(file) {
  const rd = new FileReader();
  rd.onload = () => {
    if (activeTransfer) { log("transfer in progress; project load cancelled", "error"); return; }
    try {
      const proj = JSON.parse(rd.result);
      if (!proj.frames || !proj.frames.length) throw new Error("no frames");
      pushUndoSeq();
      frames = proj.frames.map(b => wireToFrame(unb64(b)));
      if (frames.length > frameCap()) {
        log(`project has ${frames.length} frames over cap ${frameCap()}: fitting`, "error");
        frames = fitScene(frames, frameCap(), "interp");
      }
      if (proj.fps) { fps = proj.fps; $("fps").value = fps; $("fpsVal").textContent = fps; }
      cur = 0;
      afterEdit();
      log(`project loaded: ${frames.length} frames`, "ok");
    } catch (e) { log("load failed: " + e.message, "error"); }
  };
  rd.readAsText(file);
}

// --------------------------------------------------------------------- wiring
/* modal preview: 40x20 frame as glowing LED dots on black, 10 px per LED */
function drawFramePrev(cx, f, sc) {
  cx.fillStyle = "#000"; cx.fillRect(0, 0, 400, 200);
  if (!f) return;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const px = f[y * W + x];
    if (!px) continue;
    const [r, g, b] = pxToRgb(px);
    cx.globalAlpha = 0.25 + 0.75 * pxVal(px);
    cx.fillStyle = `rgb(${r},${g},${b})`;
    cx.fillRect(x * sc + 2, y * sc + 2, sc - 4, sc - 4);
  }
  cx.globalAlpha = 1;
}

function wireUI() {
  // Freeze timeline edits and assignment controls for the entire transaction,
  // including keyboard shortcuts and clickable (non-button) thumbnails.
  for (const type of ["click", "pointerdown", "keydown", "input", "change"])
    document.addEventListener(type, ev => {
      if (!activeTransfer || ev.target.id === "btnStatus") return;
      ev.preventDefault(); ev.stopImmediatePropagation();
    }, true);
  // view tabs
  $("viewGrid").onclick = () => setView("grid");
  $("viewHouse").onclick = () => setView("house");

  // tools
  document.querySelectorAll("#tools button").forEach(b => {
    b.onclick = () => {
      tool = b.dataset.tool;
      document.querySelectorAll("#tools button").forEach(x => x.classList.toggle("on", x === b));
    };
  });

  $("btnUndo").onclick = undo;
  $("btnRedo").onclick = redo;
  $("btnClear").onclick = () => { pushUndo(); frames[cur] = newFrame(); afterEdit(); };

  $("colorPick").oninput = (ev) => setColorHex(ev.target.value);
  $("btnSolid").onclick = () => {
    sendWS({ t: "solid", pixel: rgbToPx(color.r, color.g, color.b) });
  };

  // generators
  document.querySelectorAll(".gens button").forEach(b => {
    b.onclick = () => {
      if (b.dataset.gen === "scroll") { openScrollModal(); return; }
      runGen(b.dataset.gen);
    };
  });

  // scroll modal: live preview of shifting the current frame
  let scFrames = [], scIdx = 0, scTimer = 0;
  const scOpts = () => ({
    all: $("scSource").value === "all",
    dir: $("scDir").value,
    speed: +$("scSpeed").value || 1,
    steps: +$("scFrames").value || 1,
    mode: $("scMode").value,
    gutter: +$("scGutter").value || 0,
    wrap: $("scWrap").checked,
  });
  const scGen = (o) => genScroll(o.all ? frames : frames[cur], o);
  const scRefresh = () => {
    const o = scOpts();
    scFrames = scGen(o);
    scIdx = 0;
    $("scSrc").textContent = o.all
      ? `source: whole animation (${frames.length} → ${Math.max(1, Math.round(o.steps / frames.length))} cycle(s) over ${o.steps}) · Generate replaces the timeline`
      : `source: frame ${cur + 1}/${frames.length} · ${o.steps} frames`;
  };
  const scTick = () =>
    drawFramePrev($("scPrev").getContext("2d"), scFrames[scIdx++ % scFrames.length], 10);
  function openScrollModal() {
    $("scrollModal").hidden = false;
    scRefresh();
    clearInterval(scTimer);
    scTimer = setInterval(scTick, 70);
  }
  const scClose = () => { $("scrollModal").hidden = true; clearInterval(scTimer); };
  $("scCancel").onclick = scClose;
  for (const id of ["scSource", "scDir", "scSpeed", "scFrames", "scMode", "scGutter", "scWrap"])
    $(id).addEventListener("input", scRefresh);
  $("scGo").onclick = () => {
    const o = scOpts();
    const list = fitToCap(scGen(o), $("scMode").value);
    if (o.all) {
      // a scrolled animation is the new sequence in full — compositing it
      // over itself would double-image, so replace the timeline outright
      pushUndoSeq();
      frames = list; cur = 0;
      afterEdit();
      log(`scroll ${o.dir}${o.wrap ? " (wrap)" : ""}: timeline replaced with ${list.length} frames`, "ok");
    } else {
      const mode = applyGenList(list);
      log(`scroll frame ${cur + 1} ${o.dir}${o.wrap ? " (wrap)" : ""}: ` +
          `${list.length} frames (${mode})`, "ok");
    }
    scClose();
  };

  // marquee modal: live preview, commit through applyGenList
  $("mqFont").innerHTML = MQ_FONTS.map(f => `<option>${f}</option>`).join("");
  let mqFrames = [], mqIdx = 0, mqTimer = 0;
  const mqOpts = () => ({
    text: $("mqText").value || " ",
    family: $("mqFont").value,
    size: +$("mqSize").value,
    kern: +$("mqKern").value,
    dir: $("mqDir").value,
    speed: +$("mqSpeed").value || 1,
    loop: +$("mqLoop").value || 0,
    aa: $("mqAA").checked,
    offx: +$("mqOffX").value,
    offy: +$("mqOffY").value,
    waveAmp: +$("mqWaveA").value,
    waveCyc: +$("mqWaveC").value,
    scaleA: +$("mqScaleA").value,
    scaleB: +$("mqScaleB").value,
    rgb: hexToRgb($("mqColor").value),
  });
  // start the preview mid-scroll so the text is centered, not off-screen
  const mqRefresh = () => {
    mqFrames = genMarquee(mqOpts());
    mqIdx = Math.floor(mqFrames.length / 2);
  };
  const mqTick = () =>
    drawFramePrev($("mqPrev").getContext("2d"), mqFrames[mqIdx++ % mqFrames.length], 10);
  const mqClose = () => { $("marqueeModal").hidden = true; clearInterval(mqTimer); };
  $("btnMarquee").onclick = () => {
    $("mqColor").value = rgbToHex(color.r, color.g, color.b);
    $("marqueeModal").hidden = false;
    mqScaleScope();
    mqRefresh();
    clearInterval(mqTimer);
    mqTimer = setInterval(mqTick, 70);
  };
  $("mqCancel").onclick = mqClose;
  let impSrc = null;
  const impRefresh = () => impRefreshPreview(impSrc);
  $("btnImport").onclick = () => {
    $("importModal").hidden = false;
    impRefresh();
  };
  const impClose = () => { impStopPreview(); $("importModal").hidden = true; };
  $("impCancel").onclick = impClose;
  for (const [id, span] of [["impSharp", "impSharpVal"], ["impSX", "impSXVal"],
    ["impSY", "impSYVal"], ["impOX", "impOXVal"], ["impOY", "impOYVal"]])
    $(id).addEventListener("input", () => { $(span).textContent = $(id).value; impRefresh(); });
  $("impPoster").addEventListener("change", impRefresh);
  $("impFile").onchange = async () => {
    const f = $("impFile").files[0];
    impSrc = null;
    if (f) {
      try { impSrc = await loadImportSource(f); }
      catch (e) { $("impInfo").textContent = `decode failed: ${e.message}`; impRefresh(); return; }
      $("impInfo").textContent =
        `${f.name} · ${impSrc.w}×${impSrc.h} · ${impSrc.frames.length} frame(s)`;
    } else $("impInfo").textContent = "";
    impRefresh();
  };
  const impDo = (append) => {
    if (!impSrc) { $("impInfo").textContent = "pick a file first"; return; }
    const res = impProcess(impSrc, impOpts());
    let list = res.frames;
    // the timeline plays at one uniform fps, so GIF frame delays become
    // deliberate duplicate frames (a hold is a repeated frame, not a stretch)
    if (impSrc.gif && list.length > 1) {
      const tick = 1000 / (+$("fps").value || 15);
      const exp = [];
      res.frames.forEach((f, i) => {
        const n = Math.max(1, Math.round((res.ms[i] || 100) / tick));
        for (let k = 0; k < n; k++) exp.push(f);
      });
      list = exp;
    }
    // per-import frame target (capped by Max frames), fitted with the
    // editor's interpolation/blend machinery when counts differ
    const T = Math.max(1, Math.min(frameCap(), +$("impFrames").value || list.length));
    if (T !== list.length) list = fitScene(list, T, $("impMode").value);
    if (!list.length) { $("impInfo").textContent = "no frames decoded"; return; }
    pushUndoSeq();
    if (append) insertFrames(list, frames.length);
    else { frames = list; cur = 0; }
    cur = Math.min(cur, frames.length - 1);
    impClose();
    afterEdit();
    log(`${append ? "appended" : "imported"} ${list.length} frame(s) from ${$("impFile").files[0]?.name || "?"}`, "ok");
  };
  $("impReplace").onclick = () => impDo(false);
  $("impAppend").onclick = () => impDo(true);
  $("impFrames").addEventListener("input", impRefresh);
  $("impMode").addEventListener("change", impRefresh);
  // frame cap: persisted setting, applied by every edit/import path
  $("maxFrames").value = localStorage.getItem("maxFrames") || 20;
  $("maxFrames").addEventListener("input", () => {
    localStorage.setItem("maxFrames", $("maxFrames").value);
    renderThumbs(); updateStatus();
  });
  $("blendW").value = localStorage.getItem("blendW") ?? 40;
  $("blendWVal").textContent = $("blendW").value;
  $("blendW").addEventListener("input", () => {
    $("blendWVal").textContent = $("blendW").value;
    localStorage.setItem("blendW", $("blendW").value);
  });
  const mqSpans = {
    mqSize: "mqSizeVal", mqKern: "mqKernVal", mqOffX: "mqOffXVal", mqOffY: "mqOffYVal",
    mqWaveA: "mqWaveAVal", mqWaveC: "mqWaveCVal", mqScaleA: "mqScaleAVal", mqScaleB: "mqScaleBVal",
  };
  const mqScaleScope = () => {           // star-wars scale only means something
    const vert = $("mqDir").value === "up" || $("mqDir").value === "down";
    for (const id of ["mqScaleA", "mqScaleB"]) $(id).disabled = !vert;
  };
  for (const id of ["mqText", "mqFont", "mqSize", "mqKern", "mqDir", "mqSpeed", "mqLoop", "mqAA",
                    "mqColor", "mqOffX", "mqOffY", "mqWaveA", "mqWaveC", "mqScaleA", "mqScaleB"])
    $(id).addEventListener("input", () => {
      for (const [a, b] of Object.entries(mqSpans)) $(b).textContent = $(a).value;
      mqScaleScope();
      mqRefresh();
    });
  $("mqGo").onclick = () => {
    const list = fitToCap(genMarquee(mqOpts()));
    const mode = applyGenList(list);
    log(`marquee: ${list.length} frames (${mode})`, "ok");
    mqClose();
  };

  // playback
  $("btnPlay").onclick = () => setPlaying(!playing);
  $("fps").oninput = (ev) => {
    fps = +ev.target.value; $("fpsVal").textContent = fps;
    if (playing) setPlaying(true);
  };

  // timeline
  $("tlFirst").onclick = () => selectFrame(0);
  $("tlPrev").onclick = () => selectFrame(cur - 1);
  $("tlNext").onclick = () => selectFrame(cur + 1);
  $("tlLast").onclick = () => selectFrame(frames.length - 1);
  $("tlAdd").onclick = () => insertFrames([newFrame()], cur + 1);
  $("tlDup").onclick = () => insertFrames([frames[cur].slice()], cur + 1);
  $("tlRescale").onclick = () => {
    $("rsFrames").value = String(frames.length);
    $("rsModal").hidden = false;
  };
  $("rsCancel").onclick = () => { $("rsModal").hidden = true; };
  $("rsGo").onclick = () => {
    const T = Math.max(1, Math.min(frameCap(),
      Math.round(+$("rsFrames").value) || frames.length));
    $("rsModal").hidden = true;
    if (T === frames.length) return;
    pushUndoSeq();
    frames = fitScene(frames, T, $("rsMode").value);
    cur = Math.min(cur, T - 1);
    log(`rescaled timeline to ${T} frames (${$("rsMode").value})`, "ok");
    afterEdit();
  };
  $("tlDel").onclick = () => {
    if (frames.length <= 1) { frames[0] = newFrame(); afterEdit(); return; }
    pushUndoSeq();
    frames.splice(cur, 1); selectFrame(cur - 1 < 0 ? 0 : cur - 1); afterEdit();
  };
  $("tlDelAll").onclick = () => {
    if (!confirm(`Delete all ${frames.length} frames?`)) return;
    pushUndoSeq();
    frames = [newFrame()]; cur = 0;
    afterEdit();
    log("sequence deleted");
  };
  $("tlMoveL").onclick = () => {
    if (cur > 0) { [frames[cur - 1], frames[cur]] = [frames[cur], frames[cur - 1]]; selectFrame(cur - 1); afterEdit(); }
  };
  $("tlMoveR").onclick = () => {
    if (cur < frames.length - 1) { [frames[cur + 1], frames[cur]] = [frames[cur], frames[cur + 1]]; selectFrame(cur + 1); afterEdit(); }
  };
  $("onion").onchange = (ev) => { onion = ev.target.checked; dirty = true; };

  // devices
  $("btnScan").onclick = () => { $("scanList").innerHTML = ""; sendWS({ t: "scan" }); };
  $("btnSimA").onclick = () => doConnect("left", null, true);
  $("btnSimB").onclick = () => doConnect("right", null, true);
  document.querySelectorAll("[data-disconnect]").forEach(b => {
    b.onclick = () => {
      const slot = b.dataset.disconnect;
      if (sendWS({ t: "disconnect", slot })) {
        devAssign[slot] = null;
        finishConnection(slot);
        updateSlot(slot, false, false, null, "disconnected");
      }
    };
  });
  document.querySelectorAll("[data-reconnect]").forEach(b => {
    b.onclick = () => {
      const s = b.dataset.reconnect;
      if (devAssign[s]) doConnect(s, devAssign[s], false);
      else log(`slot ${s === "left" ? "A" : "B"}: no assigned device — scan and assign first`, "error");
    };
  });
  $("flipA").onchange = (ev) => { devFlip.left = ev.target.checked; };
  $("flipB").onchange = (ev) => { devFlip.right = ev.target.checked; };
  $("devSpeed").oninput = (ev) => $("devSpeedVal").textContent = ev.target.value;
  $("devBright").oninput = (ev) => $("devBrightVal").textContent = ev.target.value;
  $("btnUpload").onclick = uploadAll;
  $("btnStream").onclick = streamAll;
  $("btnSendFrame").onclick = streamSingle;
  $("btnStreamStop").onclick = () => {
    sendWS({ t: "anim_stop" });
  };
  $("btnPlayDev").onclick = () => sendWS({ t: "play", speed: +$("devSpeed").value, brightness: +$("devBright").value });
  $("btnPower").onclick = () => { powerOn = !powerOn; sendWS({ t: "power", on: powerOn }); };
  // factory pattern catalog: controller-side ids 1..17. Names only where
  // captured from the vendor app (prior-art BLE logs); the rest are
  // unidentified until someone watches the curtain play them.
  const EFFECT_NAMES = { 5: "rainbow wave", 8: "pattern up" };
  for (const id of ["effectL", "effectR"]) {
    $(id).innerHTML = Array.from({ length: 17 }, (_, i) =>
      `<option value="${i + 1}">${i + 1}${EFFECT_NAMES[i + 1] ? " · " + EFFECT_NAMES[i + 1] : ""}</option>`).join("");
  }
  $("btnEffect").onclick = () => {
    for (const slot of ["left", "right"])
      sendWS({
        t: "effect", slot, id: +$(slot === "left" ? "effectL" : "effectR").value,
        speed: +$("devSpeed").value, brightness: +$("devBright").value,
      });
  };
  $("btnStatus").onclick = () => sendWS({ t: "status" });

  // Vendor gallery scenes, dumped from the APK's bundled 20x20 LED previews
  // (tools/scene_dump.py + scene_pack.py). Served as /scenes.idx (index) +
  // /scenes.bin (LZ4 blocks, decoded in the browser) by both the self-hosted
  // ESP32 page and server.py.
  // named from the middle-frame contact sheet (tools/scene_pack.py)
  const SCENE_NAMES = {
    1: "heart-eyes face", 2: "shock face", 3: "grin face", 4: "pink heart",
    5: "light strand", 7: "ghost", 8: "wreath",
    9: "skeleton", 10: "christmas tree", 12: "skull",
    15: "ghost", 16: "arrows",
    17: "stick figure", 18: "glow orb", 19: "rainbow squares",
    20: "christmas tree", 21: "stocking", 22: "splashes", 23: "flowers",
    24: "rainbow apple", 25: "fountain", 26: "rainbow heart",
    27: "fireworks", 28: "sugar skull", 29: "zigzag crown", 30: "night sky",
    31: "strawberry", 32: "carrot", 33: "pixel heart", 34: "pumpkin",
    35: "eyeball", 36: "tongue face", 37: "black cat", 38: "witch",
    39: "pinwheel", 40: "flames", 41: "colorful fireworks", 42: "bouncing heart",
    43: "red heart", 44: "sparkles", 45: "snail", 46: "snail",
    47: "chevron", 48: "chick", 49: "purple plume", 50: "starburst",
    51: "rainbow bars", 52: "blue sparkles", 53: "rising dots",
    54: "candy", 55: "small heart", 56: "rainbow streaks",
    57: "zigzag rainbow", 58: "diamond", 59: "torch", 60: "explosion",
    61: "pumpkins", 62: "snowy tree", 63: "skull", 64: "gift",
    65: "present", 66: "santa planting a flower", 67: "santa",
    68: "xmas party", 71: "blue ghost",
    72: "rainbow skull", 73: "skull", 74: "skeleton", 75: "skull eyes",
    76: "snowy tree", 77: "rainbow swirl", 78: "diamonds",
    79: "orange swirl", 80: "color blob", 81: "dancer", 82: "trophy",
    83: "green soccer", 84: "green soccer, no background",
  };
  // gid -> category: content-matched against gallery_gifs/animation_standard_
  // 20_20 dirs, then corrected by hand from watching the art (audit notes)
  const SCENE_CAT = {"1":"Characters","2":"Characters","3":"Characters","4":"Hearts","5":"Colorful","7":"Halloween","8":"Colorful","9":"Halloween","10":"Christmas","12":"Halloween","15":"Halloween","16":"Halloween","17":"Halloween","18":"Colorful","19":"Colorful","20":"Christmas","21":"Christmas","22":"Scenes","23":"Colorful","24":"Misc","25":"Colorful","26":"Hearts","27":"Fireworks","28":"Halloween","29":"Scenes","30":"Halloween","31":"Misc","32":"Characters","33":"Hearts","34":"Halloween","35":"Halloween","36":"Characters","37":"Halloween","38":"Halloween","39":"Colorful","40":"Scenes","41":"Fireworks","42":"Hearts","43":"Hearts","44":"Colorful","45":"Characters","46":"Characters","47":"Colorful","48":"Characters","49":"Colorful","50":"Colorful","51":"Colorful","52":"Colorful","53":"Characters","55":"Hearts","56":"Hearts","57":"Colorful","58":"Colorful","59":"Colorful","60":"Scenes","61":"Halloween","62":"Christmas","63":"Christmas","64":"Halloween","65":"Christmas","66":"Christmas","67":"Christmas","68":"Christmas","71":"Characters","72":"Halloween","73":"Halloween","74":"Halloween","75":"Halloween","76":"Christmas","77":"Colorful","78":"Colorful","79":"Colorful","80":"Colorful","81":"Sports","82":"Sports","83":"Sports","84":"Sports","C014":"Fireworks","C016":"Scenes","C025":"Christmas","S003":"Scenes","S006":"Scenes","S007":"Christmas","S008":"Scenes","S043":"Christmas","S044":"Christmas","S069":"Christmas","S078":"Scenes","S081":"Fireworks","S087":"Scenes","S100":"Christmas","S102":"Scenes","S104":"Scenes","S108":"Scenes","S110":"Scenes","S111":"Scenes","S114":"Scenes","S140":"Scenes","S141":"Scenes","S142":"Christmas","S144":"Fireworks","S150":"Scenes","S151":"Fireworks","S153":"Scenes","S154":"Scenes","S155":"Scenes","S156":"Scenes","S163":"Scenes","S164":"Scenes","S171":"Christmas","S172":"Christmas","S174":"Christmas","S183":"Scenes","S184":"Scenes","S185":"Scenes","S186":"Scenes","S189":"Scenes","S219":"Scenes","G45":"Characters","G101":"Characters","G103":"Characters","G106":"Characters","G107":"Characters","G129":"Characters","G143":"Characters","G146":"Characters","G147":"Characters","G148":"Characters","G149":"Characters","G152":"Characters","G157":"Characters","G158":"Characters","G160":"Characters","G162":"Characters","G166":"Characters","G178":"Characters","G179":"Characters","G180":"Characters","G187":"Characters","G190":"Characters","G195":"Characters","G198":"Characters","G200":"Characters","G213":"Characters","G218":"Characters","G220":"Characters","G227":"Characters","G229":"Characters","G231":"Characters","G2":"Colorful","G70":"Colorful","G74":"Colorful","G76":"Colorful","G80":"Colorful","G82":"Colorful","G83":"Colorful","G85":"Colorful","G86":"Colorful","G90":"Colorful","G91":"Colorful","G92":"Colorful","G93":"Colorful","G94":"Colorful","G95":"Colorful","G96":"Colorful","G122":"Colorful","G132":"Colorful","G133":"Colorful","G134":"Colorful","G136":"Colorful","G139":"Colorful","G145":"Colorful","G165":"Colorful","G169":"Colorful","G170":"Colorful","G182":"Colorful","G193":"Colorful","G201":"Colorful","G202":"Colorful","G203":"Colorful","G204":"Colorful","G205":"Colorful","G207":"Colorful","G208":"Colorful","G209":"Colorful","G210":"Colorful","G214":"Colorful","G215":"Colorful","C004":"Colorful","C006":"Colorful","C007":"Colorful","C011":"Colorful","C012":"Colorful","C021":"Colorful","C022":"Colorful","C026":"Colorful","C028":"Colorful","C030":"Colorful","G105":"Dancing","G196":"Dancing","G197":"Dancing","G199":"Dancing","G52":"Flags","G53":"Flags","G54":"Flags","G55":"Flags","G56":"Flags","G57":"Flags","G58":"Flags","G60":"Flags","G61":"Flags","G62":"Flags","G63":"Flags","G64":"Flags","G65":"Flags","G67":"Flags","G68":"Flags","G97":"Flags","G99":"Flags","G120":"Flags","G121":"Flags","G125":"Flags","C001":"Flags","G109":"Halloween","G112":"Halloween","G113":"Halloween","G115":"Halloween","G116":"Halloween","G117":"Halloween","G167":"Halloween","G173":"Halloween","G175":"Halloween","G177":"Halloween","G191":"Halloween","G192":"Halloween","G194":"Halloween","G216":"Halloween","G217":"Halloween","G232":"Halloween","G84":"Hearts","G88":"Hearts","G127":"Hearts","G176":"Hearts","G181":"Hearts","G225":"Hearts","G226":"Hearts","G71":"Misc","G77":"Misc","G211":"Misc","G222":"Misc","G224":"Misc","G230":"Misc","G159":"Sports","G161":"Sports","G223":"Sports"};
  let SCENES_IDX = null, SCENES_BIN = null;
  const sceneCache = {};
  function lz4Decompress(src, outLen) {
    const out = new Uint8Array(outLen);
    let si = 0, di = 0;
    while (si < src.length) {
      const token = src[si++];
      let litLen = token >> 4;
      if (litLen === 15) { let b; do { b = src[si++]; litLen += b; } while (b === 255); }
      out.set(src.subarray(si, si + litLen), di);
      di += litLen; si += litLen;
      if (si >= src.length) break;
      const off = src[si] | (src[si + 1] << 8);
      si += 2;
      let mlen = token & 15;
      if (mlen === 15) { let b; do { b = src[si++]; mlen += b; } while (b === 255); }
      mlen += 4;
      const m = di - off;
      for (let i = 0; i < mlen; i++) out[di++] = out[m + i];
    }
    return out;
  }
  // single-side 20x20 frames (row-major 400 words) per group
  function sceneFrames(gid) {
    if (sceneCache[gid]) return sceneCache[gid];
    const [n, off, clen] = SCENES_IDX[gid];
    const raw = lz4Decompress(new Uint8Array(SCENES_BIN, off, clen), n * 800);
    const fs = [];
    for (let k = 0; k < n; k++) {
      const f = new Uint16Array(N / 2);
      for (let p = 0; p < N / 2; p++) {
        const o = k * 800 + p * 2;
        f[p] = rgb565ToPx((raw[o] << 8) | raw[o + 1]);
      }
      fs.push(f);
    }
    return (sceneCache[gid] = fs);
  }
  Promise.all([
    fetch("scenes.idx").then(r => (r.ok ? r.json() : null)),
    fetch("scenes.bin").then(r => (r.ok ? r.arrayBuffer() : null)),
  ]).then(([idx, bin]) => {
    if (!idx || !bin) return;
    SCENES_IDX = idx; SCENES_BIN = bin;
    // numeric gids first (they carry the vendor names), then catalog gids
    const isNum = (g) => /^\d+$/.test(g);
    const gidSort = (a, b) => (isNum(b) - isNum(a)) ||
      (isNum(a) ? a - b : a.localeCompare(b));
    for (const sel of [$("sceneSel"), $("sceneSelB")]) {
      sel.innerHTML = "";
      for (const g of Object.keys(idx).sort(gidSort))
        sel.add(new Option(SCENE_NAMES[g] ? `${g} · ${SCENE_NAMES[g]}` : String(g), String(g)));
    }
    // best-effort count = the longer side's native length, capped; user may
    // override downward
    const upd = () => {
      const la = idx[$("sceneSel").value]?.[0] || 0;
      const lb = idx[$("sceneSelB").value]?.[0] || 0;
      if (la && lb) $("sceneFrames").value = String(Math.min(frameCap(), Math.max(la, lb)));
    };
    $("sceneSel").onchange = upd;
    $("sceneSelB").onchange = upd;
    // Scene picker: per-side widgets (animated thumb + name + Select/Clear)
    // around the hidden selects; Select opens the modal with fuzzy search.
    const CAT_ORDER = ["Characters", "Christmas", "Colorful", "Dancing",
      "Fireworks", "Flags", "Halloween", "Hearts", "Misc", "Scenes", "Sports"];
    function rowLabel(g) {
      const n = SCENES_IDX[g]?.[0] || 0;
      return SCENE_NAMES[g] ? `${g} · ${SCENE_NAMES[g]} · ${n}f`
                            : `${g} · ${n}f`;
    }
    const THUMB_N = 12;
    const thumbCache = new Map();
    const thumbFrames = (g) => {
      let e = thumbCache.get(g);
      if (!e) {
        const all = sceneFrames(g), n = all.length, k = Math.min(THUMB_N, n);
        e = Array.from({ length: k }, (_, i) => all[(i * n / k) | 0]);
        thumbCache.set(g, e);
      }
      return e;
    };
    // 20x20 frame -> RGBA in a reused ImageData on a 20x20 scratch canvas,
    // then nearest-neighbour scaled into the (possibly larger) target.
    const scratch = document.createElement("canvas");
    scratch.width = scratch.height = 20;
    const sctx = scratch.getContext("2d");
    const paint = (f, cv, ctx, img) => {
      const d = img.data;
      for (let p = 0; p < 400; p++) {
        const px = f[p];
        if (!px) { d[p * 4 + 3] = 0; continue; }
        const [r, g, b] = pxToRgb(px);
        d[p * 4] = r; d[p * 4 + 1] = g; d[p * 4 + 2] = b; d[p * 4 + 3] = 255;
      }
      sctx.putImageData(img, 0, 0);
      ctx.clearRect(0, 0, cv.width, cv.height);
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(scratch, 0, 0, 20, 20, 0, 0, cv.width, cv.height);
    };
    function lev(a, b) {
      const m = a.length, n = b.length;
      if (!m) return n;
      if (!n) return m;
      let prev = Array.from({ length: n + 1 }, (_, i) => i);
      for (let i = 1; i <= m; i++) {
        const row = [i];
        for (let j = 1; j <= n; j++)
          row[j] = Math.min(prev[j] + 1, row[j - 1] + 1,
                            prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
        prev = row;
      }
      return prev[n];
    }
    // Fuzzy match over the id, its vendor name and category. Substring hits
    // win outright; otherwise Levenshtein within a length-scaled tolerance
    // against the whole string or any single word of it.
    function sceneScore(g, q) {
      const tol = q.length <= 3 ? 0 : q.length <= 6 ? 1 : 2;
      const hay = [g.toLowerCase(),
                   `${SCENE_NAMES[g] || ""} ${SCENE_CAT[g] || ""}`.toLowerCase()];
      for (const h of hay) {
        if (h.includes(q)) return 1;
        for (const w of h.split(/[^a-z0-9]+/))
          if (w && lev(q, w) <= tol) return 1;
        if (lev(q, h) <= tol) return 1;
      }
      return 0;
    }
    const modal = document.createElement("div");
    modal.className = "modal"; modal.id = "scenePickerModal"; modal.hidden = true;
    const mbox = document.createElement("div");
    mbox.className = "modalbox pickmodal";
    const mhead = document.createElement("div");
    mhead.className = "modalhead";
    const search = document.createElement("input");
    search.type = "search";
    search.placeholder = "Search scenes — name, id or category";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button"; closeBtn.className = "mini";
    closeBtn.textContent = "✕"; closeBtn.title = "Close";
    mhead.append(search, closeBtn);
    const grid = document.createElement("div");
    grid.className = "pickgrid";
    mbox.append(mhead, grid);
    modal.append(mbox);
    document.body.append(modal);
    let cards = null, target = null, tick = 0, tickTimer = 0;
    const COLLAPSE_KEY = "aziz.sceneCollapsed";
    let collapsed = new Set();
    try { collapsed = new Set(JSON.parse(localStorage.getItem(COLLAPSE_KEY) || "[]")); } catch {}
    const sections = [];
    const catLabel = (s) => (collapsed.has(s.name) ? "▸ " : "▾ ") + s.name + " (" + s.n + ")";
    let sweepRaf = 0;
    const sweep = () => {
      sweepRaf = 0;
      const gr = grid.getBoundingClientRect();
      for (const r of cards) {
        const rc = r.el.getBoundingClientRect();
        const vis = r.el.style.display !== "none" &&
                    rc.bottom > gr.top + 2 && rc.top < gr.bottom - 2;
        r.vis = vis;
        if (vis && !r.fs) {
          r.fs = thumbFrames(r.gid);
          paint(r.fs[0], r.cv, r.ctx, r.img);
        }
      }
    };
    const requestSweep = () => { if (!sweepRaf) sweepRaf = requestAnimationFrame(sweep); };
    grid.onscroll = requestSweep;
    function buildCards() {
      if (cards) return;
      cards = [];
      const gids = Object.keys(SCENES_IDX).sort(gidSort);
      for (const c of CAT_ORDER) {
        const mine = gids.filter(g => SCENE_CAT[g] === c);
        if (!mine.length) continue;
        const h = document.createElement("div");
        h.className = "pickcat";
        const sec = { name: c, h, n: mine.length };
        h.textContent = catLabel(sec);
        h.style.cursor = "pointer";
        h.onclick = () => {
          if (collapsed.has(c)) collapsed.delete(c); else collapsed.add(c);
          localStorage.setItem(COLLAPSE_KEY, JSON.stringify([...collapsed]));
          for (const s of sections) s.h.textContent = catLabel(s);
          applyFilter();
        };
        sections.push(sec);
        const row = document.createElement("div");
        row.className = "pickcards";
        grid.append(h, row);
        for (const g of mine) {
          const el = document.createElement("div");
          el.className = "pickcard";
          const cv = document.createElement("canvas");
          cv.width = 40; cv.height = 40;   // CSS-sized; backing store 1:1
          const t = document.createElement("span");
          t.className = "pickname"; t.textContent = rowLabel(g);
          el.append(cv, t);
          const ctx = cv.getContext("2d");
          const r = { gid: g, el, cv, ctx, img: ctx.createImageData(20, 20),
                      fs: null, vis: false, cat: h, row, catName: c };
          el._card = r;
          el.onclick = () => {
            target.value = g;
            target.dispatchEvent(new Event("change"));
            refreshWidgets();
            close();
          };
          row.append(el);
          cards.push(r);
        }
      }
    }
    const step = () => {
      tick++;
      for (const r of cards) if (r.vis && r.fs)
        paint(r.fs[tick % r.fs.length], r.cv, r.ctx, r.img);
    };
    function applyFilter() {
      if (!cards) return;
      const q = search.value.trim().toLowerCase();
      const seen = new Map();
      for (const r of cards) {
        r.ok = !q || sceneScore(r.gid, q) > 0;
        if (r.ok) seen.set(r.catName, (seen.get(r.catName) || 0) + 1);
      }
      for (const r of cards) {
        const n = seen.get(r.catName) || 0;
        const catOn = q ? n > 0 : !collapsed.has(r.catName);
        r.el.style.display = r.ok && catOn ? "" : "none";
        r.row.style.display = catOn ? "" : "none";
        r.cat.style.display = n ? "" : "none";
      }
      requestSweep();
    }
    search.oninput = applyFilter;
    const close = () => {
      modal.hidden = true;
      clearInterval(tickTimer); tickTimer = 0;
    };
    closeBtn.onclick = close;
    modal.addEventListener("click", ev => { if (ev.target === modal) close(); });
    document.addEventListener("keydown", ev => {
      if (ev.key === "Escape" && !modal.hidden) close();
    });
    const widgetRefresh = [];
    const refreshWidgets = () => { for (const r of widgetRefresh) r(); };
    function sceneWidget(selId, hostId) {
      const sel = $(selId), host = $(hostId);
      host.textContent = "";
      const cv = document.createElement("canvas");
      cv.width = 80; cv.height = 40;
      const lbl = document.createElement("span");
      lbl.className = "pickname";
      const bSel = document.createElement("button");
      bSel.type = "button"; bSel.className = "mini";
      bSel.textContent = "Select";
      const bClr = document.createElement("button");
      bClr.type = "button"; bClr.className = "mini";
      bClr.textContent = "Clear";
      host.append(cv, lbl, bSel, bClr);
      const ctx = cv.getContext("2d"), img = ctx.createImageData(20, 20);
      const refresh = () => {
        const g = sel.value;
        lbl.textContent = g ? rowLabel(g) : "none";
        if (g) {
          const fs = thumbFrames(g);
          paint(fs[(fs.length / 2) | 0], cv, ctx, img);
        } else ctx.clearRect(0, 0, cv.width, cv.height);
        cv.classList.toggle("off", !g);
      };
      bSel.onclick = () => {
        target = sel;
        buildCards();
        modal.hidden = false;
        search.value = "";
        applyFilter();
        if (!tickTimer) tickTimer = setInterval(step, 100);
        search.focus();
      };
      bClr.onclick = () => {
        sel.value = "";
        sel.dispatchEvent(new Event("change"));
      };
      sel.addEventListener("change", refresh);
      widgetRefresh.push(refresh);
      refresh();
    }
    sceneWidget("sceneSel", "pickA");
    sceneWidget("sceneSelB", "pickB");
    upd();
  }).catch(() => {});
  // Compose the two vendor selections into a 40x20 timeline in canonical
  // (unflipped) editor space; shared by Apply and the gallery preview.
  function composeScenes() {
    const ga = $("sceneSel").value, gb = $("sceneSelB").value;
    if (!SCENES_IDX || (ga && !SCENES_IDX[ga]) || (gb && !SCENES_IDX[gb]))
      return { err: "scene not loaded" };
    if (!ga && !gb) return { err: "pick a scene for at least one side" };
    const a = ga ? sceneFrames(ga) : null, b = gb ? sceneFrames(gb) : null;
    const best = Math.max(a ? a.length : 0, b ? b.length : 0);
    const T = Math.max(1, Math.min(frameCap(), +$("sceneFrames").value || best));
    const mode = $("sceneInterp").value;
    const sa = +$("sceneSpdA").value, sb = +$("sceneSpdB").value;
    const fa = a ? fitScene(a, T, mode, sa) : null;
    const fb = b ? fitScene(b, T, mode, sb) : null;
    const out = [];
    for (let k = 0; k < T; k++) {
      const f = new Uint16Array(N);
      for (let y = 0; y < H; y++) for (let x = 0; x < W / 2; x++) {
        f[y * W + x] = fa ? fa[k][y * 20 + x] : 0;
        f[y * W + x + W / 2] = fb ? fb[k][y * 20 + x] : 0;
      }
      out.push(f);
    }
    return { frames: out, ga, gb, mode, sa, sb };
  }
  $("btnScene").onclick = () => {
    const r = composeScenes();
    if (r.err) { log(r.err, "error"); return; }
    pushUndoSeq();
    frames = r.frames;
    cur = 0;
    afterEdit();
    log(`vendor scenes A=${r.ga || "off"} B=${r.gb || "off"}: ${frames.length} frames (${r.mode}` +
        `${r.sa !== 1 || r.sb !== 1 ? `, speed ${r.sa}/${r.sb}` : ""})`, "ok");
  };
  // Gallery modal: scene picks + frames/interp/speed with a live composite
  // preview on the right, looping at 10 fps while open.
  const galModal = $("galleryModal"), galCv = $("galPrev"),
        galCx = galCv.getContext("2d");
  let galFrames = null, galTick = 0, galTimer = 0;
  function galDraw() {
    galCx.fillStyle = "#000";
    galCx.fillRect(0, 0, galCv.width, galCv.height);
    const info = $("galPrevInfo");
    if (!galFrames || !galFrames.length) {
      info.textContent = "no scene selected";
      return;
    }
    const k = galTick % galFrames.length, f = galFrames[k], sc = 16;
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const px = f[y * W + x];
      if (!px) continue;
      const [r, g, b] = pxToRgb(px);
      galCx.fillStyle = `rgb(${r},${g},${b})`;
      galCx.fillRect(x * sc, y * sc, sc, sc);
    }
    info.textContent = `frame ${k + 1}/${galFrames.length}`;
  }
  function galUpdate() {
    const r = composeScenes();
    galFrames = r.err ? null : r.frames;
    galDraw();
  }
  $("btnGallery").onclick = () => {
    galModal.hidden = false;
    galTick = 0;
    galUpdate();
    if (!galTimer) galTimer = setInterval(() => { galTick++; galDraw(); }, 100);
  };
  const galClose = () => {
    galModal.hidden = true;
    clearInterval(galTimer); galTimer = 0;
  };
  $("galleryClose").onclick = galClose;
  galModal.addEventListener("click", ev => { if (ev.target === galModal) galClose(); });
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape" && !galModal.hidden && $("scenePickerModal").hidden)
      galClose();
  });
  for (const id of ["sceneSel", "sceneSelB", "sceneFrames", "sceneInterp",
                    "sceneSpdA", "sceneSpdB"])
    $(id).addEventListener("change", galUpdate);

  // project
  $("btnSave").onclick = saveProject;
  $("btnLoad").onclick = () => $("loadFile").click();
  $("loadFile").onchange = (ev) => ev.target.files[0] && loadProject(ev.target.files[0]);

  // keyboard
  window.addEventListener("keydown", (ev) => {
    if (ev.target.tagName === "INPUT" || ev.target.tagName === "SELECT" || ev.target.tagName === "TEXTAREA") return;
    if (ev.ctrlKey || ev.metaKey) {
      if (ev.key === "z") { ev.preventDefault(); ev.shiftKey ? redo() : undo(); }
      else if (ev.key === "y") { ev.preventDefault(); redo(); }
      return;
    }
    switch (ev.key) {
      case " ": ev.preventDefault(); setPlaying(!playing); break;
      case "[": selectFrame(cur - 1); break;
      case "]": selectFrame(cur + 1); break;
      case "p": case "P": setTool("pen"); break;
      case "e": case "E": setTool("eraser"); break;
      case "f": case "F": setTool("fill"); break;
      case "l": case "L": setTool("line"); break;
      case "r": case "R": setTool("rect"); break;
      case "i": case "I": setTool("picker"); break;
    }
  });
}
function setTool(t) {
  tool = t;
  document.querySelectorAll("#tools button").forEach(x => x.classList.toggle("on", x.dataset.tool === t));
  scheduleSave();
}
function setView(v) {
  view = v;
  $("viewGrid").classList.toggle("on", v === "grid");
  $("viewHouse").classList.toggle("on", v === "house");
  $("gridWrap").hidden = v !== "grid";
  $("houseWrap").hidden = v !== "house";
  dirty = true; scheduleSave();
}

// ---------------------------------------------------------------- persistence
// The editor stays open for days; everything that survives a reload lives in
// localStorage: frames as base64 wire bytes, toolbar controls by id, and the
// device slot assignments (reconnected when the bridge WS comes back).
const LS_KEY = "curtainStudio.v1";
const LS_CONTROLS = ["fps", "maxFrames", "blendW", "streamFps", "sceneSel",
  "sceneSelB", "sceneFrames", "sceneInterp", "sceneSpdA", "sceneSpdB",
  "onion", "flipA", "flipB"];
let saveTimer = 0, pendingReconnect = null;

function saveState() {
  try {
    const controls = {};
    for (const id of LS_CONTROLS) {
      const el = $(id);
      if (el) controls[id] = el.type === "checkbox" ? el.checked : el.value;
    }
    localStorage.setItem(LS_KEY, JSON.stringify({
      cur, tool, color, view,
      assign: { left: devAssign.left, right: devAssign.right },
      sim: { left: !!(devState.left && devState.left.sim),
             right: !!(devState.right && devState.right.sim) },
      controls,
      frames: frames.map(f => b64(frameToWire(f))),
    }));
  } catch { /* quota or private mode: persistence is best-effort */ }
}
function scheduleSave() { clearTimeout(saveTimer); saveTimer = setTimeout(saveState, 400); }

function restoreState() {
  let st = null;
  try { st = JSON.parse(localStorage.getItem(LS_KEY) || "null"); }
  catch { return false; }
  if (!st || !Array.isArray(st.frames) || !st.frames.length) return false;
  try { frames = st.frames.map(w => wireToFrame(unb64(w))); }
  catch { return false; }
  cur = Math.min(Math.max(0, st.cur | 0), frames.length - 1);
  for (const id of LS_CONTROLS) {
    const el = $(id), v = st.controls?.[id];
    if (!el || v == null) continue;
    if (el.type === "checkbox") el.checked = !!v; else el.value = v;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
  devAssign.left = st.assign?.left || null;
  devAssign.right = st.assign?.right || null;
  pendingReconnect = { left: !!st.sim?.left, right: !!st.sim?.right };
  setTool(st.tool || "pen");
  setView(st.view || "grid");
  if (st.color) setColorHex(rgbToHex(st.color));
  return true;
}
function rgbToHex(c) {
  return "#" + [c.r, c.g, c.b].map(v => (+v || 0).toString(16).padStart(2, "0")).join("");
}
window.addEventListener("pagehide", saveState);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveState(); });
document.addEventListener("input", scheduleSave, true);
document.addEventListener("change", scheduleSave, true);
document.addEventListener("click", scheduleSave, true);

// ----------------------------------------------------------------------- init
async function init() {
  blankProject();
  buildSwatches();
  wireUI();
  if (!restoreState()) {
    // demo content so first launch isn't a blank grid
    frames = genHeart(8);
    cur = 0;
  }
  afterEdit();
  connectWS();
  requestAnimationFrame(tick);
  log("Curtain Studio ready — draw on the grid, then Upload & Play");
}
init();