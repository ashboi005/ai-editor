// Editor page: preview player, transcript editing, AI edit box, renders.
const JOB = decodeURIComponent(location.pathname.split("/").pop());
const video = $("#video");
let S = null;               // latest state from the server
let sel = new Set();        // selected word ids
let anchor = null;          // selection anchor id
let dragging = false, dragMoved = false;
let pollTimer = null;
let kept = [];              // kept words sorted by output time (for the playhead highlight)
let busy = false;           // a request is in flight

const STAGES = [["ingest", "Preparing files"], ["transcribe", "Transcribing"], ["clean", "Removing fillers & retakes"],
                ["polish", "Cleaning captions (AI)"], ["render", "Rendering preview"]];

document.title = `Edit · ${JOB}`;
$("#title").textContent = JOB;

// ---------------------------------------------------------------- loading & polling
async function load() {
  clearTimeout(pollTimer);
  try {
    setState(await api(`/api/jobs/${encodeURIComponent(JOB)}`));
  } catch (e) {
    showBanner(e.message, true);
    pollTimer = setTimeout(load, 4000);
  }
}

function setState(s) {
  S = s;
  render();
  if (BUSY.has(s.status.state)) pollTimer = setTimeout(load, 1500);
}

function previewStale() {
  return S.plan && S.preview && S.preview.version != null && S.preview.version !== S.plan.version;
}

// ---------------------------------------------------------------- rendering
function render() {
  const st = S.status.state;
  const pill = $("#pill");
  pill.className = "pill " + st;
  pill.textContent = st === "processing" || st === "rendering" || st === "queued" ? (S.status.message || st) : st;

  // Banner
  if (st === "error") showBanner(S.status.message || "Something failed", true);
  else if (st === "archived") showBanner("Media deleted after upload. The edit history is kept, but this job can't be rendered again.");
  else hideBanner();

  // Video: swap source only when the file actually changed, keeping the playhead.
  if (S.preview && video.dataset.src !== S.preview.url) {
    const t = video.currentTime || 0, wasPlaying = !video.paused;
    video.dataset.src = S.preview.url;
    video.src = S.preview.url;
    video.addEventListener("loadedmetadata", () => {
      video.currentTime = Math.min(t, video.duration || t);
      if (wasPlaying) video.play().catch(() => {});
    }, { once: true });
  }
  $("#vstate").textContent = !S.preview ? "" :
    (BUSY.has(st) && previewStale()) ? "Updating preview…" :
    previewStale() ? "Preview is out of date" : "";

  // Meta line
  if (S.plan) {
    const stats = S.stats || {};
    const bits = [`${fmtTime(S.plan.duration)} edit`, `${S.plan.cuts} pieces`];
    if (stats.talk_seconds_in) bits.push(`from ${fmtTime(stats.talk_seconds_in)} of talking`);
    if (stats.transcriber) bits.push(`${stats.transcriber}${stats.llm && stats.llm !== "none" ? " + " + stats.llm : ""}`);
    $("#meta").textContent = bits.join(" · ");
  }

  // Header buttons
  const ready = !!S.plan && st !== "archived";
  $("#undo").disabled = !S.history || !ready;
  $("#undo").title = S.history ? `Undo (Ctrl+Z) — ${S.history} step${S.history === 1 ? "" : "s"}` : "Nothing to undo";
  $("#rprev").disabled = !ready;
  $("#rfinal").disabled = !ready;
  const dl = $("#dl");
  if (S.final) {
    dl.hidden = false;
    dl.href = `/api/jobs/${encodeURIComponent(JOB)}/download/final`;
    const fresh = S.final.version === S.plan?.version;
    dl.textContent = fresh ? `⬇ Download (${S.final.mb} MB)` : "⬇ Download (older edit)";
    dl.className = fresh ? "button primary" : "button";
    $("#rfinal").className = fresh ? "" : "primary";
  } else dl.hidden = true;

  // Hook (don't clobber while typing)
  if (document.activeElement !== $("#hook")) $("#hook").value = S.plan?.hook_text || "";
  ["#hook", "#hooksave", "#prompt", "#send", "#cleanup", "#srt"].forEach(id => $(id).disabled = !ready);
  $("#srt").disabled = !ready;

  renderClips();
  renderTranscript();
  showDisk();
}

function renderClips() {
  if (!S.clips) { $("#clips").innerHTML = '<div class="muted">Processing…</div>'; return; }
  $("#clips").innerHTML = S.clips.map(c => {
    const frame = c.role === "still" ? "" : `
      <select data-clip="${esc(c.id)}" title="How this clip fits the vertical frame">
        <option value="fill" ${c.frame === "fill" ? "selected" : ""}>Fill (crop)</option>
        <option value="fitblur" ${c.frame === "fitblur" ? "selected" : ""}>Fit + blur</option>
      </select>`;
    const roleName = { talk: "talking", broll: "b-roll", still: "screenshot" }[c.role] || c.role;
    return `<div class="clip">
      <span class="cname" title="${esc(c.name)}"><span class="badge">${esc(c.id)}</span>${esc(c.name)}</span>${frame}
      <span class="csub">${roleName} · ${c.landscape ? "landscape" : "portrait"} · ${fmtTime(c.duration)}${c.note ? " · " + esc(c.note) : ""}
      ${c.role !== "talk" ? " · placement comes in a later update" : ""}</span>
    </div>`;
  }).join("");
}

function renderTranscript() {
  const box = $("#transcript");
  if (!S.words) {
    const cur = S.status.stage;
    const idx = STAGES.findIndex(([k]) => k === cur);
    box.innerHTML = S.status.state === "error" ? `<div class="muted">Processing failed. See the message above.</div>` :
      `<div class="stages">${STAGES.map(([k, label], i) =>
        `<div class="stage ${i < idx ? "done" : i === idx ? "active" : ""}">${i < idx ? "✓" : i === idx ? "●" : "○"} ${label}</div>`).join("")}</div>`;
    return;
  }
  const names = Object.fromEntries((S.clips || []).map(c => [c.id, c.name]));
  let html = "", lastClip = null;
  for (const w of S.words) {
    if (w.clip !== lastClip) {
      html += `<span class="clipsep">${esc(w.clip)} · ${esc(names[w.clip] || "")}</span>`;
      lastClip = w.clip;
    }
    const cls = ["w"];
    if (w.cut) cls.push("cut", "r-" + (w.reason || "manual"));
    if (w.display != null && w.display !== w.text) cls.push("edited");
    if (sel.has(w.id)) cls.push("sel");
    const title = w.cut ? `cut: ${w.reason || "manual"}` + (w.display ? ` · caption: ${w.display}` : "")
                        : (w.display && w.display !== w.text ? `heard: ${w.text}` : `${fmtTime(w.t)}`);
    html += `<span class="${cls.join(" ")}" data-id="${w.id}" title="${esc(title)}">${esc(w.display ?? w.text)}</span> `;
  }
  box.innerHTML = html;
  kept = S.words.filter(w => !w.cut && w.t != null).sort((a, b) => a.t - b.t);
  updateSelbar();
}

function updateSelbar() {
  const ids = [...sel];
  const words = ids.map(id => S.words[id]).filter(Boolean);
  const nCut = words.filter(w => w.cut).length;
  $("#selinfo").textContent = ids.length ? `${ids.length} word${ids.length === 1 ? "" : "s"} selected` : "Select words to cut, restore or fix captions";
  const ready = S.status.state !== "archived";
  $("#bcut").disabled = !ready || !words.length || nCut === words.length;
  $("#brestore").disabled = !ready || !nCut;
  $("#bedit").disabled = !ready || !words.length;
}

function showBanner(msg, error = false) {
  const b = $("#banner"); b.hidden = false; b.textContent = msg; b.className = "banner" + (error ? " error" : "");
}
function hideBanner() { $("#banner").hidden = true; }

// ---------------------------------------------------------------- selection
function wordEl(target) { return target.closest && target.closest(".w"); }

function selectRange(a, b) {
  sel = new Set();
  const [lo, hi] = a <= b ? [a, b] : [b, a];
  for (let i = lo; i <= hi; i++) sel.add(i);
}

function paintSelection() {
  document.querySelectorAll("#transcript .w").forEach(el => el.classList.toggle("sel", sel.has(+el.dataset.id)));
  updateSelbar();
}

const tbox = $("#transcript");
tbox.addEventListener("mousedown", e => {
  const el = wordEl(e.target); if (!el || e.target.tagName === "INPUT") return;
  e.preventDefault();
  const id = +el.dataset.id;
  if (e.shiftKey && anchor != null) selectRange(anchor, id);
  else { anchor = id; sel = new Set([id]); }
  dragging = true; dragMoved = false;
  paintSelection();
});
tbox.addEventListener("mouseover", e => {
  if (!dragging) return;
  const el = wordEl(e.target); if (!el) return;
  dragMoved = true;
  selectRange(anchor, +el.dataset.id);
  paintSelection();
});
document.addEventListener("mouseup", e => {
  if (!dragging) return;
  dragging = false;
  const el = wordEl(e.target);
  // Plain click on a kept word: jump the preview there.
  if (!dragMoved && !e.shiftKey && el) {
    const w = S.words[+el.dataset.id];
    if (w && w.t != null && !previewStale()) { video.currentTime = w.t + 0.01; }
  }
});
tbox.addEventListener("dblclick", e => { const el = wordEl(e.target); if (el) editCaption(); });

// ---------------------------------------------------------------- edits
async function mutate(path, body) {
  if (busy) return;
  busy = true;
  try {
    // Always POST with a JSON body (undo has no payload; without a body api() would send a GET).
    const res = await api(`/api/jobs/${encodeURIComponent(JOB)}${path}`, { json: body ?? {} });
    setState(res.state || res);
    return res;
  } catch (e) {
    showBanner(e.message, true);
  } finally { busy = false; }
}

function cutSel() {
  const ids = [...sel].filter(id => !S.words[id].cut);
  if (ids.length) mutate("/words", { cut: ids, label: `Cut ${ids.length} word(s)` });
}
function restoreSel() {
  const ids = [...sel].filter(id => S.words[id].cut);
  if (ids.length) mutate("/words", { restore: ids, label: `Restore ${ids.length} word(s)` });
}

function editCaption() {
  const ids = [...sel].sort((a, b) => a - b);
  if (!ids.length || S.status.state === "archived") return;
  const words = ids.map(id => S.words[id]);
  const first = tbox.querySelector(`.w[data-id="${ids[0]}"]`);
  if (!first) return;
  const current = words.map(w => w.display ?? w.text).join(" ");
  const input = document.createElement("input");
  input.value = current;
  input.style.width = Math.max(8, current.length + 2) + "ch";
  ids.slice(1).forEach(id => { const el = tbox.querySelector(`.w[data-id="${id}"]`); if (el) el.style.display = "none"; });
  first.replaceChildren(input);
  input.focus(); input.select();
  let done = false;
  const finish = save => {
    if (done) return; done = true;
    if (!save || input.value.trim() === current) { renderTranscript(); return; }
    const parts = input.value.trim().split(/\s+/);
    let display = {};
    if (ids.length === 1) display[ids[0]] = input.value.trim();
    else if (parts.length === ids.length) ids.forEach((id, i) => display[id] = parts[i]);
    else {
      showBanner(`Keep the same number of words (${ids.length}), or edit one word at a time.`, true);
      renderTranscript(); return;
    }
    mutate("/words", { display, label: "Edit caption" });
  };
  input.addEventListener("keydown", e => {
    e.stopPropagation();
    if (e.key === "Enter") finish(true);
    if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
}

$("#bcut").onclick = cutSel;
$("#brestore").onclick = restoreSel;
$("#bedit").onclick = editCaption;
$("#undo").onclick = async () => {
  const r = await mutate("/undo");
  if (r?.undone) log("note", `Undid: ${r.undone}`);
};
$("#rprev").onclick = () => mutate("/render", { quality: "preview" });
$("#rfinal").onclick = () => mutate("/render", { quality: "final" });
$("#hooksave").onclick = () => mutate("/hook", { text: $("#hook").value });
$("#hook").addEventListener("keydown", e => { if (e.key === "Enter") $("#hooksave").click(); });
$("#clips").addEventListener("change", e => {
  const c = e.target.dataset.clip;
  if (c) mutate(`/clips/${encodeURIComponent(c)}`, { frame: e.target.value });
});
$("#srt").onclick = () => { location.href = `/api/jobs/${encodeURIComponent(JOB)}/download/srt`; };
$("#cleanup").onclick = async () => {
  if (!confirm("Delete all videos for this job (proxies, previews, final)? The small edit files are kept. This can't be undone.")) return;
  try {
    const r = await api(`/api/jobs/${encodeURIComponent(JOB)}/cleanup`, { json: {} });
    log("note", `Freed ${r.freed_mb} MB.`); load();
  } catch (e) { showBanner(e.message, true); }
};
$("#del").onclick = async () => {
  if (!confirm("Delete this whole job, including its edit history? This can't be undone.")) return;
  try { await api(`/api/jobs/${encodeURIComponent(JOB)}`, { method: "DELETE" }); location.href = "/"; }
  catch (e) { showBanner(e.message, true); }
};

// ---------------------------------------------------------------- AI edit box
function log(kind, text) {
  const div = document.createElement("div");
  div.className = "msg " + kind; div.textContent = text;
  $("#log").appendChild(div); $("#log").scrollTop = 1e9;
}
async function sendPrompt() {
  const prompt = $("#prompt").value.trim();
  if (!prompt || busy) return;
  log("you", prompt);
  $("#prompt").value = "";
  $("#send").disabled = true; $("#send").textContent = "Thinking…";
  busy = true;
  try {
    const r = await api(`/api/jobs/${encodeURIComponent(JOB)}/ai`, { json: { prompt } });
    if (r.result.reply) log("ai", r.result.reply);
    r.result.notes.forEach(n => log("note", n));
    setState(r.state);
  } catch (e) {
    log("err", e.message);
  } finally {
    busy = false; $("#send").disabled = false; $("#send").textContent = "Apply";
  }
}
$("#send").onclick = sendPrompt;
$("#prompt").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendPrompt(); }
});

// ---------------------------------------------------------------- keyboard
document.addEventListener("keydown", e => {
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName);
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && !typing) { e.preventDefault(); $("#undo").click(); return; }
  if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key.toLowerCase();
  if (k === "x" || e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); cutSel(); }
  else if (k === "r") { e.preventDefault(); restoreSel(); }
  else if (k === "e" || e.key === "Enter") { e.preventDefault(); editCaption(); }
  else if (e.key === " ") { e.preventDefault(); video.paused ? video.play() : video.pause(); }
  else if (e.key === "Escape") { sel.clear(); paintSelection(); }
});

// ---------------------------------------------------------------- playhead highlight
let nowId = null;
function tick() {
  let id = null;
  if (kept.length && !previewStale()) {
    const t = video.currentTime;
    let lo = 0, hi = kept.length - 1, found = -1;
    while (lo <= hi) { const mid = (lo + hi) >> 1; if (kept[mid].t <= t) { found = mid; lo = mid + 1; } else hi = mid - 1; }
    if (found >= 0 && t <= kept[found].te + 0.15) id = kept[found].id;
  }
  if (id !== nowId) {
    tbox.querySelector(".w.now")?.classList.remove("now");
    if (id != null) {
      const el = tbox.querySelector(`.w[data-id="${id}"]`);
      el?.classList.add("now");
      if (el && !video.paused) {
        const r = el.getBoundingClientRect();
        if (r.top < 120 || r.bottom > innerHeight - 40) el.scrollIntoView({ block: "center", behavior: "smooth" });
      }
    }
    nowId = id;
  }
}
// Smooth updates while playing; timeupdate (~4/s) keeps it right when rAF is throttled
// (background tab or hidden pane).
function loop() { tick(); if (!video.paused) requestAnimationFrame(loop); }
video.addEventListener("play", () => requestAnimationFrame(loop));
video.addEventListener("timeupdate", tick);
video.addEventListener("seeked", tick);

load();
