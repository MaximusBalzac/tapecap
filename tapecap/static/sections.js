// TapeCap – 🎯 Pick sections: choose parts of an original capture and send only those for processing.
// Each section is copied out (no re-encoding) as a new tape named by the time it was recorded.
(() => {
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const post = (p, body) => fetch(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}).then(r => r.json());
const tc = s => { s = Math.max(0, s || 0); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = Math.floor(s % 60);
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };

document.head.insertAdjacentHTML("beforeend", `<style>
#tab-sections [hidden]{display:none!important}
#sx-video{width:100%;max-height:56vh;background:#000;border-radius:8px;display:block}
#sx-time{font:600 15px ui-monospace,monospace;margin:8px 0}
#sx-tl{position:relative;height:44px;border-radius:8px;background:#222;cursor:pointer;user-select:none;touch-action:none;margin:6px 0 4px;overflow:hidden}
#sx-tl .s{position:absolute;top:0;bottom:0;background:rgba(34,197,94,.45);border-left:2px solid #22c55e;border-right:2px solid #22c55e}
#sx-tl .s span{position:absolute;left:3px;top:2px;font:700 11px system-ui;color:#fff;background:#16a34a;padding:0 4px;border-radius:3px}
#sx-tl .m{position:absolute;top:0;bottom:0;background:rgba(250,204,21,.35);border-left:2px solid #facc15;border-right:2px solid #facc15}
#sx-tl .ph{position:absolute;top:-2px;bottom:-2px;width:2px;background:#ef4444;box-shadow:0 0 0 1px #fff}
</style>`);

const html = `
<div class="card">
  <div class="ed-top" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px">
    <button class="b" id="sx-back">← Back to Library</button><div id="sx-title" style="font-size:17px;font-weight:650;flex:1"></div></div>
  <video id="sx-video" playsinline preload="metadata"></video>
  <div id="sx-time"></div>
  <div id="sx-tl"></div>
  <div class="ed-help">Click or drag on the bar to move. Green = sections you picked. Yellow = what you are marking now.</div>
  <div class="ed-row">
    <button class="b" id="sx-play">▶ Play</button>
    <button class="b" data-step="-60">−1 min</button><button class="b" data-step="-5">−5s</button>
    <button class="b" data-step="5">+5s</button><button class="b" data-step="60">+1 min</button>
  </div>
  <div class="ed-row">
    <button class="b" id="sx-in" title="Key: I">[ Mark start</button>
    <button class="b" id="sx-out" title="Key: O">Mark end ]</button>
    <button class="b p" id="sx-add" title="Key: A">＋ Add this section</button>
    <button class="b" id="sx-clear">Clear marks</button>
  </div>
  <div class="ed-help" id="sx-marks"></div>
</div>
<div class="card">
  <h2>Sections to process</h2>
  <div class="ed-help">Each section becomes a tape of its own, named by the time it was recorded, and goes through the normal processing<span id="sx-where"></span>. Nothing is re-encoded, so a section may start a few seconds before your mark. The original is not changed.</div>
  <div id="sx-list" style="display:flex;flex-direction:column;gap:6px;margin-top:8px"></div>
  <div class="ed-row" style="margin-top:14px"><button class="b p" id="sx-send" disabled>Send for processing</button></div>
  <div id="sx-msg" class="small"></div>
</div>`;

let X = null;   // {name, dur, inP, outP, secs: [[a, b]]}

function sec(){ return document.getElementById("tab-sections"); }

window.openSections = function(name, path){
  if (!sec()){ const s = document.createElement("section"); s.id = "tab-sections"; document.querySelector("main").appendChild(s); }
  sec().innerHTML = html;
  ["status", "library", "settings", "editor"].forEach(x => { const el = document.getElementById("tab-" + x); if (el) el.hidden = true; });
  sec().hidden = false;
  X = {name, dur: 0, inP: null, outP: null, secs: []};
  $("#sx-title").textContent = "🎯 Pick sections of " + name;
  fetch("/api/config").then(r => r.json()).then(c => {
    const cf = c.config || {};
    if (cf.cloud_upscale === "process" && cf.cloud_upscale_backend === "colab") $("#sx-where").textContent = " (in Colab, because Cloud upscaling is set to process)";
  }).catch(() => {});
  const v = $("#sx-video");
  v.src = "/files/orig/" + path.split("/").map(encodeURIComponent).join("/");
  v.onloadedmetadata = () => { X.dur = v.duration || 0; draw(); };
  wire(); draw();
};

function close(){
  if (X && X.secs.length && !X.sent && !confirm("Leave without sending the sections you picked?")) return;
  const v = $("#sx-video"); if (v){ v.pause(); v.removeAttribute("src"); v.load(); }
  sec().hidden = true; X = null; document.onkeydown = null;
  if (window.show) window.show("library");
  if (window.loadLibrary) window.loadLibrary();
}

function seek(t){ const v = $("#sx-video"); if (!X.dur) return; v.currentTime = Math.max(0, Math.min(X.dur - 0.05, t)); draw(); }

function wire(){
  const v = $("#sx-video"), tl = $("#sx-tl");
  $("#sx-back").onclick = close;
  $("#sx-play").onclick = () => v.paused ? v.play() : v.pause();
  v.onplay = v.onpause = () => $("#sx-play").textContent = v.paused ? "▶ Play" : "⏸ Pause";
  v.ontimeupdate = drawBar;
  sec().querySelectorAll("[data-step]").forEach(b => b.onclick = () => seek(v.currentTime + parseFloat(b.dataset.step)));
  $("#sx-in").onclick = () => { X.inP = v.currentTime; if (X.outP != null && X.outP <= X.inP) X.outP = null; draw(); };
  $("#sx-out").onclick = () => { X.outP = v.currentTime; if (X.inP != null && X.inP >= X.outP) X.inP = null; draw(); };
  $("#sx-clear").onclick = () => { X.inP = X.outP = null; draw(); };
  $("#sx-add").onclick = add;
  $("#sx-send").onclick = send;
  let dragging = false;
  const at = ev => { const r = tl.getBoundingClientRect(); return Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * X.dur; };
  tl.onpointerdown = ev => { dragging = true; tl.setPointerCapture(ev.pointerId); v.pause(); seek(at(ev)); };
  tl.onpointermove = ev => { if (dragging) seek(at(ev)); };
  tl.onpointerup = () => dragging = false;
  document.onkeydown = ev => {
    if (!sec() || sec().hidden || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
    const k = ev.key.toLowerCase();
    if (k === " "){ ev.preventDefault(); $("#sx-play").click(); }
    else if (k === "i") $("#sx-in").click(); else if (k === "o") $("#sx-out").click(); else if (k === "a") $("#sx-add").click();
    else if (k === "arrowleft") seek(v.currentTime - (ev.shiftKey ? 60 : 5));
    else if (k === "arrowright") seek(v.currentTime + (ev.shiftKey ? 60 : 5));
  };
}

function add(){
  const a = X.inP ?? 0, b = X.outP ?? X.dur;
  if (X.inP == null && X.outP == null) return alert("Mark a start and/or an end first.");
  if (b - a < 5) return alert("A section must be at least 5 seconds long.");
  X.secs.push([a, b]); X.secs.sort((p, q) => p[0] - q[0]);
  X.inP = X.outP = null; draw();
}

async function send(){
  if (!X.secs.length) return;
  const total = X.secs.reduce((s, [a, b]) => s + b - a, 0);
  if (!confirm(`Send ${X.secs.length} section(s), ${tc(total)} in all, for processing?`)) return;
  $("#sx-send").disabled = true;
  const r = await post("/api/sections", {name: X.name, sections: X.secs});
  if (!r.ok){ $("#sx-send").disabled = false; return alert("Couldn't send them: " + r.error); }
  X.sent = true;
  $("#sx-msg").innerHTML = "✅ Copying the sections out now – they will show up in the Library as new tapes in a minute or two, then get processed. You can go back to the Library.";
}

function drawBar(){               // time + bar only: runs many times a second while playing
  if (!X) return;
  const v = $("#sx-video"), d = X.dur || 1, pc = t => (100 * t / d) + "%";
  $("#sx-time").textContent = `${tc(v.currentTime)} / ${tc(X.dur)}`;
  $("#sx-tl").innerHTML = X.secs.map(([a, b], i) => `<div class="s" style="left:${pc(a)};width:${pc(b - a)}"><span>${i + 1}</span></div>`).join("") +
    (X.inP != null || X.outP != null ? `<div class="m" style="left:${pc(X.inP ?? 0)};width:${pc((X.outP ?? X.dur) - (X.inP ?? 0))}"></div>` : "") +
    `<div class="ph" style="left:${pc(v.currentTime)}"></div>`;
  $("#sx-marks").textContent = X.inP != null || X.outP != null
    ? `Marked: ${tc(X.inP ?? 0)} → ${X.outP != null ? tc(X.outP) : "end"} – press “Add this section”.` : "";
}

function draw(){
  if (!X) return;
  drawBar();
  $("#sx-list").innerHTML = X.secs.length ? X.secs.map(([a, b], i) => `<div class="ed-clip"><span class="n">${i + 1}</span>
      <span class="t">${tc(a)} → ${tc(b)} <span class="mute">· ${tc(b - a)}</span></span>
      <button class="b" onclick="sxPlay(${i})">▶</button><button class="b" onclick="sxDel(${i})">🗑</button></div>`).join("")
    : `<span class="mute small">No sections yet – mark a start and an end, then press “Add this section”.</span>`;
  $("#sx-send").disabled = !X.secs.length || X.sent;
  $("#sx-send").textContent = X.secs.length ? `Send ${X.secs.length} section${X.secs.length === 1 ? "" : "s"} for processing` : "Send for processing";
}

window.sxPlay = i => { const v = $("#sx-video"); seek(X.secs[i][0]); v.play(); };
window.sxDel = i => { X.secs.splice(i, 1); draw(); };
})();
