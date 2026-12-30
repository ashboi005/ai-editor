// Home page: pick/upload files, list jobs.
let picked = []; // [{file, role, note}]

const ROLES = [["auto", "Auto"], ["talk", "Talking"], ["broll", "B-roll (no speech)"], ["still", "Screenshot"]];

function renderFiles() {
  const ol = $("#files");
  ol.innerHTML = picked.map((p, i) => `
    <li data-i="${i}" class="${mode}">
      <span class="num">${i + 1}</span>
      <span class="fname" title="${esc(p.file.name)}">${esc(p.file.name)}<small>${fmtSize(p.file.size)}</small></span>
      <select class="role">${ROLES.map(([v, l]) => `<option value="${v}" ${p.role === v ? "selected" : ""}>${l}</option>`).join("")}</select>
      <input class="note" placeholder="Note (optional)" value="${esc(p.note)}">
      <span class="btns">
        <button class="up" title="Move up" ${i === 0 ? "disabled" : ""}>↑</button>
        <button class="down" title="Move down" ${i === picked.length - 1 ? "disabled" : ""}>↓</button>
        <button class="rm" title="Remove">✕</button>
      </span>
    </li>`).join("");
  $("#go").disabled = picked.length === 0;
}

// ---------------------------------------------------------------- one video, clips from a long recording, or only captions
const MODES = {
  one: { drop: "Drop talking clips, screen recordings and screenshots here, or", go: "Upload & edit", accept: "video/*,image/*", api: "/api/jobs",
         hint: 'Talking clips are joined in the order listed. Role "auto" detects speech.' },
  clips: { drop: "Drop your long recording here, or", go: "Upload & find clips", accept: "video/*", api: "/api/sessions",
           hint: "A video with sound, even hours long. Several parts of one session are fine too." },
  captions: { drop: "Drop your finished video here, or", go: "Upload & add captions", accept: "video/*", api: "/api/captions",
              hint: "One video, any shape or length. Nothing is cut, and picture size and sound stay the same." },
};
let mode = "one", clips = null, caps = null, freeGb = Infinity;
function setMode(m) {
  mode = m;
  const on = m === "clips";
  document.querySelectorAll("[data-mode]").forEach(b => { b.classList.toggle("on", b.dataset.mode === m); b.setAttribute("aria-checked", b.dataset.mode === m); });
  const capOnly = m === "captions";
  $("#droptext").textContent = MODES[m].drop;
  $("#drophint").textContent = MODES[m].hint;
  $("#pick").accept = MODES[m].accept; $("#pick").multiple = !capOnly;
  $("#picsbox").hidden = m !== "one";
  $("#clipsform").hidden = !on; $("#usellmbox").hidden = m !== "one";
  $("#captionsform").hidden = !capOnly; $("#briefbox").hidden = capOnly;
  $("#go").textContent = MODES[m].go;
  if (capOnly && !caps) caps = captionsForm($("#captionsform"), { language: localStorage.capLang || "hinglish", look: prefs?.brief.look || { style: "highlight", color: "#FFE100", size: "m" } });
  clips = clips || clipsForm($("#clipsform"));
  if (prefs) brief = briefForm($("#brief"), prefs, brief ? brief.value() : prefs.brief, on);
  if (m !== "one") picked = picked.filter(p => !p.file.type.startsWith("image/"));
  if (capOnly) picked = picked.slice(-1);
  renderFiles();
}
document.querySelector(".modes").addEventListener("click", e => { const b = e.target.closest("[data-mode]"); if (b && b.dataset.mode !== mode) setMode(b.dataset.mode); });

function addFiles(list) {
  for (const f of list) {
    if (mode !== "one" && f.type.startsWith("image/")) continue;
    if (mode === "captions") picked = [];     // one finished video at a time
    const isImg = f.type.startsWith("image/");
    picked.push({ file: f, role: isImg ? "still" : "auto", note: "" });
  }
  renderFiles();
}

$("#files").addEventListener("click", e => {
  const li = e.target.closest("li"); if (!li) return;
  const i = +li.dataset.i;
  if (e.target.classList.contains("up") && i > 0) [picked[i - 1], picked[i]] = [picked[i], picked[i - 1]];
  else if (e.target.classList.contains("down") && i < picked.length - 1) [picked[i + 1], picked[i]] = [picked[i], picked[i + 1]];
  else if (e.target.classList.contains("rm")) picked.splice(i, 1);
  else return;
  renderFiles();
});
$("#files").addEventListener("change", e => {
  const li = e.target.closest("li"); if (!li) return;
  if (e.target.classList.contains("role")) picked[+li.dataset.i].role = e.target.value;
});
$("#files").addEventListener("input", e => {
  const li = e.target.closest("li"); if (!li) return;
  if (e.target.classList.contains("note")) picked[+li.dataset.i].note = e.target.value;
});

$("#pick").addEventListener("change", e => { addFiles(e.target.files); e.target.value = ""; });
const drop = $("#drop");
["dragenter", "dragover"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", e => addFiles(e.dataTransfer.files));

// Images and b-roll the AI may use where they fit. What's in the list above is shown in any case.
let pics = [];      // [{file, url}]
function renderPics() {
  $("#pics").innerHTML = pics.map((p, i) => `<figure title="${esc(p.file.name)}">${p.file.type.startsWith("video/") ? `<video src="${p.url}#t=0.5" muted preload="metadata"></video><i>▶</i>` : `<img src="${p.url}" alt="${esc(p.file.name)}">`}<button type="button" class="x" data-pic="${i}" aria-label="Remove ${esc(p.file.name)}">✕</button></figure>`).join("");
}
function addPics(list) {
  for (const f of list) if (/^(image|video)\//.test(f.type)) pics.push({ file: f, url: URL.createObjectURL(f) });
  renderPics();
}
$("#picspick").addEventListener("change", e => { addPics(e.target.files); e.target.value = ""; });
$("#pics").addEventListener("click", e => { const b = e.target.closest("[data-pic]"); if (b) { URL.revokeObjectURL(pics.splice(+b.dataset.pic, 1)[0].url); renderPics(); } });
["dragenter", "dragover"].forEach(ev => $("#picsbox").addEventListener(ev, e => { e.preventDefault(); $("#picsdrop").classList.add("over"); }));
["dragleave", "drop"].forEach(ev => $("#picsbox").addEventListener(ev, e => { e.preventDefault(); $("#picsdrop").classList.remove("over"); }));
$("#picsbox").addEventListener("drop", e => addPics(e.dataTransfer.files));

$("#go").addEventListener("click", () => {
  // The server keeps a temporary copy while saving, so a big recording briefly needs twice its size.
  const need = [...picked, ...(mode === "one" ? pics : [])].reduce((n, p) => n + p.file.size, 0) * 2.1 / 1e9;
  if (need > freeGb && !confirm(`This needs about ${need.toFixed(0)} GB for a moment and only ${freeGb} GB is free. Try anyway?`)) return;
  const fd = new FormData();
  picked.forEach(p => fd.append("files", p.file, p.file.name));
  if (mode === "one") pics.forEach(p => fd.append("files", p.file, p.file.name));
  if (mode === "clips") fd.append("meta", JSON.stringify({
    name: $("#name").value.trim(), request: { ...clips.value(), brief: brief ? brief.value() : {} } }));
  else if (mode === "captions") {
    const request = caps.value();
    localStorage.capLang = request.language;
    fd.append("meta", JSON.stringify({ name: $("#name").value.trim(), request }));
  } else fd.append("meta", JSON.stringify({
    name: $("#name").value.trim(),
    use_llm: $("#usellm").checked,
    brief: brief ? brief.value() : null,
    items: [...picked.map(p => ({ role: p.role === "auto" ? null : p.role, note: p.note.trim() })), ...pics.map(() => ({ role: "pool" }))],
  }));
  const xhr = new XMLHttpRequest();
  const prog = $("#prog"), bar = prog.querySelector("div"), label = prog.querySelector("span");
  prog.hidden = false; $("#go").disabled = true;
  xhr.upload.onprogress = e => {
    if (!e.lengthComputable) return;
    const pct = Math.round(e.loaded / e.total * 100);
    bar.style.width = pct + "%";
    label.textContent = pct < 100 ? `Uploading ${pct}% (${fmtSize(e.loaded)} of ${fmtSize(e.total)})` : "Starting…";
  };
  xhr.onload = () => {
    if (xhr.status === 200) {
      location.href = "/job/" + JSON.parse(xhr.responseText).id;
    } else {
      let msg = xhr.statusText;
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch { }
      label.textContent = "Upload failed: " + msg; $("#go").disabled = false;
    }
  };
  xhr.onerror = () => { label.textContent = "Upload failed (network)"; $("#go").disabled = false; };
  xhr.open("POST", MODES[mode].api);
  xhr.send(fd);
});

// ---------------------------------------------------------------- brief & presets
let prefs = null, brief = null;
function showPrefs(p) {
  prefs = p;
  const on = $("#preset").value;
  $("#preset").innerHTML = `<option value="">My default</option>` + Object.keys(p.presets).map(n => `<option>${esc(n)}</option>`).join("");
  $("#preset").value = on in p.presets ? on : "";
  $("#pdel").hidden = !$("#preset").value || p.built_in.includes($("#preset").value);
  $("#suggest").innerHTML = p.suggestions.map(s => `<div class="tip" data-sid="${esc(s.id)}"><span class="grow">💡 ${esc(s.text)}</span>
    <button data-yes>Yes</button><button data-no>No</button></div>`).join("");
}
$("#preset").addEventListener("change", () => {
  const n = $("#preset").value;
  brief.set({ ...(n ? prefs.presets[n] : prefs.brief), prompt: (n && prefs.presets[n].prompt) || brief.value().prompt });
  $("#pdel").hidden = !n || prefs.built_in.includes(n);
});
const prefsCall = async (path, o) => { try { showPrefs(await api(path, o)); return true; } catch (e) { alert(e.message); return false; } };
$("#psave").addEventListener("click", async () => {
  const name = (prompt("Name for this preset:", prefs.built_in.includes($("#preset").value) ? "" : $("#preset").value) || "").trim();
  if (name && await prefsCall("/api/prefs/preset", { json: { name, brief: brief.value() } })) { $("#preset").value = name; $("#pdel").hidden = false; }
});
$("#pdel").addEventListener("click", () => {
  const n = $("#preset").value;
  if (confirm(`Delete the preset "${n}"?`)) prefsCall("/api/prefs/preset?name=" + encodeURIComponent(n), { method: "DELETE" });
});
$("#pdefault").addEventListener("click", async () => {
  if (await prefsCall("/api/prefs/default", { json: { name: "default", brief: brief.value() } })) {
    $("#preset").value = ""; $("#pdel").hidden = true;
    $("#pdefault").textContent = "Saved ✓"; setTimeout(() => $("#pdefault").textContent = "Make default", 1500);
  }
});
$("#suggest").addEventListener("click", async e => {
  const id = e.target.closest("[data-sid]")?.dataset.sid;
  const yes = e.target.matches("[data-yes]");
  if (!id || !(yes || e.target.matches("[data-no]"))) return;
  if (await prefsCall("/api/prefs/suggestion", { json: { id, accept: yes } }) && yes && !$("#preset").value)
    brief.set({ ...prefs.brief, prompt: brief.value().prompt });
});
(async () => {
  try { showPrefs(await api("/api/prefs")); brief = briefForm($("#brief"), prefs, prefs.brief); }
  catch (e) { $("#brief").innerHTML = `<div class="warn">${esc(e.message)}</div>`; }
})();

let jobTimer = null;
async function loadJobs() {
  clearTimeout(jobTimer);
  let jobs = [];
  try { jobs = await api("/api/jobs"); } catch (e) { $("#jobs").innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  $("#jobs").innerHTML = jobs.length ? jobs.map(j => {
    const st = j.status.state;
    const sub = j.session != null ? `long recording · ${j.session} topic${j.session === 1 ? "" : "s"}` : j.captions && j.plan ? `${fmtTime(j.plan.duration)} · captions only` : j.plan ? `${fmtTime(j.plan.duration)} · ${j.clips} file${j.clips === 1 ? "" : "s"}` : (j.status.message || "");
    const working = st === "processing" || st === "rendering";
    return `<div class="jobrow"><a class="job" href="/job/${esc(j.id)}">
      <span><div class="jname">${esc(j.id)}</div><div class="jsub">${esc(sub)}</div></span>
      <span class="muted">${j.final ? "final ✓" : ""}</span>
      <span class="muted">${j.mb} MB</span>
      <span class="pill ${esc(st)}">${j.status.awaiting && st === "ready" ? "check the cut" : esc(st)}</span></a>
      <button class="danger" data-deljob="${esc(j.id)}" data-mb="${j.mb}" data-kind="${j.session != null ? "session" : j.final ? "final" : ""}" ${working ? "disabled" : ""}
        title="${working ? "It's being worked on right now" : "Delete this video and all its files"}" aria-label="Delete ${esc(j.id)}">Delete</button></div>`;
  }).join("") : `<div class="empty">No videos yet. Drop your first take above.</div>`;
  if (jobs.some(j => BUSY.has(j.status.state))) jobTimer = setTimeout(loadJobs, 3000);
}
$("#jobs").addEventListener("click", async e => {
  const b = e.target.closest("[data-deljob]"); if (!b) return;
  const { deljob: id, mb, kind } = b.dataset;
  const note = kind === "session" ? "\n\nClips you already made from it stay." : kind === "final" ? "\n\nThe finished video goes too, so download it first if you still need it." : "";
  if (!confirm(`Delete "${id}" and all its files (${mb} MB)? This can't be undone.${note}`)) return;
  clearTimeout(jobTimer); b.disabled = true; b.textContent = "Deleting…";
  try { await api(`/api/jobs/${encodeURIComponent(id)}`, { method: "DELETE" }); } catch (err) { alert(err.message); }
  loadJobs(); showDisk();
});

(async () => {
  const info = await showDisk();
  if (info) {
    freeGb = info.free_gb;
    const warn = [];
    if (!info.transcriber_ready) warn.push("No transcription key yet: add DEEPGRAM_API_KEY (or GROQ_API_KEY) to .env on the Predator.");
    if (!info.llm.length) warn.push("No LLM key: captions won't be cleaned and the AI edit box is off (add GROQ_API_KEY).");
    if (warn.length) { $("#keys").hidden = false; $("#keys").innerHTML = warn.map(esc).join("<br>"); }
  }
  loadJobs();
})();


// ---------------------------------------------------------------- music library
async function loadMusic() {
  try {
    const lib = await api("/api/music");
    $("#moodlist").innerHTML = lib.moods.map(m => `<option value="${esc(m)}">`).join("");
    $("#tracks").innerHTML = lib.tracks.length ? lib.tracks.map(t => `
      <div class="track" data-file="${esc(t.file)}">
        <span class="tname" title="${esc(t.file)}">${esc(t.title || t.file)}</span>
        <input class="tmood" list="moodlist" value="${esc(t.mood)}" title="Mood">
        <select class="tenergy" title="Energy">${["low", "medium", "high"].map(e =>
          `<option ${e === t.energy ? "selected" : ""}>${e}</option>`).join("")}</select>
        <span class="muted small">${Math.round(t.bpm)} bpm · ${fmtTime(t.duration)}</span>
        <audio controls preload="none" src="/music/${t.file.split("/").map(encodeURIComponent).join("/")}"></audio>
      </div>`).join("") : '<div class="muted">No tracks yet.</div>';
  } catch (e) { $("#tracks").textContent = e.message; }
}
$("#tracks").addEventListener("change", async e => {
  const row = e.target.closest(".track"); if (!row) return;
  const body = e.target.classList.contains("tmood") ? { mood: e.target.value } : { energy: e.target.value };
  try { await api(`/api/music/track?file=${encodeURIComponent(row.dataset.file)}`, { json: body }); loadMusic(); }
  catch (err) { alert(err.message); }
});
$("#mupload").addEventListener("change", async e => {
  const fd = new FormData();
  [...e.target.files].forEach(f => fd.append("files", f));
  $("#tracks").innerHTML = '<div class="muted">Uploading and measuring…</div>';
  const r = await fetch("/api/music/upload", { method: "POST", body: fd });
  if (!r.ok) alert((await r.json()).detail || r.statusText);
  e.target.value = ""; loadMusic();
});
loadMusic();
