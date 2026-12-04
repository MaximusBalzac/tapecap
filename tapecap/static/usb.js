// TapeCap – 💾 Copy to USB: queue finished tapes (video + subtitles) and copy them to a USB drive that was just plugged in.
(() => {
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const post = (p, body) => fetch(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}).then(r => r.json());
const get = p => fetch(p).then(r => r.json());
const gb = b => b == null ? "?" : b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : Math.round(b / 1e6) + " MB";
const dname = d => (d.label ? `“${d.label}”` : d.name) + ` (${gb(d.size)}${d.free != null ? ", " + gb(d.free) + " free" : ""})`;
const RUNNING = ["starting", "copying", "checking"];
let poller = null, last = "", chosen = null, dismissed = 0, ejectedMsg = false, S = null;

function show(html){
  const c = $("#usb"); if (!c) return;
  c.hidden = !html;
  if (html !== last){ c.innerHTML = html; last = html; }   // don't redraw (and close the drive list) for nothing
}

window.copyToUsb = async folder => {
  const r = await post("/api/usb/add", {folder});
  if (!r.ok) return alert("Couldn't add it: " + r.error);
  ejectedMsg = false;
  await refresh();
  $("#usb").scrollIntoView({behavior: "smooth", block: "nearest"});
};
window.usbRemove = async folder => { await post("/api/usb/remove", {folder}); refresh(); };
window.usbPick = v => { chosen = v; };
window.usbStart = async () => {
  const d = S && (S.drives.find(x => x.device === chosen) || S.drives[0]);
  if (!d) return;
  const b = $("#usb-start"); if (b){ b.disabled = true; b.textContent = "Starting…"; }
  const r = await post("/api/usb/copy", {device: d.device});
  if (!r.ok){ if (b) b.disabled = false; last = ""; refresh(); return alert("Couldn't start: " + r.error); }
  refresh();
};
window.usbEject = async device => {
  const b = $("#usb-eject"); if (b){ b.disabled = true; b.textContent = "Ejecting…"; }
  const r = await post("/api/usb/eject", {device});
  if (!r.ok){ if (b){ b.disabled = false; b.textContent = "⏏ Eject"; } return alert("Couldn't eject: " + r.error); }
  ejectedMsg = true; refresh();
};
window.usbClose = () => { dismissed = (S && S.job && S.job.finished) || Date.now() / 1000; ejectedMsg = false; refresh(); };

function queueHtml(q, running){
  if (!q.length) return running ? `<div class="small mute" style="margin-top:8px">Click 💾 Copy to USB on more tapes to add them to the queue.</div>` : "";
  return `<div style="margin-top:10px"><b>${running ? "Next in the queue" : "Waiting to copy"}</b> <span class="small mute">(${q.length} tape${q.length === 1 ? "" : "s"}, ${gb(q.reduce((s, x) => s + x.size, 0))})</span></div>
    <div style="display:flex;flex-direction:column;gap:4px;margin-top:4px">${q.map((x, i) => `<div class="small" style="display:flex;gap:8px;align-items:center">
      <span class="mute">${i + 1}.</span><span style="flex:1">${esc(x.folder)} <span class="mute">· ${gb(x.size)}</span></span>
      <button class="b" style="padding:2px 8px" title="Take it out of the queue" onclick="usbRemove('${esc(x.folder)}')">✕</button></div>`).join("")}</div>`;
}

function resultsHtml(res){
  if (!res.length) return "";
  return `<div style="margin-top:10px;display:flex;flex-direction:column;gap:3px">${res.map(x => x.ok
    ? `<div class="small">✅ ${esc(x.tape)} <span class="mute">· ${gb(x.size)} copied and checked</span></div>`
    : `<div class="small" style="color:var(--rec)">❌ ${esc(x.tape)}: ${esc(x.error)}</div>`).join("")}</div>`;
}

function render(st){
  S = st;
  const j = st.job || {}, q = st.queue || [], res = st.results || [];
  const running = RUNNING.includes(j.state);
  const finished = (j.state === "done" || j.state === "failed") && (j.finished || 0) > dismissed;
  let h = `<h2>💾 Copy to USB</h2>`;
  if (ejectedMsg && !running && !q.length)
    return show(h + `<p>✅ <b>Safe to unplug the drive now.</b></p>${resultsHtml(res)}<div class="ed-row"><button class="b" onclick="usbClose()">OK</button></div>`);
  if (running){
    const pc = j.total ? Math.floor(100 * j.done / j.total) : 0;
    const secs = Math.max(1, Date.now() / 1000 - j.started), speed = j.done / secs;
    const eta = speed > 0 && j.state === "copying" && j.total ? Math.ceil((j.total - j.done) / speed / 60) : null;
    const what = j.state === "checking" ? "Checking the copy on the drive…" : j.state === "starting" ? "Opening the drive…" : `Copying ${esc(j.file)}…`;
    const n = (j.count || 1), of = n + q.length;
    h += `<div class="small mute">→ ${esc(j.drive)}${of > 1 ? ` · tape ${n} of ${of}` : ""}</div>
      ${j.tape ? `<p style="margin-bottom:4px"><b>${esc(j.tape)}</b></p>` : ""}
      <p style="margin-top:0">${what} <b>${pc}%</b> <span class="small mute">${gb(j.done)} of ${gb(j.total)}${eta != null ? ` · about ${eta} min left` : ""}</span></p>
      <div style="height:10px;border-radius:5px;background:var(--bg);overflow:hidden"><div style="height:100%;width:${pc}%;background:#22c55e"></div></div>
      <div class="ed-help">Don't unplug the drive yet.</div>` + resultsHtml(res) + queueHtml(q, true);
    return show(h);
  }
  if (finished){
    const bad = res.filter(x => !x.ok).length;
    h += `<div class="small mute">→ ${esc(j.drive)}</div>` + (j.state === "failed"
      ? `<p style="color:var(--rec)">❌ <b>Copying stopped:</b> ${esc(j.error)}</p>`
      : `<p>${bad ? "⚠️" : "✅"} <b>${bad ? `Finished – ${bad} tape${bad === 1 ? "" : "s"} could not be copied` : "All copied and checked"}</b> – in the TapeCap folder on the drive.</p>`)
      + resultsHtml(res);
  }
  if (q.length){
    h += queueHtml(q, false);
    if (!st.drives.length)
      h += `<p>🔌 <b>Plug in the USB drive…</b> <span class="small mute">It will be found automatically. You can keep adding tapes.</span></p>`;
    else {
      if (!st.drives.some(d => d.device === chosen)) chosen = (st.drives.find(d => d.device === j.device) || st.drives[0]).device;
      h += `<div class="ed-row" style="margin-top:10px;align-items:center">${st.drives.length > 1
          ? `<select onchange="usbPick(this.value)">${st.drives.map(d => `<option value="${esc(d.device)}"${d.device === chosen ? " selected" : ""}>${esc(dname(d))}</option>`).join("")}</select>`
          : `<span>Drive: <b>${esc(dname(st.drives[0]))}</b></span>`}
        <button class="b p" id="usb-start" onclick="usbStart()">Start copying ${q.length} tape${q.length === 1 ? "" : "s"}</button></div>`;
    }
  } else if (!finished) return show("");
  if (finished){
    h += `<div class="ed-row" style="margin-top:10px">${st.drives.some(d => d.device === j.device)
      ? `<button class="b${q.length ? "" : " p"}" id="usb-eject" onclick="usbEject('${esc(j.device)}')">⏏ Eject</button>` : ""}
      <button class="b" onclick="usbClose()">Close</button></div>
      ${st.drives.some(d => d.device === j.device) ? `<div class="ed-help">Press Eject before unplugging the drive, so nothing on it gets damaged.</div>` : ""}`;
  }
  show(h);
}

async function refresh(){
  const st = await get("/api/usb").catch(() => null);
  if (!st) return;
  render(st);
  const active = !$("#usb").hidden;
  if (active && !poller) poller = setInterval(refresh, 2000);
  if (!active && poller){ clearInterval(poller); poller = null; }
}

refresh();                     // a queue or copy from before the page was opened
})();
