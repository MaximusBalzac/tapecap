// TapeCap – 💾 Copy to USB: copy a finished tape (video + subtitles) to a USB drive that was just plugged in.
(() => {
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const post = (p, body) => fetch(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}).then(r => r.json());
const get = p => fetch(p).then(r => r.json());
const gb = b => b == null ? "?" : b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : Math.round(b / 1e6) + " MB";
const dname = d => (d.label ? `“${d.label}”` : d.name) + ` (${gb(d.size)}${d.free != null ? ", " + gb(d.free) + " free" : ""})`;
const card = () => $("#usb");
let waiting = null, poller = null, lastJob = null;

function show(html){ const c = card(); if (!c) return; c.hidden = !html; c.innerHTML = html; }

window.usbCancelWait = () => { waiting = null; show(""); };

window.copyToUsb = async folder => {
  let st = await get("/api/usb");
  if (st.job && ["starting", "copying", "checking"].includes(st.job.state)) return alert("A copy to USB is already running – wait for it to finish.");
  if (!st.drives.length){
    // wait for the drive to be plugged in
    const me = waiting = {folder, until: Date.now() + 180000};
    show(`<h2>💾 Copy to USB</h2><p>🔌 <b>Plug in the USB drive now…</b> It will be found automatically.</p>
      <div class="small mute">Copying <b>${esc(folder)}</b></div>
      <div class="ed-row" style="margin-top:10px"><button class="b" onclick="usbCancelWait()">Cancel</button></div>`);
    card().scrollIntoView({behavior: "smooth", block: "nearest"});
    while (waiting === me && Date.now() < me.until){
      await new Promise(r => setTimeout(r, 2000));
      st = await get("/api/usb").catch(() => ({drives: []}));
      if (st.drives.length) break;
    }
    if (waiting !== me) return;                 // cancelled
    waiting = null;
    if (!st.drives.length){ show(""); return alert("No USB drive was found. Plug it in and press 💾 Copy to USB again."); }
    await new Promise(r => setTimeout(r, 1500));  // let the drive settle (and the desktop mount it)
    st = await get("/api/usb");
  }
  let d = st.drives[0];
  if (st.drives.length > 1){
    const list = st.drives.map((x, i) => `${i + 1}. ${dname(x)}`).join("\n");
    const pick = prompt(`More than one USB drive is plugged in. Which one? Type its number:\n\n${list}`, "1");
    if (pick === null){ show(""); return; }
    d = st.drives[parseInt(pick, 10) - 1];
    if (!d){ show(""); return alert("There's no drive with that number."); }
  } else if (!confirm(`Copy ${folder} to the USB drive ${dname(d)}?\n\nIt goes into a folder called TapeCap on the drive.`)){ show(""); return; }
  const r = await post("/api/usb/copy", {folder, device: d.device});
  if (!r.ok){ show(""); return alert("Couldn't copy: " + r.error); }
  watch();
};

window.usbEject = async device => {
  const b = $("#usb-eject"); if (b){ b.disabled = true; b.textContent = "Ejecting…"; }
  const r = await post("/api/usb/eject", {device});
  if (!r.ok){ if (b){ b.disabled = false; b.textContent = "⏏ Eject"; } return alert("Couldn't eject: " + r.error); }
  show(`<h2>💾 Copy to USB</h2><p>✅ <b>Safe to unplug the drive now.</b></p>
    <div class="ed-row"><button class="b" onclick="usbClose()">OK</button></div>`);
};
window.usbClose = () => { lastJob = null; show(""); };

function render(j){
  const pc = j.total ? Math.floor(100 * j.done / j.total) : 0;
  const secs = (Date.now() / 1000 - j.started) || 1, speed = j.done / secs;
  const eta = speed > 0 && j.state === "copying" ? Math.ceil((j.total - j.done) / speed / 60) : null;
  const head = `<h2>💾 Copy to USB</h2><div class="small mute">${esc(j.tape)} → ${esc(j.drive)}</div>`;
  if (j.state === "done") return show(head + `<p>✅ <b>Copied and checked</b> – ${gb(j.total)} in the TapeCap folder on the drive.</p>
    <div class="ed-help">Press Eject before unplugging the drive, so nothing on it gets damaged.</div>
    <div class="ed-row"><button class="b p" id="usb-eject" onclick="usbEject('${esc(j.device)}')">⏏ Eject</button>
    <button class="b" onclick="usbClose()">Close</button></div>`);
  if (j.state === "failed") return show(head + `<p style="color:var(--rec)">❌ <b>The copy didn't finish:</b> ${esc(j.error)}</p>
    <div class="ed-row"><button class="b" onclick="usbClose()">Close</button></div>`);
  const what = j.state === "checking" ? "Checking the copy on the drive…" : j.state === "starting" ? "Opening the drive…" : `Copying ${esc(j.file)}…`;
  show(head + `<p>${what} <b>${pc}%</b> <span class="small mute">${gb(j.done)} of ${gb(j.total)}${eta != null ? ` · about ${eta} min left` : ""}</span></p>
    <div style="height:10px;border-radius:5px;background:var(--bg);overflow:hidden"><div style="height:100%;width:${pc}%;background:#22c55e"></div></div>
    <div class="ed-help">Don't unplug the drive yet.</div>`);
}

function watch(){
  if (poller) return;
  const tick = async () => {
    const st = await get("/api/usb").catch(() => null);
    const j = st && st.job;
    if (j && j.state && !j.ejected){ render(j); lastJob = j; }
    if (!j || !["starting", "copying", "checking"].includes(j.state)){ clearInterval(poller); poller = null; }
  };
  tick(); poller = setInterval(tick, 1500);
}

// a copy still running (or just finished) when the page is opened
get("/api/usb").then(st => { const j = st.job; if (j && j.state && !j.ejected && (["starting", "copying", "checking"].includes(j.state) || Date.now() / 1000 - (j.finished || 0) < 600)) watch(); }).catch(() => {});
})();
