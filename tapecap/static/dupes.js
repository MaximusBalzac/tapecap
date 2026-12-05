// TapeCap – 🔁 Duplicates: find tapes that are the same video and keep the longer version.
(() => {
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const post = (p, body) => fetch(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}).then(r => r.json());
const get = p => fetch(p).then(r => r.json());
const tc = s => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };
let R = null, poller = null;

const src = it => it.kind === "library" ? "/files/lib/" + encodeURIComponent(it.folder) + "/" + encodeURIComponent(it.file)
  : "/files/orig/" + it.original_path.split("/").map(encodeURIComponent).join("/");
const thumb = it => it.kind === "library" ? "/files/lib/" + encodeURIComponent(it.folder) + "/contact_sheet.jpg" : "";

function tape(it, role, at){
  const tag = role === "keep" ? `<span class="tag done">KEEP – longer</span>` : role === "drop" ? `<span class="tag failed">DELETE – shorter</span>` : "";
  const img = thumb(it);
  return `<div style="flex:1;min-width:220px;display:flex;gap:8px;align-items:flex-start">
    ${img ? `<img src="${img}" style="width:96px;border-radius:6px;cursor:pointer" title="Play" onclick="dupPlay('${esc(src(it))}', ${at || 0})" onerror="this.remove()">` : ""}
    <div style="min-width:0"><div style="word-break:break-all"><b>${esc(it.name)}</b></div>
      <div class="small mute">${tc(it.length)}${it.kind === "original" ? " · not processed yet" : it.upscaled ? " · upscaled" : ""}</div>
      <div style="margin-top:4px">${tag} <button class="b" style="padding:2px 8px" onclick="dupPlay('${esc(src(it))}', ${at || 0})">▶${at ? " from " + tc(at) : ""}</button></div></div></div>`;
}

function render(){
  const c = $("#dupes"); if (!c || !R) return;
  const sc = R.scan || {}, pairs = R.pairs || [], it = R.items || {};
  let h = `<h2>🔁 Duplicates</h2>`;
  if (sc.state === "scanning"){
    const n = sc.total ? Math.floor(100 * sc.done / sc.total) : 0;
    h += `<p>${sc.step === "Comparing" ? "Comparing the tapes…" : `Listening to the tapes… <b>${sc.done} of ${sc.total}</b> <span class="small mute">${esc(sc.current || "")}</span>`}</p>
      <div style="height:8px;border-radius:4px;background:var(--bg);overflow:hidden"><div style="height:100%;width:${n}%;background:#22c55e"></div></div>
      <div class="ed-help">The first check takes about 30 seconds per hour of video; after that only new tapes are read.</div>`;
    c.innerHTML = h; return;
  }
  const same = pairs.filter(p => p.same), part = pairs.filter(p => !p.same);
  if (!R.time){
    h += `<div class="ed-help">Finds tapes that are the same video – a tape captured twice, or a shorter capture of part of a tape – by comparing their sound, and keeps the longer one.</div>
      <div class="ed-row"><button class="b p" onclick="dupScan()">🔍 Find duplicates</button></div>`;
  } else if (!pairs.length){
    h += `<p>✅ No duplicates <span class="small mute">· last checked ${esc(R.time)}</span> <button class="b" onclick="dupScan()">🔍 Check again</button></p>`;
  } else {
    h += `<div class="small mute">Last checked ${esc(R.time)}. Deleted tapes go to Recently deleted (with their originals) and can be restored for 30 days.</div>`;
    if (same.length > 1) h += `<div class="ed-row"><button class="b p" onclick="dupDelete(null)">🗑 Delete all ${same.length} shorter copies – keep the longer ones</button></div>`;
    h += same.map(p => {
      const keep = it[p.keep], drop = it[p.drop];
      if (!keep || !drop) return "";
      const dropIsShort = p.drop === p.a;
      return `<div style="border:1px solid var(--line, #333);border-radius:8px;padding:10px;margin-top:10px">
        <div class="small" style="margin-bottom:8px">${Math.round(p.cover * 100)}% of the shorter one is in the longer one${p.offset > 1 ? `, starting ${tc(p.offset)} into it` : ""} – the same video.</div>
        <div style="display:flex;gap:12px;flex-wrap:wrap">${tape(keep, "keep", dropIsShort ? p.offset : 0)}${tape(drop, "drop", dropIsShort ? 0 : p.offset)}</div>
        <div class="ed-row" style="margin-top:8px"><button class="b" onclick="dupDelete('${esc(p.drop)}')">🗑 Delete the shorter one</button>
          <button class="b" onclick="dupDismiss('${esc(p.a)}','${esc(p.b)}')">Not the same – keep both</button></div></div>`;
    }).join("");
    if (part.length) h += `<div style="margin-top:12px"><b>Overlapping</b> <span class="small mute">– share some video but each has parts the other doesn't (e.g. a tape captured in two pieces). Nothing to delete; check them yourself.</span></div>` +
      part.map(p => { const a = it[p.a], b = it[p.b]; if (!a || !b) return "";
        return `<div style="border:1px solid var(--line, #333);border-radius:8px;padding:10px;margin-top:8px">
          <div class="small" style="margin-bottom:8px">${tc(p.matched)} in common (${Math.round(p.cover * 100)}% of the shorter one).</div>
          <div style="display:flex;gap:12px;flex-wrap:wrap">${tape(a, "", 0)}${tape(b, "", p.offset)}</div>
          <div class="ed-row" style="margin-top:8px"><button class="b" onclick="dupDismiss('${esc(p.a)}','${esc(p.b)}')">OK – hide this</button></div></div>`; }).join("");
    h += `<div class="ed-row" style="margin-top:12px"><button class="b" onclick="dupScan()">🔍 Check again</button></div>`;
  }
  if (sc.state === "failed") h += `<div class="small" style="color:var(--rec)">The last check failed: ${esc(sc.error)}</div>`;
  c.innerHTML = h;
}

window.loadDupes = async () => {
  R = await get("/api/dupes").catch(() => null);
  render();
  if (R && R.scan && R.scan.state === "scanning"){ if (!poller) poller = setInterval(loadDupes, 2000); }
  else if (poller){ clearInterval(poller); poller = null; if (window.loadLibrary) loadLibrary(); }
};
window.dupScan = async () => { await post("/api/dupes/scan", {}); loadDupes(); };
window.dupPlay = (s, at) => { if (window.play) play(s, ""); const v = $("#video"); if (v && at) v.currentTime = at; };
window.dupDismiss = async (a, b) => { await post("/api/dupes/dismiss", {a, b}); loadDupes(); };
window.dupDelete = async id => {
  const it = R.items || {};
  const ids = id ? [id] : R.pairs.filter(p => p.same).map(p => p.drop);
  const names = [...new Set(ids)].map(x => (it[x] || {}).name).filter(Boolean);
  if (!confirm(`Delete ${names.length === 1 ? "this shorter copy" : `these ${names.length} shorter copies`}?\n\n${names.join("\n")}\n\nThe longer versions stay. Deleted tapes (and their originals) can be restored from Recently deleted for 30 days.`)) return;
  const r = await post("/api/dupes/delete", id ? {id} : {all: true});
  if (!r.ok) alert((r.deleted.length ? `Deleted ${r.deleted.length}. ` : "") + "Couldn't delete: " + r.error);
  if (window.loadLibrary) loadLibrary(); else loadDupes();
};
})();
