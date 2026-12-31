// Making a new video, one step at a time: what you have, how to edit it, your own pictures, and what the AI should know.
const TYPES = {
  one: { title: "Clips of me talking", head: "Your clips", drop: "Choose your clips", go: "Upload and edit", accept: "video/*,image/*", api: "/api/jobs",
         hint: "Talking clips are joined in this order. Screenshots and screen recordings can go in here too.", steps: ["files", "edit", "visuals", "pool", "final"] },
  clips: { title: "A long recording", head: "Your recording", drop: "Choose the recording", go: "Upload and find clips", accept: "video/*", api: "/api/sessions",
           hint: "A video with sound, even hours long. Several parts of one session are fine too.", steps: ["files", "topics", "edit", "visuals", "final"] },
  captions: { title: "A finished video", head: "Your video", drop: "Choose your video", go: "Upload and add captions", accept: "video/*", api: "/api/captions",
              hint: "One video, any shape or length. Picture size and sound stay the same.", steps: ["files", "caplook", "final"] },
};
const STEP_NAMES = { files: "Files", topics: "Topics", edit: "Cut and captions", visuals: "Pictures and music", pool: "Your images", caplook: "Language and style", final: "Start" };
const ROLES = [["auto", "Find out"], ["talk", "Talking"], ["broll", "B-roll, no speech"], ["still", "Screenshot"]];
const PARTS = Object.fromEntries([...document.querySelectorAll("#wiz [data-p]")].map(el => [el.dataset.p, el]));

const New = (() => {
  let mode = null, at = 0, picked = [], pics = [], prefs = null, brief = null, clips = null, caps = null, uploading = false;
  const steps = () => TYPES[mode].steps;

  // ---------------------------------------------------------------- moving through the steps
  function start(m) {
    mode = m;
    const t = TYPES[m];
    $("#types").hidden = !!m; $("#wiz").hidden = !m;
    if (!m) return;
    $("#wiztitle").textContent = t.title; $("#fileshead").textContent = t.head; $("#droptext").textContent = t.drop; $("#drophint").textContent = t.hint;
    $("#pick").accept = t.accept; $("#pick").multiple = m !== "captions";
    const cap = m === "captions";
    PARTS.prompt.hidden = $("#saves").hidden = cap; $("#capnote").hidden = !cap; $("#usellmbox").hidden = m !== "one"; $("#skip").hidden = cap;
    $("#finalhead").textContent = cap ? "Names to get right" : "Anything the AI should know?";
    $("#finallead").textContent = cap ? "Optional. Names and words the captions should spell correctly." : "Optional. Say it in your own words: what to focus on, what to skip, the mood.";
    $("#go").textContent = t.go;
    if (m !== "one") picked = picked.filter(p => !p.file.type.startsWith("image/"));
    if (cap) picked = picked.slice(-1);
    clips = clips || clipsForm($("#clipsform"));
    if (cap && !caps) caps = captionsForm($("#captionsform"), { language: localStorage.capLang || "hinglish", look: prefs?.brief.look || { style: "highlight", color: "#FFE100", size: "m" } }, $("#capnote"));
    if (prefs) brief = briefForm(null, prefs, brief ? brief.value() : prefs.brief, m === "clips", PARTS);
    files(); show(0);
  }
  function show(n) {
    at = Math.max(0, Math.min(n, steps().length - 1));
    if (at && !picked.length) at = 0;
    const key = steps()[at], back = at < (show.was ?? 0); show.was = at;
    document.querySelectorAll("#wiz [data-step]").forEach(s => {
      const on = s.dataset.step === key;
      if (on && s.hidden) { s.classList.remove("in", "inback"); void s.offsetWidth; s.classList.add(back ? "inback" : "in"); }
      s.hidden = !on;
    });
    if (key === "final") summary();
    foot(); scrollTo({ top: 0 });
  }
  function foot() {
    const last = at === steps().length - 1, any = picked.length > 0;
    $("#steps").innerHTML = steps().map((s, i) => `<li class="${i < at ? "done" : ""}"><button type="button" data-go="${i}" ${i === at ? 'aria-current="step"' : ""} ${i && !any || uploading ? "disabled" : ""}><i>${i < at ? icon("check") : i + 1}</i><span>${STEP_NAMES[s]}</span></button></li>`).join("");
    $("#prev").hidden = !at; $("#prev").disabled = uploading;
    $("#next").hidden = last; $("#next").disabled = !any;
    $("#next").textContent = steps()[at] === "pool" && !pics.length ? "Skip" : "Next";
    $("#skip").hidden = at !== 0 || mode === "captions"; $("#skip").disabled = !any;
    $("#go").hidden = !last; $("#go").disabled = !any || uploading;
  }
  $("#types").addEventListener("click", e => { const b = e.target.closest("[data-mode]"); if (b) start(b.dataset.mode); });
  $("#wizback").onclick = () => { if (!uploading) start(null); };
  $("#steps").addEventListener("click", e => { const b = e.target.closest("[data-go]"); if (b) show(+b.dataset.go); });
  $("#prev").onclick = () => show(at - 1);
  $("#next").onclick = () => show(at + 1);
  // Everything as usual: only what can't be remembered is still asked (topics, or your images), then the end.
  $("#skip").onclick = () => show(mode === "clips" ? 1 : steps().indexOf("final"));

  const named = (list, v) => list.find(x => x[0] === String(v))?.[1] || String(v);
  function summary() {
    const rows = [], add = (step, what, text) => rows.push(`<div><dt>${esc(what)}</dt><dd>${esc(text)}</dd><button type="button" class="quiet" data-edit="${step}" aria-label="Change ${esc(what)}">Change</button></div>`);
    add("files", mode === "one" ? "Clips" : "Video", picked.length === 1 ? picked[0].file.name : `${picked.length} files, ${fmtSize(picked.reduce((n, p) => n + p.file.size, 0))}`);
    if (mode === "captions") { const c = caps.value(); add("caplook", "Captions", `${CAPTION_LANGS.find(l => l[0] === c.language)[1]}, ${named(CAPTION_LOOKS, c.look.style)}`); }
    else if (brief) {
      const b = brief.value(), c = clips.value(), topics = c.wants.filter(w => w.topic).length;
      if (mode === "clips") add("topics", "Clips", `${c.count || "As many as fit"}${topics ? `, ${topics} topic${topics === 1 ? "" : "s"} named` : ""}`);
      else add("edit", "Length", b.length === "target" ? named(LENGTHS, b.target_s) === String(b.target_s) ? `About ${b.target_s} seconds` : named(LENGTHS, b.target_s) : named(LENGTHS, b.length));
      add("edit", "Pauses", named(PACES, b.pace));
      add("edit", "Captions", `${named(CAPTION_LOOKS, b.look.style)}, ${named(SIZES, b.look.size).toLowerCase()}`);
      add("visuals", "On screen", `Images: ${b.images}, zooms: ${b.zooms}`);
      add("visuals", "Music", b.music === "auto" ? "AI picks a song" : b.music === "off" ? "None" : prefs.tracks.find(t => t.file === b.music)?.title || b.music);
      if (mode === "one") add("pool", "Your images", pics.length ? `${pics.length} added` : "None");
    }
    $("#summary").innerHTML = rows.join("");
  }
  $("#summary").addEventListener("click", e => { const b = e.target.closest("[data-edit]"); if (b) show(steps().indexOf(b.dataset.edit)); });

  // ---------------------------------------------------------------- files
  function files() {
    $("#files").innerHTML = picked.map((p, i) => `
      <li data-i="${i}">
        ${picked.length > 1 ? `<span class="num">${i + 1}</span>` : ""}
        <span class="fname" title="${esc(p.file.name)}">${esc(p.file.name)}<small>${fmtSize(p.file.size)}</small></span>
        ${mode === "one" ? `<select class="role" aria-label="What it is">${opts(ROLES, p.role)}</select><input class="note" placeholder="Note for the AI (optional)" value="${esc(p.note)}">` : ""}
        <span class="btns">${picked.length > 1 ? `<button type="button" class="iconbtn" data-move="-1" title="Move up" aria-label="Move up" ${i ? "" : "disabled"}>${icon("back")}</button>
          <button type="button" class="iconbtn" data-move="1" title="Move down" aria-label="Move down" ${i === picked.length - 1 ? "disabled" : ""}>${icon("next")}</button>` : ""}
          <button type="button" class="iconbtn" data-rm title="Remove" aria-label="Remove">${icon("x")}</button></span>
      </li>`).join("");
    $("#drop").classList.toggle("small", picked.length > 0);
    foot();
  }
  function add(list) {
    for (const f of list) {
      const img = f.type.startsWith("image/");
      if (mode !== "one" && img) continue;
      if (mode === "captions") picked = [];      // one finished video at a time
      picked.push({ file: f, role: img ? "still" : "auto", note: "" });
    }
    files();
  }
  $("#files").addEventListener("click", e => {
    const i = +e.target.closest("li")?.dataset.i, m = e.target.closest("[data-move]");
    if (m) { const j = i + +m.dataset.move;[picked[i], picked[j]] = [picked[j], picked[i]]; }
    else if (e.target.closest("[data-rm]")) picked.splice(i, 1);
    else return;
    files();
  });
  $("#files").addEventListener("input", e => {
    const p = picked[+e.target.closest("li")?.dataset.i]; if (!p) return;
    if (e.target.classList.contains("role")) p.role = e.target.value;
    if (e.target.classList.contains("note")) p.note = e.target.value;
  });
  function dropzone(el, take) {
    ["dragenter", "dragover"].forEach(ev => el.addEventListener(ev, e => { e.preventDefault(); el.classList.add("over"); }));
    ["dragleave", "drop"].forEach(ev => el.addEventListener(ev, e => { e.preventDefault(); el.classList.remove("over"); }));
    el.addEventListener("drop", e => take(e.dataTransfer.files));
  }
  $("#pick").addEventListener("change", e => { add(e.target.files); e.target.value = ""; });
  dropzone($("#drop"), add);

  // Images and b-roll the AI may use where they fit. What's in the list above is shown in any case.
  function drawPics() {
    $("#pics").innerHTML = pics.map((p, i) => `<figure title="${esc(p.file.name)}">${p.file.type.startsWith("video/") ? `<video src="${p.url}#t=0.5" muted preload="metadata"></video><i>${icon("play")}</i>` : `<img src="${p.url}" alt="${esc(p.file.name)}">`}<button type="button" class="x" data-pic="${i}" aria-label="Remove ${esc(p.file.name)}">${icon("x")}</button></figure>`).join("");
    $("#picsdrop").classList.toggle("small", pics.length > 0);
    foot();
  }
  function addPics(list) {
    for (const f of list) if (/^(image|video)\//.test(f.type)) pics.push({ file: f, url: URL.createObjectURL(f) });
    drawPics();
  }
  $("#picspick").addEventListener("change", e => { addPics(e.target.files); e.target.value = ""; });
  $("#pics").addEventListener("click", e => { const b = e.target.closest("[data-pic]"); if (b) { URL.revokeObjectURL(pics.splice(+b.dataset.pic, 1)[0].url); drawPics(); } });
  dropzone($("#picsdrop"), addPics);

  // ---------------------------------------------------------------- sending it off
  $("#go").onclick = async () => {
    // The server keeps a temporary copy while saving, so a big recording briefly needs twice its size.
    const need = [...picked, ...(mode === "one" ? pics : [])].reduce((n, p) => n + p.file.size, 0) * 2.1 / 1e9;
    if (need > App.freeGb && !await ask(`This needs about ${need.toFixed(0)} GB for a moment, and only ${App.freeGb} GB is free.`, { title: "Not much space left", ok: "Try anyway" })) return;
    const fd = new FormData(), name = $("#name").value.trim();
    picked.forEach(p => fd.append("files", p.file, p.file.name));
    if (mode === "one") pics.forEach(p => fd.append("files", p.file, p.file.name));
    if (mode === "clips") fd.append("meta", JSON.stringify({ name, request: { ...clips.value(), brief: brief ? brief.value() : {} } }));
    else if (mode === "captions") {
      const request = caps.value();
      localStorage.capLang = request.language;
      fd.append("meta", JSON.stringify({ name, request }));
    } else fd.append("meta", JSON.stringify({
      name, use_llm: $("#usellm").checked, brief: brief ? brief.value() : null,
      items: [...picked.map(p => ({ role: p.role === "auto" ? null : p.role, note: p.note.trim() })), ...pics.map(() => ({ role: "pool" }))],
    }));
    const xhr = new XMLHttpRequest(), prog = $("#prog"), bar = prog.querySelector("div"), label = prog.querySelector("span");
    const failed = msg => { label.textContent = "Upload failed: " + msg; prog.classList.add("bad"); uploading = false; foot(); };
    prog.hidden = false; prog.classList.remove("bad"); bar.style.width = 0; label.textContent = "Starting the upload"; uploading = true; foot();
    xhr.upload.onprogress = e => {
      if (!e.lengthComputable) return;
      const pct = Math.round(e.loaded / e.total * 100);
      bar.style.width = pct + "%";
      label.textContent = pct < 100 ? `${pct}% uploaded, ${fmtSize(e.loaded)} of ${fmtSize(e.total)}. Keep this page open.` : "Uploaded. Getting it ready…";
    };
    xhr.onload = () => {
      if (xhr.status === 200) { uploading = false; location.href = "/job/" + JSON.parse(xhr.responseText).id; return; }
      let msg = xhr.statusText;
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch { }
      failed(msg);
    };
    xhr.onerror = () => failed("the connection broke. Press the button to try again.");
    xhr.open("POST", TYPES[mode].api);
    xhr.send(fd);
  };
  addEventListener("beforeunload", e => { if (uploading) e.preventDefault(); });

  // ---------------------------------------------------------------- presets and suggestions
  function showPrefs(p) {
    prefs = p;
    const on = $("#preset").value;
    $("#preset").innerHTML = `<option value="">My usual choices</option>` + Object.keys(p.presets).map(n => `<option>${esc(n)}</option>`).join("");
    $("#preset").value = on in p.presets ? on : "";
    $("#pdel").hidden = !$("#preset").value || p.built_in.includes($("#preset").value);
    $("#suggest").innerHTML = p.suggestions.map(s => `<div class="tip" data-sid="${esc(s.id)}"><span class="grow">${esc(s.text)}</span>
      <button data-yes>Yes</button><button data-no class="quiet">No</button></div>`).join("");
  }
  const call = async (path, o) => { try { showPrefs(await api(path, o)); return true; } catch (e) { tell(e.message); return false; } };
  $("#preset").addEventListener("change", () => {
    const n = $("#preset").value;
    brief.set({ ...(n ? prefs.presets[n] : prefs.brief), prompt: (n && prefs.presets[n].prompt) || brief.value().prompt });
    $("#pdel").hidden = !n || prefs.built_in.includes(n);
  });
  $("#psave").onclick = async () => {
    const name = ((await ask("You can start from it next time, under Cut and captions.", { title: "Name this preset", ok: "Save", input: prefs.built_in.includes($("#preset").value) ? "" : $("#preset").value })) || "").trim();
    if (name && await call("/api/prefs/preset", { json: { name, brief: brief.value() } })) { $("#preset").value = name; $("#pdel").hidden = false; done($("#psave"), "Saved"); }
  };
  $("#pdel").onclick = async () => {
    const n = $("#preset").value;
    if (await ask(`Delete the preset "${n}"?`, { ok: "Delete", danger: true })) call("/api/prefs/preset?name=" + encodeURIComponent(n), { method: "DELETE" });
  };
  const done = (b, text) => { const was = b.textContent; b.textContent = text; setTimeout(() => { b.textContent = was; }, 1500); };
  $("#pdefault").onclick = async () => {
    if (await call("/api/prefs/default", { json: { name: "default", brief: brief.value() } })) { $("#preset").value = ""; $("#pdel").hidden = true; done($("#pdefault"), "Saved"); }
  };
  $("#suggest").addEventListener("click", async e => {
    const id = e.target.closest("[data-sid]")?.dataset.sid, yes = e.target.matches("[data-yes]");
    if (!id || !(yes || e.target.matches("[data-no]"))) return;
    if (await call("/api/prefs/suggestion", { json: { id, accept: yes } }) && yes && brief && !$("#preset").value) brief.set({ ...prefs.brief, prompt: brief.value().prompt });
  });
  (async () => {
    try { showPrefs(await api("/api/prefs")); if (mode) brief = briefForm(null, prefs, prefs.brief, mode === "clips", PARTS); }
    catch (e) { PARTS.cut.innerHTML = `<div class="warn">${esc(e.message)}</div>`; }
  })();

  return { start, get mode() { return mode; } };
})();
