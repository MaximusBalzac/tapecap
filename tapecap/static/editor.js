// TapeCap – simple video editor (cut, trim, split, rearrange) and delete/restore UI.
// Model: an ordered list of clips [{a, b}] (seconds of the UNEDITED video). Saving renders it on the server.
(() => {
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const post = (p, body) => fetch(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}).then(r => r.json());
const tc = s => { s = Math.max(0, s || 0); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = (s % 60);
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + x.toFixed(1).padStart(4, "0"); };

const css = `
#tab-editor .ed-top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
#tab-editor .ed-top .ttl{margin:0;font-size:17px;font-weight:650;flex:1;min-width:200px}
#tab-editor [hidden]{display:none!important}
#ed-video{width:100%;max-height:56vh;background:#000;border-radius:8px;display:block}
#ed-time{font:600 15px ui-monospace,monospace;margin:8px 0}
#ed-tl{position:relative;height:84px;border-radius:8px;background:#222 center/100% 100% no-repeat;cursor:pointer;user-select:none;touch-action:none;margin:6px 0 4px;overflow:hidden}
#ed-tl .cut{position:absolute;top:0;bottom:0;background:rgba(0,0,0,.72)}
#ed-tl .keep{position:absolute;top:0;bottom:0;border:2px solid #22c55e;border-radius:4px;box-sizing:border-box}
#ed-tl .keep span{position:absolute;left:3px;top:2px;font:700 11px system-ui;color:#fff;background:#16a34a;padding:0 4px;border-radius:3px}
#ed-tl .sel{position:absolute;top:0;bottom:0;background:rgba(250,204,21,.35);border-left:2px solid #facc15;border-right:2px solid #facc15}
#ed-tl .ph{position:absolute;top:-2px;bottom:-2px;width:2px;background:#ef4444;box-shadow:0 0 0 1px #fff}
#ed-tl .ch{position:absolute;bottom:0;width:1px;height:12px;background:#fff9}
.ed-row{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.ed-row .b{font-size:14px}
.ed-help{font-size:13px;color:var(--mute)}
#ed-clips{display:flex;flex-direction:column;gap:6px}
.ed-clip{display:flex;align-items:center;gap:10px;padding:8px;border:1px solid var(--line);border-radius:8px;background:var(--card)}
.ed-clip.drag{opacity:.4}.ed-clip.over{border-color:var(--acc);box-shadow:0 0 0 2px var(--acc)}
.ed-clip .n{font-weight:700;width:26px;text-align:center}
.ed-clip .t{flex:1;font-size:14px}
.ed-clip .h{cursor:grab;font-size:18px;color:var(--mute);padding:0 4px}
.ed-clip .b{padding:4px 9px;font-size:13px}
#ed-summary{font-weight:600;margin:6px 0}
#ed-job{margin-top:10px}
dialog.ed-dlg{background:var(--card);color:var(--ink);border-radius:12px;padding:20px;max-width:440px;border:1px solid var(--line)}
dialog.ed-dlg h3{margin-top:0}
`;
document.head.insertAdjacentHTML("beforeend", `<style>${css}</style>`);

const html = `
<div class="card">
  <div class="ed-top"><button class="b" id="ed-back">← Back to Library</button><div class="ttl" id="ed-title"></div></div>
  <video id="ed-video" playsinline preload="auto"></video>
  <div id="ed-time"></div>
  <div id="ed-tl"></div>
  <div class="ed-help">Click or drag on the strip to move. Green boxes = parts you keep (numbered in play order). Dark = cut out.</div>
  <div class="ed-row">
    <button class="b" id="ed-play">▶ Play</button>
    <button class="b" data-step="-5">−5s</button><button class="b" data-step="-0.0334">◀ frame</button>
    <button class="b" data-step="0.0334">frame ▶</button><button class="b" data-step="5">+5s</button>
  </div>
  <div class="ed-row">
    <button class="b" id="ed-in" title="Key: I">[ Mark start</button>
    <button class="b" id="ed-out" title="Key: O">Mark end ]</button>
    <button class="b r" id="ed-cut" title="Key: X">✂️ Cut out marked part</button>
    <button class="b" id="ed-keep">Keep only marked part</button>
    <button class="b" id="ed-split" title="Key: S">Split here</button>
    <button class="b" id="ed-clear">Clear marks</button>
  </div>
  <div class="ed-help" id="ed-marks"></div>
</div>
<div class="card">
  <h2>Clips – the finished video plays them top to bottom</h2>
  <div class="ed-help">Drag ☰ (or use ↑ ↓) to change the order. ▶ plays a clip, 🗑 removes it.</div>
  <div id="ed-summary"></div>
  <div id="ed-clips"></div>
  <div class="ed-row" style="margin-top:14px">
    <button class="b" id="ed-preview">▶ Preview the whole edit</button>
    <button class="b" id="ed-undo">↶ Undo last change</button>
    <button class="b" id="ed-reset">Start over</button>
  </div>
  <div class="ed-row">
    <button class="b p" id="ed-save">💾 Save changes</button>
    <button class="b" id="ed-saveas">Save as a new tape</button>
    <button class="b" id="ed-revert" hidden>Restore the unedited original</button>
  </div>
  <div id="ed-job" class="small"></div>
</div>`;

let E = null;   // editor state

function sec(){ return document.getElementById("tab-editor"); }

window.openEditor = async function(folder){
  const r = await fetch("/api/edit?folder=" + encodeURIComponent(folder)).then(r => r.json());
  if (r.error){ alert(r.error); return; }
  if (!sec()){ const s = document.createElement("section"); s.id = "tab-editor"; document.querySelector("main").appendChild(s); }
  sec().innerHTML = html;
  ["status","library","settings"].forEach(x => { const el = document.getElementById("tab-" + x); if (el) el.hidden = true; });
  sec().hidden = false;
  history.replaceState(null, "", "#edit=" + encodeURIComponent(r.folder));
  E = {folder: r.folder, dur: r.duration, fps: r.fps || 30, clips: r.clips.map(c => ({...c})), hist: [],
       inP: null, outP: null, chapters: r.chapters, edited: r.edited, preview: null, dirty: false};
  E.orig = JSON.stringify(E.clips);
  $("#ed-title").textContent = "✂️ Editing " + r.folder;
  const v = $("#ed-video");
  v.src = "/files/lib/" + encodeURIComponent(r.folder) + "/" + encodeURIComponent(r.video);
  $("#ed-tl").style.backgroundImage = `url(/api/filmstrip?folder=${encodeURIComponent(r.folder)}&t=${Date.now()})`;
  $("#ed-revert").hidden = !r.edited;
  wire(); draw();
  if (r.job && r.job.state === "rendering") watchJob();
};

function wire(){
  const v = $("#ed-video"), tl = $("#ed-tl");
  $("#ed-back").onclick = closeEditor;
  $("#ed-play").onclick = () => { E.preview = null; v.paused ? v.play() : v.pause(); };
  v.onplay = v.onpause = () => $("#ed-play").textContent = v.paused ? "▶ Play" : "⏸ Pause";
  v.ontimeupdate = onTime;
  sec().querySelectorAll("[data-step]").forEach(b => b.onclick = () => { v.pause(); seek(v.currentTime + parseFloat(b.dataset.step)); });
  $("#ed-in").onclick = () => { E.inP = v.currentTime; if (E.outP != null && E.outP <= E.inP) E.outP = null; draw(); };
  $("#ed-out").onclick = () => { E.outP = v.currentTime; if (E.inP != null && E.inP >= E.outP) E.inP = null; draw(); };
  $("#ed-clear").onclick = () => { E.inP = E.outP = null; draw(); };
  $("#ed-cut").onclick = cutOut;
  $("#ed-keep").onclick = keepOnly;
  $("#ed-split").onclick = split;
  $("#ed-undo").onclick = () => { if (E.hist.length){ E.clips = E.hist.pop(); draw(); } };
  $("#ed-reset").onclick = () => { if (confirm("Start over with the whole tape?")){ push(); E.clips = [{a: 0, b: E.dur}]; draw(); } };
  $("#ed-preview").onclick = () => { if (!E.clips.length) return; E.preview = 0; seek(E.clips[0].a); v.play(); };
  $("#ed-save").onclick = () => save(false);
  $("#ed-saveas").onclick = () => save(true);
  $("#ed-revert").onclick = revert;
  let dragging = false;
  const at = ev => { const r = tl.getBoundingClientRect(); const x = (ev.touches ? ev.touches[0].clientX : ev.clientX) - r.left;
                     return Math.max(0, Math.min(1, x / r.width)) * E.dur; };
  tl.onpointerdown = ev => { dragging = true; tl.setPointerCapture(ev.pointerId); v.pause(); E.preview = null; seek(at(ev)); };
  tl.onpointermove = ev => { if (dragging) seek(at(ev)); };
  tl.onpointerup = () => dragging = false;
  document.onkeydown = ev => {
    if (!sec() || sec().hidden || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
    const k = ev.key.toLowerCase();
    if (k === " "){ ev.preventDefault(); $("#ed-play").click(); }
    else if (k === "i") $("#ed-in").click(); else if (k === "o") $("#ed-out").click();
    else if (k === "x") $("#ed-cut").click(); else if (k === "s") $("#ed-split").click();
    else if (k === "arrowleft"){ v.pause(); seek(v.currentTime - (ev.shiftKey ? 5 : 1 / E.fps)); }
    else if (k === "arrowright"){ v.pause(); seek(v.currentTime + (ev.shiftKey ? 5 : 1 / E.fps)); }
    else if ((ev.ctrlKey || ev.metaKey) && k === "z"){ ev.preventDefault(); $("#ed-undo").click(); }
  };
}

function closeEditor(){
  if (E && E.dirty && !confirm("Leave without saving your changes?")) return;
  const v = $("#ed-video"); if (v){ v.pause(); v.removeAttribute("src"); v.load(); }
  sec().hidden = true; E = null; document.onkeydown = null;
  if (window.show) window.show("library");
}

function seek(t){ const v = $("#ed-video"); v.currentTime = Math.max(0, Math.min(E.dur - 0.05, t)); draw(); }

function onTime(){
  const v = $("#ed-video");
  if (E.preview != null && !v.paused){
    const c = E.clips[E.preview];
    if (!c || v.currentTime < c.a - 0.5){ /* user moved */ }
    else if (v.currentTime >= c.b - 0.03){
      E.preview++;
      if (E.preview >= E.clips.length){ v.pause(); E.preview = null; }
      else v.currentTime = E.clips[E.preview].a;
    }
  }
  draw(true);
}

function push(){ E.hist.push(E.clips.map(c => ({...c}))); if (E.hist.length > 50) E.hist.shift(); E.dirty = true; }

function cutOut(){
  if (E.inP == null || E.outP == null) return alert("First mark the start and the end of the part to cut out (Mark start / Mark end).");
  const a = E.inP, b = E.outP; push();
  const out = [];
  for (const c of E.clips){
    if (b <= c.a || a >= c.b){ out.push(c); continue; }
    if (a > c.a + 0.1) out.push({a: c.a, b: a});
    if (b < c.b - 0.1) out.push({a: b, b: c.b});
  }
  E.clips = out; E.inP = E.outP = null; draw();
}

function keepOnly(){
  if (E.inP == null || E.outP == null) return alert("First mark the start and the end of the part to keep.");
  const a = E.inP, b = E.outP; push();
  E.clips = E.clips.map(c => ({a: Math.max(c.a, a), b: Math.min(c.b, b)})).filter(c => c.b - c.a > 0.1);
  E.inP = E.outP = null; draw();
}

function split(){
  const t = $("#ed-video").currentTime;
  const i = E.clips.findIndex(c => t > c.a + 0.1 && t < c.b - 0.1);
  if (i < 0) return alert("Move to a point inside a green part first.");
  push(); const c = E.clips[i];
  E.clips.splice(i, 1, {a: c.a, b: t}, {a: t, b: c.b}); draw();
}

function draw(timeOnly){
  if (!E) return;
  const v = $("#ed-video"), tl = $("#ed-tl"), D = E.dur || 1, pct = x => (100 * x / D) + "%";
  const total = E.clips.reduce((s, c) => s + c.b - c.a, 0);
  $("#ed-time").textContent = `${tc(v.currentTime)} / ${tc(D)}`;
  let h = "";
  // dark overlay on everything not kept
  const kept = E.clips.map(c => [c.a, c.b]).sort((x, y) => x[0] - y[0]);
  let p = 0;
  for (const [a, b] of kept){ if (a > p) h += `<div class="cut" style="left:${pct(p)};width:${pct(a - p)}"></div>`; p = Math.max(p, b); }
  if (p < D) h += `<div class="cut" style="left:${pct(p)};width:${pct(D - p)}"></div>`;
  E.clips.forEach((c, i) => h += `<div class="keep" style="left:${pct(c.a)};width:${pct(c.b - c.a)}"><span>${i + 1}</span></div>`);
  (E.chapters || []).forEach(c => h += `<div class="ch" style="left:${pct(c.t)}"></div>`);
  if (E.inP != null || E.outP != null){
    const a = E.inP ?? E.outP, b = E.outP ?? E.inP;
    h += `<div class="sel" style="left:${pct(a)};width:${pct(Math.max(b - a, D / 400))}"></div>`;
  }
  h += `<div class="ph" style="left:${pct(v.currentTime)}"></div>`;
  tl.innerHTML = h;
  $("#ed-marks").textContent = (E.inP != null || E.outP != null)
    ? `Marked: ${E.inP != null ? tc(E.inP) : "?"} → ${E.outP != null ? tc(E.outP) : "?"}` +
      (E.inP != null && E.outP != null ? ` (${tc(E.outP - E.inP)})` : "") : "Tip: Mark start and Mark end around a part, then cut it out or keep only it.";
  if (timeOnly) return;
  $("#ed-summary").textContent = `${E.clips.length} clip${E.clips.length === 1 ? "" : "s"} · finished length ${tc(total)}` +
    (Math.abs(total - D) > 0.2 ? ` (was ${tc(D)})` : "");
  const list = $("#ed-clips");
  list.innerHTML = E.clips.map((c, i) => `<div class="ed-clip" draggable="true" data-i="${i}">
      <span class="h">☰</span><span class="n">${i + 1}</span>
      <span class="t">${tc(c.a)} → ${tc(c.b)} <span class="mute">(${tc(c.b - c.a)})</span></span>
      <button class="b" data-act="play">▶</button><button class="b" data-act="up" ${i ? "" : "disabled"}>↑</button>
      <button class="b" data-act="down" ${i < E.clips.length - 1 ? "" : "disabled"}>↓</button>
      <button class="b" data-act="del">🗑</button></div>`).join("") || `<div class="mute">Nothing kept – use Undo.</div>`;
  list.querySelectorAll(".ed-clip").forEach(el => {
    const i = +el.dataset.i;
    el.querySelectorAll("[data-act]").forEach(b => b.onclick = () => {
      const act = b.dataset.act;
      if (act === "play"){ E.preview = i; seek(E.clips[i].a); v.play(); return; }
      push();
      if (act === "del") E.clips.splice(i, 1);
      if (act === "up") [E.clips[i - 1], E.clips[i]] = [E.clips[i], E.clips[i - 1]];
      if (act === "down") [E.clips[i + 1], E.clips[i]] = [E.clips[i], E.clips[i + 1]];
      draw();
    });
    el.ondragstart = ev => { ev.dataTransfer.setData("text/plain", i); el.classList.add("drag"); };
    el.ondragend = () => el.classList.remove("drag");
    el.ondragover = ev => { ev.preventDefault(); el.classList.add("over"); };
    el.ondragleave = () => el.classList.remove("over");
    el.ondrop = ev => { ev.preventDefault(); const from = +ev.dataTransfer.getData("text/plain"); if (from === i) return;
      push(); const [m] = E.clips.splice(from, 1); E.clips.splice(i, 0, m); draw(); };
  });
}

async function save(asNew){
  if (!E.clips.length) return alert("Nothing is kept – there would be no video.");
  const msg = asNew ? "Save this edit as a NEW tape in the Library? The original stays as it is."
                    : "Save your changes? You can always come back, change the edit, or restore the unedited original.";
  if (!confirm(msg)) return;
  const r = await post("/api/edit/save", {folder: E.folder, clips: E.clips, as_new: asNew});
  if (!r.ok) return alert("Couldn't save: " + r.error);
  E.dirty = false; watchJob();
}

async function watchJob(){
  const el = $("#ed-job");
  ["#ed-save", "#ed-saveas"].forEach(s => $(s).disabled = true);
  while (E){
    const j = await fetch("/api/edit/job?folder=" + encodeURIComponent(E.folder)).then(r => r.json());
    if (j.state === "rendering"){
      el.innerHTML = `Saving… ${Math.round(j.pct || 0)}%<div class="bar"><i style="width:${j.pct || 0}%"></i></div><span class="mute">You can leave this page – it keeps going.</span>`;
    } else if (j.state === "done"){
      el.innerHTML = `<span style="color:var(--ok)">✅ Saved${j.result && j.result !== E.folder ? " as new tape " + esc(j.result) : ""}.</span>`;
      ["#ed-save", "#ed-saveas"].forEach(s => $(s).disabled = false);
      if (!j.result || j.result === E.folder){ $("#ed-revert").hidden = false; E.edited = true; }
      return;
    } else if (j.state === "failed"){
      el.innerHTML = `<span style="color:var(--rec)">Saving failed: ${esc(j.error)}</span>`;
      ["#ed-save", "#ed-saveas"].forEach(s => $(s).disabled = false);
      return;
    } else return;
    await new Promise(r => setTimeout(r, 1500));
  }
}

async function revert(){
  if (!confirm("Throw away all edits and restore the unedited original video?")) return;
  const r = await post("/api/edit/revert", {folder: E.folder});
  if (!r.ok) return alert("Couldn't restore: " + (r.error || ""));
  const f = E.folder; E.dirty = false; openEditor(f);
}

// ------------------------------------------------------------- delete / restore
window.deleteTape = function(folder, hasOriginal){
  const d = document.createElement("dialog"); d.className = "ed-dlg";
  d.innerHTML = `<h3>Delete ${esc(folder)}?</h3>
    <p>It moves to <b>Recently deleted</b> at the bottom of the Library, where you can restore it for 30 days.</p>
    ${hasOriginal ? `<label><input type="checkbox" id="del-orig"> Also delete the original recording<br>
      <span class="small mute">Without the original the tape can't be re-processed later.</span></label>` : ""}
    <div class="ed-row" style="justify-content:flex-end;margin-top:16px"><button class="b" id="del-no">Cancel</button>
    <button class="b r" id="del-yes">🗑 Delete</button></div>`;
  document.body.appendChild(d); d.showModal();
  d.querySelector("#del-no").onclick = () => { d.close(); d.remove(); };
  d.querySelector("#del-yes").onclick = async () => {
    const orig = !!(d.querySelector("#del-orig") || {}).checked;
    const r = await post("/api/delete", {folder, original: orig});
    d.close(); d.remove();
    if (!r.ok) alert("Couldn't delete: " + r.error);
    if (window.loadLibrary) window.loadLibrary();
  };
};

window.loadTrash = async function(){
  const items = await fetch("/api/trash").then(r => r.json());
  const el = document.getElementById("trash"); if (!el) return;
  el.hidden = !items.length;
  el.innerHTML = `<h2>Recently deleted</h2><div class="small mute">Kept for 30 days, then removed for good.</div>` +
    items.map(t => `<div class="ed-clip"><span class="t">${esc(t.name)} <span class="mute">· deleted ${esc(t.deleted)}${t.with_original ? " · with original" : ""} · ${(t.size / 1e6).toFixed(0)} MB</span></span>
      <button class="b" onclick="restoreTape('${esc(t.id)}')">↶ Restore</button></div>`).join("");
};

window.restoreTape = async function(id){
  const r = await post("/api/restore", {id});
  if (!r.ok) alert("Couldn't restore: " + r.error);
  if (window.loadLibrary) window.loadLibrary();
};
{ const h = window.START_HASH || location.hash; if (h.startsWith("#edit=")) openEditor(decodeURIComponent(h.slice(6))); }
})();
