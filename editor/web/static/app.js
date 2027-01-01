// The page around it all: home, videos and music, switched without loading a new page.
const App = { freeGb: Infinity };
const VIEWS = { "/": "home", "/new": "new", "/videos": "videos", "/music": "music", "/sounds": "sounds" };
const NAMES = { home: "Shorts Editor", new: "New video", videos: "Videos", music: "Music", sounds: "Sound effects" };
let view = null, timer = null;

function showView() {
  clearTimeout(timer);
  const next = VIEWS[location.pathname] || "home";
  if (next !== view) Song.stop();
  view = next;
  document.title = NAMES[view];
  document.querySelectorAll(".view").forEach(v => { v.hidden = v.id !== "v-" + view; });
  document.querySelectorAll("[data-nav]").forEach(a => a.dataset.nav === view ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  ({ home: loadHome, videos: loadVideos, music: loadMusic, sounds: loadSounds })[view]?.();
}
function go(url) {
  if (url === location.pathname + location.search) return;
  history.pushState(null, "", url);
  const swap = () => { showView(); scrollTo({ top: 0 }); };
  document.startViewTransition && !matchMedia("(prefers-reduced-motion: reduce)").matches ? document.startViewTransition(swap) : swap();
}
document.addEventListener("click", e => {
  const a = e.target.closest("a[href]");
  if (!a || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || a.target || a.origin !== location.origin || !(a.pathname in VIEWS)) return;
  e.preventDefault();
  if (a.dataset.nav === "new" && view === "new") return New.start(null);
  go(a.pathname + a.search);
});
addEventListener("popstate", showView);

// ---------------------------------------------------------------- a video in a list
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });
const STATE = { queued: "Waiting", processing: "Working", rendering: "Rendering", error: "Failed", archived: "Files deleted" };
function about(v) {
  const bits = [v.made && DAY.format(new Date(v.made))];
  if (v.kind === "recording") bits.push(`${v.topics} topic${v.topics === 1 ? "" : "s"}`);
  else if (v.duration) bits.push(fmtTime(v.duration));
  if (v.kind === "captions") bits.push("captions only");
  return bits.filter(Boolean).join(", ");
}
function badge(v) {
  const st = v.status.state;
  if (STATE[st]) return `<span class="tag ${st}">${STATE[st]}</span>`;
  if (v.status.awaiting) return '<span class="tag queued">Check the cut</span>';
  return v.kind === "recording" ? '<span class="tag">Recording</span>' : v.final ? '<span class="tag done">Finished</span>' : "";
}
function tile(v) {
  const busy = ["processing", "rendering"].includes(v.status.state);
  return `<article class="vid" data-id="${esc(v.id)}">
    <a href="/job/${encodeURIComponent(v.id)}"><span class="pic ${v.kind}">${v.thumb ? `<img src="${esc(v.thumb)}" alt="" loading="lazy">` : icon("film")}${badge(v)}</span>
      <b title="${esc(v.title)}">${esc(v.title)}</b><small>${esc(about(v))}</small>
      ${BUSY.has(v.status.state) ? `<small class="lit">${esc(v.status.message || "")}</small>` : v.parent ? `<small title="Cut from this recording">${esc(v.parent)}</small>` : ""}</a>
    <details class="menu"><summary class="iconbtn" aria-label="More for ${esc(v.title)}">${icon("more")}</summary><div>
      <button data-do="rename">Rename</button>
      <button data-do="delete" class="danger" ${busy ? 'disabled title="It is being worked on right now"' : ""}>Delete (${v.mb > 999 ? (v.mb / 1000).toFixed(1) + " GB" : Math.round(v.mb) + " MB"})</button></div></details></article>`;
}
const seen = {};
function put(box, items, empty) {
  items.forEach(v => { seen[v.id] = v; });
  const html = items.map(tile).join("") || `<p class="empty">${empty}</p>`;
  if (box.filled === html || box.querySelector("details[open]")) return;      // leave an open menu alone
  box.filled = html; box.innerHTML = html;
}
const waiting = n => Array(n).fill('<article class="vid wait"><span class="pic"></span><b></b></article>').join("");
document.addEventListener("click", async e => {
  const b = e.target.closest(".vid [data-do]"); if (!b) return;
  const v = seen[b.closest(".vid").dataset.id], url = `/api/jobs/${encodeURIComponent(v.id)}`;
  b.closest("details").open = false;
  try {
    if (b.dataset.do === "rename") {
      const name = await ask("Leave it empty to go back to the name of the file.", { title: "Rename", ok: "Save", input: v.title });
      if (name == null) return;
      await api(url + "/title", { json: { title: name } });
    } else {
      const note = v.kind === "recording" ? "\n\nClips you already made from it stay." : v.final ? "\n\nThe finished video goes too, so download it first if you still need it." : "";
      if (!await ask(`"${v.title}" and all its files are deleted. This can't be undone.${note}`, { title: "Delete this video?", ok: "Delete", danger: true })) return;
      await api(url, { method: "DELETE" });
      showDisk();
    }
  } catch (err) { tell(err.message); }
  showView();
});

// ---------------------------------------------------------------- home
async function loadHome() {
  try {
    if (!$("#recent").filled) $("#recent").innerHTML = waiting(6);
    const [d, w] = await Promise.all([api("/api/videos?per=6&sort=touched"), api("/api/videos?per=20&show=working")]);
    if (view !== "home") return;
    const c = d.counts;
    $("#doorcount").textContent = c.all ? `${c.all} video${c.all === 1 ? "" : "s"}, ${c.final} finished` : "Nothing here yet";
    $("#recentbox").hidden = !c.all;
    put($("#recent"), d.items, "");
    $("#nowbox").hidden = !w.items.length;
    $("#now").innerHTML = w.items.map(v => `<a class="line" href="/job/${encodeURIComponent(v.id)}"><b>${esc(v.title)}</b><span class="muted grow">${esc(v.status.message || "")}</span>${badge(v)}</a>`).join("");
    if (w.items.length) timer = setTimeout(loadHome, 3000);
  } catch (e) { $("#recent").innerHTML = `<p class="empty">${esc(e.message)}</p>`; }
}

// ---------------------------------------------------------------- videos
const SHOWS = [["all", "All"], ["working", "In progress"], ["unfinished", "To finish"], ["final", "Finished"], ["recordings", "Recordings"]];
async function loadVideos() {
  const p = new URLSearchParams(location.search), show = p.get("show") || "all", page = +p.get("page") || 1, q = p.get("q") || "";
  if (document.activeElement !== $("#q")) $("#q").value = q;
  if (!$("#list").filled) $("#list").innerHTML = waiting(12);
  try {
    const d = await api(`/api/videos?${new URLSearchParams({ page, show, q })}`);
    if (view !== "videos" || location.search !== (p.size ? "?" + p : "") && new URLSearchParams(location.search).toString() !== p.toString()) return;
    const url = o => "/videos?" + new URLSearchParams(Object.entries({ show, q, page: 1, ...o }).filter(([k, v]) => v && !(k === "show" && v === "all") && !(k === "page" && v === 1)));
    $("#shows").innerHTML = SHOWS.filter(([k]) => k === "all" || k === show || d.counts[k]).map(([k, l]) => `<a href="${esc(url({ show: k }).replace(/\?$/, ""))}" ${k === show ? 'aria-current="true"' : ""}>${l} <span>${d.counts[k]}</span></a>`).join("");
    put($("#list"), d.items, q ? "No video has that name." : show === "all" ? 'No videos yet. <a href="/new">Make your first one</a>' : "Nothing here right now.");
    const n = d.pages;
    $("#pager").hidden = n < 2;
    $("#pager").innerHTML = `<a class="button" ${d.page > 1 ? `href="${esc(url({ page: d.page - 1 }))}"` : 'aria-disabled="true"'}>${icon("back")} Newer</a><span class="muted">Page ${d.page} of ${n}</span>
      <a class="button" ${d.page < n ? `href="${esc(url({ page: d.page + 1 }))}"` : 'aria-disabled="true"'}>Older ${icon("next")}</a>`;
    if (d.items.some(v => BUSY.has(v.status.state))) timer = setTimeout(loadVideos, 3000);
  } catch (e) { $("#list").filled = ""; $("#list").innerHTML = `<p class="empty">${esc(e.message)}</p>`; }
}
let typing = null;
$("#q").addEventListener("input", () => {
  clearTimeout(typing);
  typing = setTimeout(() => {
    const p = new URLSearchParams(location.search), q = $("#q").value.trim();
    p.delete("page"); q ? p.set("q", q) : p.delete("q");
    history.replaceState(null, "", "/videos" + (p.size ? "?" + p : "")); clearTimeout(timer); loadVideos();
  }, 200);
});

// ---------------------------------------------------------------- music
let lib = null;
function drawMusic(l) {
  lib = l;
  $("#moodlist").innerHTML = l.moods.map(m => `<option value="${esc(m)}">`).join("");
  $("#mstate").textContent = l.tracks.length ? "" : "No songs yet.";
  $("#tracks").innerHTML = l.tracks.map(t => `
    <div class="track" data-file="${esc(t.file)}">${songButton(t.file)}
      <input class="tname" data-k="title" value="${esc(t.title || t.file)}" title="${esc(t.file)}" aria-label="Title" maxlength="120">
      <label class="chk">Mood <input data-k="mood" list="moodlist" value="${esc(t.mood)}"></label>
      <label class="chk">Energy <select data-k="energy">${opts([["low", "Low"], ["medium", "Medium"], ["high", "High"]], t.energy)}</select></label>
      <span class="muted small num">${Math.round(t.bpm)} bpm, ${fmtTime(t.duration)}</span>
      <button type="button" class="iconbtn" data-drop title="Delete this song" aria-label="Delete ${esc(t.title || t.file)}">${icon("trash")}</button>
    </div>`).join("");
  Song.paint();
}
async function loadMusic() {
  try { drawMusic(await api("/api/music")); } catch (e) { $("#mstate").textContent = e.message; }
}
$("#tracks").addEventListener("change", async e => {
  const row = e.target.closest(".track"), k = e.target.dataset.k; if (!row || !k) return;
  try { await api(`/api/music/track?file=${encodeURIComponent(row.dataset.file)}`, { json: { [k]: e.target.value } }); }
  catch (err) { tell(err.message); loadMusic(); }
});
$("#tracks").addEventListener("keydown", e => { if (e.key === "Enter") e.target.blur(); });
$("#tracks").addEventListener("click", async e => {
  if (!e.target.closest("[data-drop]")) return;
  const file = e.target.closest(".track").dataset.file, t = lib.tracks.find(t => t.file === file);
  if (!await ask(`"${t.title || file}" is deleted from this PC.\n\nFinished videos keep it. A video that uses it has no music if you render it again.`, { title: "Delete this song?", ok: "Delete", danger: true })) return;
  Song.stop();
  try { drawMusic(await api(`/api/music/track?file=${encodeURIComponent(file)}`, { method: "DELETE" })); } catch (err) { tell(err.message); }
});
$("#mupload").addEventListener("change", async e => {
  const fd = new FormData(), n = e.target.files.length;
  [...e.target.files].forEach(f => fd.append("files", f)); e.target.value = "";
  $("#mstate").textContent = `Adding ${n} song${n === 1 ? "" : "s"} and measuring how loud and fast ${n === 1 ? "it is" : "they are"}…`;
  const r = await fetch("/api/music/upload", { method: "POST", body: fd }).catch(() => null);
  if (!r?.ok) tell((await r?.json().catch(() => null))?.detail || "The upload failed.");
  loadMusic();
});

// ---------------------------------------------------------------- sound effects
function drawSounds(l) {
  $("#sstate").innerHTML = l.notes.map(esc).join("<br>") || (l.sounds.length ? "" : "No sounds yet.");
  $("#sstarter").hidden = l.starter.every(n => l.sounds.some(s => s.file === n + ".wav"));
  $("#effects").innerHTML = l.sounds.map(s => `
    <div class="track effect" data-file="${esc(s.file)}">${effectButton(s.file)}
      <input class="tname" data-k="title" value="${esc(s.title)}" title="${esc(s.file)}" aria-label="Name" maxlength="80">
      <input class="about" data-k="about" value="${esc(s.about)}" placeholder="What is it for? e.g. when I snap my fingers" aria-label="What ${esc(s.title)} is for" maxlength="200">
      <span class="muted small num">${s.duration.toFixed(1)} s</span>
      <button type="button" class="iconbtn" data-drop title="Delete this sound" aria-label="Delete ${esc(s.title)}">${icon("trash")}</button>
    </div>`).join("");
  Song.paint();
}
const soundUrl = el => `/api/sounds/item?file=${encodeURIComponent(el.closest(".track").dataset.file)}`;
async function loadSounds(path = "/api/sounds", opts) {
  try { drawSounds(await api(path, opts)); } catch (e) { $("#sstate").textContent = e.message; }
}
$("#effects").addEventListener("change", async e => {
  const k = e.target.dataset.k; if (!k) return;
  try { await api(soundUrl(e.target), { json: { [k]: e.target.value } }); } catch (err) { tell(err.message); loadSounds(); }
});
$("#effects").addEventListener("keydown", e => { if (e.key === "Enter") e.target.blur(); });
$("#effects").addEventListener("click", async e => {
  if (!e.target.closest("[data-drop]")) return;
  const url = soundUrl(e.target), name = e.target.closest(".track").querySelector(".tname").value;
  if (!await ask(`"${name}" is deleted from this PC.\n\nFinished videos keep it. A video that uses it no longer has it if you render it again.`, { title: "Delete this sound?", ok: "Delete", danger: true })) return;
  Song.stop();
  try { drawSounds(await api(url, { method: "DELETE" })); } catch (err) { tell(err.message); }
});
$("#sadd").onclick = () => loadSounds("/api/sounds/starter", { method: "POST" });
$("#supload").addEventListener("change", async e => {
  const fd = new FormData();
  [...e.target.files].forEach(f => fd.append("files", f)); e.target.value = "";
  $("#sstate").textContent = "Adding…";
  loadSounds("/api/sounds/upload", { method: "POST", body: fd });
});

(async () => {
  const info = await showDisk();
  if (!info) return;
  App.freeGb = info.free_gb;
  const warn = [];
  if (!info.transcriber_ready) warn.push("No transcription key yet: add DEEPGRAM_API_KEY (or GROQ_API_KEY) to .env on the PC that runs the editor.");
  if (!info.llm.length) warn.push("No AI key: captions won't be cleaned and the AI box is off (add GROQ_API_KEY).");
  $("#keys").hidden = !warn.length; $("#keys").innerHTML = warn.map(esc).join("<br>");
})();
showView();
