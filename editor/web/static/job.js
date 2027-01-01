// Editor page: preview player, transcript editing, AI edit box, renders.
const JOB = decodeURIComponent(location.pathname.split("/").pop());
const video = $("#video");
let S = null;               // latest state from the server
let sel = new Set();        // selected word ids
let anchor = null;          // selection anchor id
let dragging = false, dragMoved = false;
let pollTimer = null;
// In timeline mode the page plays the edit itself: changes render no preview, answers carry the tracks.
const jobUrl = (path = "") => `/api/jobs/${encodeURIComponent(JOB)}${path}${TL.on ? "?live=1" : ""}`;
let kept = [];              // kept words sorted by output time (for the playhead highlight)
let busy = false;           // a request is in flight
let polling = false;        // this redraw is only the regular refresh, not something the user did
let bannerUntil = 0;        // the refresh leaves the message up until then
let editing = false;        // a caption is being typed in the transcript

// The refresh while a video is processed must not take away a box you type in or a list you have open:
// it leaves everything alone that didn't change.
function fill(box, html) {
  if (polling && box.filled === html) return;
  box.filled = html;
  box.innerHTML = html;
}

const STAGES = [["ingest", "Preparing files"], ["transcribe", "Transcribing"], ["clean", "Removing fillers & retakes"],
                ["direct", "AI chooses what stays"], ["polish", "Cleaning captions (AI)"], ["plan", "Planning layouts & music"],
                ["assets", "Finding images"], ["render", "Rendering preview"], ["review", "AI review"]];
const ZOOM_NAMES = { smooth: "smooth", cut: "instant", impact: "impact", slow_in: "slow in", slow_out: "slow out" };
const LAYOUT_NAMES = { cutaway: "full-screen media", split: "split", bubble: "face bubble", face: "zoom" };


// ---------------------------------------------------------------- tabs
// Each tab has its own tools. The words stay next to the ones you choose words for.
const HINTS = { captions: "Select words to change them", media: "Select the words an image belongs to", framing: "Select words to zoom in on" };
function etab(name) {
  $("#work").dataset.now = name;
  document.querySelectorAll("[data-etab]").forEach(b => b.setAttribute("aria-selected", b.dataset.etab === name));
  document.querySelectorAll("[data-epane]").forEach(p => { p.hidden = p.dataset.epane !== name; });
  try { sessionStorage.setItem("etab", name); } catch { /* private window */ }
  if (S) updateSelbar();
}
document.querySelector(".tabbar").addEventListener("click", e => { const b = e.target.closest("[data-etab]"); if (b) etab(b.dataset.etab); });

// ---------------------------------------------------------------- loading & polling
async function load() {
  clearTimeout(pollTimer);
  try {
    const s = await api(jobUrl());
    polling = true;
    try { setState(s); } finally { polling = false; }
  } catch (e) {
    showBanner(e.message, true);
    pollTimer = setTimeout(load, 4000);
  }
}

function setState(s) {
  S = s;
  clearTimeout(pollTimer);
  render();
  if (S.captions && TL.on) TL.show(false, true);     // nothing to cut there
  TL.update();
  if (BUSY.has(s.status.state) || s.pool?.looking) pollTimer = setTimeout(load, 1500);
}

function previewStale() {
  return S.plan && S.preview && S.preview.version != null && S.preview.version !== S.plan.version && S.preview.stale !== false;
}
// When a word is said in what the page plays: after edits that's still the older preview.
const at = w => !TL.on && previewStale() ? w.pt : w.t;
const atEnd = w => !TL.on && previewStale() ? w.pte : w.te;
function editTime(t) {              // moment of the preview -> the same moment of the edit as it is now
  if (TL.on || !previewStale()) return t;
  const w = kept.filter(w => w.t != null && w.pt <= t + 0.05).pop();
  return w ? w.t + Math.min(Math.max(0, t - w.pt), w.te - w.t) : t;
}

// ---------------------------------------------------------------- captions-only videos
// The page is the same editor with everything hidden that would change the video itself.
const CAP_STAGES = [["ingest", "Preparing your video"], ["transcribe", "Transcribing"], ["polish", "Correcting the captions (AI)"], ["render", "Adding the captions"], ["final", "Full-quality video"]];
let capSetup = false, capShown = "";
function setupCaptions() {
  if (!S.captions || capSetup) return;
  capSetup = true;
  document.body.classList.add("caponly");
  etab("captions");
  $("#bcut").textContent = "Hide"; $("#brestore").textContent = "Show"; $("#bcut").title = "No caption for these words (X)"; $("#brestore").title = "Show their caption again (R)";
  $("#aihint").textContent = "It can change the captions: wording, spelling, style and position.";
  $("#prompt").placeholder = 'e.g. "Kojima is spelled wrong everywhere" · "captions thode upar karo" · "white, one word at a time"';
}
function renderCaptions() {
  if (!S.captions) return;
  const st = S.status.state, clip = S.clips?.[0];
  if (clip?.w) { $(".player").style.setProperty("--ar", clip.w / clip.h); $(".editor").classList.toggle("wide", clip.w > clip.h); }
  const now = S.plan?.language || S.captions.language, key = now + "|" + S.captions.prompt;
  if (key !== capShown) { capShown = key; $("#caplang").value = now; $("#capnote").value = S.captions.prompt; }
  $("#capagain").disabled = $("#caplang").disabled = BUSY.has(st) || st === "archived" || !S.clips;
  if (S.status.failed && st === "ready") showBanner(S.status.failed, true);
  else if (S.stats?.note && st === "ready") showBanner(S.stats.note);
  if (S.plan) $("#meta").textContent = [fmtTime(S.plan.duration), CAPTION_LANGS.find(l => l[0] === now)?.[1] + " captions", S.stats?.transcriber, S.stats?.llm !== "none" && S.stats?.llm].filter(Boolean).join(" · ");
}
async function captionsAgain(confirmed) {
  if (confirmed !== true && S.history && !await ask("Your own caption changes are replaced. Undo brings them back.", { title: "Make all captions again?", ok: "Make them again" })) return;
  mutate("/captions", { language: $("#caplang").value, prompt: $("#capnote").value.trim() });
}

// ---------------------------------------------------------------- rendering
function render() {
  setupCaptions();
  const st = S.status.state;
  const pill = $("#pill");
  document.title = `${S.title}, ${S.captions ? "captions" : "edit"}`;
  $("#title").textContent = S.title;
  pill.className = "pill " + st;
  pill.textContent = BUSY.has(st) ? (S.status.message || st) : st === "error" ? "Failed" : st === "archived" ? "Files deleted" : "";

  // Banner
  if (st === "error") showBanner(S.status.message || "Something failed", true);
  else if (st === "archived") showBanner("Media deleted after upload. The edit history is kept, but this job can't be rendered again.");
  else if (Date.now() > bannerUntil) hideBanner();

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
  // Edits are saved at once but rendered only when asked, so you can make as many as you like.
  const stale = previewStale() && st !== "archived";
  $("#vstate").textContent = !stale ? "" : BUSY.has(st) ? "Updating preview…" : "Before your changes";
  $("#pending").hidden = !stale || BUSY.has(st);
  $("#work").classList.toggle("nowords", !S.words);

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
    dl.innerHTML = icon("down") + (fresh ? " Download" : " Older version"); dl.title = fresh ? `The finished video, ${S.final.mb} MB` : "The last finished video. It doesn't have your latest changes.";
    dl.className = fresh ? "button primary" : "button";
    $("#rfinal").className = fresh ? "" : "primary";
  } else dl.hidden = true;

  // Hook (don't clobber while typing)
  if (document.activeElement !== $("#hook")) $("#hook").value = S.plan?.hook_text || "";
  ["#title", "#hook", "#hooksave", "#prompt", "#send", "#cleanup", "#srt"].forEach(id => $(id).disabled = !ready);
  $("#srt").disabled = !ready;

  renderLook();
  renderCheck();
  renderClips();
  renderPeople();
  renderSegments();
  renderPool();
  renderOverlays();
  renderMusic();
  renderSounds();
  renderReview();
  renderChat();
  $("#bexport").disabled = !ready || BUSY.has(st);
  // After a failure the clips and transcript are often fine: the edit can simply run again.
  const retry = st === "error" && !!S.clips;
  $("#bredo").disabled = !(ready || retry) || BUSY.has(st);
  $("#bredo").textContent = retry && !S.plan ? "Try again" : "Redo the whole edit";
  if (S.status.parent) { $("#parent").hidden = false; $("#parent").href = "/job/" + encodeURIComponent(S.status.parent); $("#parent").textContent = "From a recording"; }
  $("#dlexport").hidden = !S.export;
  if (S.export) { $("#dlexport").href = `/api/jobs/${encodeURIComponent(JOB)}/download/export`; $("#dlexport").textContent = `Download the export (${S.export.mb} MB)`; }
  renderCaptions();
  $("#bredo").hidden = !!S.captions && !retry;
  renderTranscript();
}

let lookShown = "";
function renderLook() {
  const key = JSON.stringify([S.plan?.look, S.plan?.pace, S.plan?.hook_options, S.plan?.language, !!FONTS]);
  if (!S.plan || key === lookShown) return;   // don't rebuild under the user's cursor
  lookShown = key;
  drawLook($("#look"), S.plan.look, !!S.captions, S.plan.language === "hindi");
  if (!S.captions) $("#pacebox").innerHTML = seg("pace", PACES, S.plan.pace);
  $("#hooks").innerHTML = (S.plan.hook_options || []).map(h => `<button data-hook="${esc(h)}">${esc(h)}</button>`).join("");
}

function renderCheck() {
  const on = S.status.awaiting === "cut" && !!S.plan;
  $("#checkcut").hidden = !on;
  $("#bfinish").disabled = BUSY.has(S.status.state);
  const d = S.stats?.director;
  if (on) $("#cutinfo").textContent = d ? `${fmtTime(d.seconds_before)} → ${fmtTime(S.plan.duration)}. ${d.summary}` : `${fmtTime(S.plan.duration)} long.`;
}

function renderClips(again) {
  if (again) fill($("#clips"), "");
  if (!S.clips) { fill($("#clips"), '<div class="muted">Processing…</div>'); return; }
  fill($("#clips"), S.clips.filter(c => !c.pool).map(c => {
    const frame = c.role === "still" ? "" : `
      <select data-clip="${esc(c.id)}" title="How this clip fits the vertical frame">
        <option value="fill" ${c.frame === "fill" ? "selected" : ""}>Fill (crop)</option>
        <option value="fitblur" ${c.frame === "fitblur" ? "selected" : ""}>Fit + blur</option>
        ${c.role === "talk" && S.people ? `<option value="speaker" ${c.frame === "speaker" ? "selected" : ""}>Follow who's talking</option>` : ""}
      </select>`;
    const how = S.framing?.[c.id], even = c.role !== "talk" || !S.framing ? "" : `<label class="csub reframe">Size of you in it ${reframeSelect(c.id, how?.kind)}
      ${how?.soft ? `<span>Up to ${how.closest.toFixed(1)}× closer, so parts can look a bit soft.</span>` : ""}</label>`;
    const roleName = { talk: "talking", broll: "b-roll", still: "screenshot" }[c.role] || c.role;
    return `<div class="clip">
      <span class="cname" title="${esc(c.name)}"><span class="badge">${esc(c.id)}</span>${esc(c.name)}</span>${frame}
      <span class="csub">${roleName} · ${c.landscape ? "landscape" : "portrait"}${c.role === "still" ? "" : " · " + fmtTime(c.duration)}${c.note ? " · " + esc(c.note) : ""}${c.sync_to ? ` · in sync with ${esc(c.sync_to)} (${c.sync_offset > 0 ? "+" : ""}${c.sync_offset}s)` : ""}</span>${even}
    </div>`;
  }).join("") + (S.framing && S.clips.filter(c => c.role === "talk").length > 1 ? `<label class="clip reframe"><span>All of them at once</span>${reframeSelect("", "pick")}</label>` : ""));
}
// One framing for a whole clip: the face stays equally big and in one place.
const REFRAMES = [["off", "As recorded"], ["even", "Even, least zoom"], ["body", "Even, down to the lap"], ["waist", "Even, from the waist up"], ["head", "Even, head and shoulders"], ["frame", "Like the picture on screen now"], ["box", "Draw the frame…"]];
const reframeSelect = (clip, now) => `<select data-reframe="${esc(clip)}" title="For when the camera or your chair moved between takes. Crops the clip so that you stay equally big and in the same place. It only changes in pauses.">
  ${now === "pick" ? '<option value="" selected>Choose…</option>' : ""}${opts(REFRAMES.map(([v, l]) => [v, v === now && ["frame", "box"].includes(v) ? "Even, as you chose" : l]), now || "off")}</select>`;
$("#clips").addEventListener("change", async e => {
  const clip = e.target.dataset.reframe, kind = e.target.value;
  if (clip == null || !kind) return;
  e.stopPropagation();
  if (kind === "box") { renderClips(true); TL.drawFraming(clip); return; }
  e.target.disabled = true;
  const r = await mutate("/framing", { kind, clip, at: TL.on ? TL.t : video.currentTime });
  if (!r) renderClips(true);
});

// ---------------------------------------------------------------- people
const PEOPLE_COLORS = ["#ffd400", "#5db0ff", "#ff8a5c", "#7ddc8a", "#d99bff", "#ff7fae", "#6fe0d8", "#c9b37a"];
const personColor = id => PEOPLE_COLORS[Math.max(0, (S.people?.list || []).findIndex(p => p.id === id)) % PEOPLE_COLORS.length];
const personName = id => id === "all" ? "everyone" : (S.people?.list || []).find(p => p.id === id)?.name || id;
let peopleShown = "";
function renderPeople() {
  const box = $("#people"), talk = (S.clips || []).filter(c => c.role === "talk"), ready = !!S.plan && S.status.state !== "archived" && !["processing", "queued"].includes(S.status.state);
  const follows = talk.some(c => c.frame === "speaker"), cuts = (S.segments || []).filter(s => s.auto && s.show).length;
  const key = JSON.stringify([S.people, talk.map(c => c.frame), ready, cuts]);
  if (key === peopleShown || box.contains(document.activeElement) && document.activeElement.tagName === "INPUT" && document.activeElement.type !== "checkbox") return;
  peopleShown = key;
  if (!S.people) {
    box.innerHTML = `<p class="muted" style="margin:0 0 8px">For calls and podcasts: finds out who is talking, and crops the picture to them.</p>
      <button data-findpeople ${ready ? "" : "disabled"}>Find people</button>`;
    return;
  }
  const lost = S.people.list.some(p => p.words && !p.placed);
  box.innerHTML = `
    <label class="chk"><input type="checkbox" data-follow ${follows ? "checked" : ""} ${ready ? "" : "disabled"}> Crop to whoever is talking</label>
    ${follows ? `<div class="row wrap" style="margin:6px 0" title="Now and then the picture cuts to someone laughing or reacting, or to the whole call. Pressing again replaces only these cuts."><span class="grow">Cut to reactions <span class="muted small" data-cuts>${cuts ? `${cuts} now` : ""}</span></span>
      ${[["none", "Off"], ["some", "Some"], ["lots", "Lots"]].map(([v, l]) => `<button class="small" data-camera="${v}" ${ready && (cuts || v !== "none") ? "" : "disabled"}>${l}</button>`).join("")}</div>` : ""}
    ${lost ? '<p class="muted small" style="margin:6px 0">Press the frame button to mark where someone is in the picture, so it can crop to them.</p>' : ""}
    ${S.people.list.map(p => `<div class="person" data-person="${esc(p.id)}" style="--pc:${personColor(p.id)}">
      ${p.picture ? `<img src="${esc(p.picture)}" alt="">` : `<span class="nopic">${icon("music")}</span>`}
      <input value="${p.named ? esc(p.name) : ""}" placeholder="${esc(p.name)}: who is it?" maxlength="40" aria-label="Name" title="Give two people the same name to make them one" ${ready ? "" : "disabled"}>
      ${p.words ? `<a href="#" data-firstword title="Jump to the first thing they say">${p.words} word${p.words === 1 ? "" : "s"}</a>` : '<span class="muted">silent</span>'}
      <button data-place title="${p.placed ? "Wrong place? " : ""}Mark where they are in the picture" class="iconbtn ${p.placed ? "" : "want"}" aria-label="Mark where they are" ${ready ? "" : "disabled"}>${icon("frame")}</button></div>`).join("")}
    <button data-findpeople class="small" title="Look through the video again. Names you gave are kept, corrections of who says what are replaced. Undo brings them back." ${ready ? "" : "disabled"}>Look again</button>`;
}
$("#people").addEventListener("click", async e => {
  const pid = e.target.closest("[data-person]")?.dataset.person;
  if (e.target.closest("[data-findpeople]")) {
    const b = e.target; b.disabled = true; b.textContent = "Looking for people… (up to a minute)";
    await mutate("/people"); peopleShown = ""; renderPeople();
  } else if (e.target.dataset.camera) {
    $("#people").querySelectorAll("[data-camera]").forEach(b => b.disabled = true);
    $("#people [data-cuts]").textContent = "Watching everyone…";
    await mutate("/camera", { amount: e.target.dataset.camera }); peopleShown = ""; renderPeople();
  } else if (e.target.closest("[data-firstword]")) {
    e.preventDefault();
    const w = S.words.find(w => w.who === pid && !w.cut); if (w) jumpTo(w.id);
  } else if (e.target.closest("[data-place]")) TL.drawPlace(pid);
});
$("#people").addEventListener("change", async e => {
  const pid = e.target.closest("[data-person]")?.dataset.person;
  if (pid) { e.target.blur(); await mutate(`/people/${encodeURIComponent(pid)}`, { name: e.target.value }); peopleShown = ""; renderPeople(); }
  else if (e.target.dataset.follow != null) {
    const on = e.target.checked;
    for (const c of S.clips.filter(c => c.role === "talk" && (on ? c.landscape && c.frame !== "speaker" : c.frame === "speaker")))
      await mutate(`/clips/${encodeURIComponent(c.id)}`, { frame: on ? "speaker" : "fitblur" });
  }
});
$("#people").addEventListener("keydown", e => { e.stopPropagation(); if (e.key === "Enter") e.target.blur(); });
$("#whosel").onchange = async e => {
  const ids = [...sel]; let person = e.target.value, name = "";
  if (person === "new") { name = await ask("", { title: "Who is it?", ok: "Save", input: "" }) || ""; if (!name) { renderSelbar2(); return; } }
  if (person) mutate("/who", { ids, person, name });
};
$("#showsel").onchange = e => { const span = selSpan(); if (span) mutate("/show", { from_word: span[0], to_word: span[1], show: e.target.value }).then(() => renderSelbar2()); };

// ---------------------------------------------------------------- layouts / images / music
const clipName = id => (S.clips || []).find(c => c.id === id)?.name || id;
function wordsText(a, b, max = 6) {
  const ws = (S.words || []).filter(w => w.id >= a && w.id <= b && !w.cut).map(w => w.display ?? w.text);
  return ws.length > max ? ws.slice(0, max).join(" ") + " …" : ws.join(" ");
}
function jumpTo(wordId) {
  const w = (S.words || []).find(w => w.id >= wordId && !w.cut && at(w) != null);
  if (w) goTo(at(w) + 0.01);
}
function goTo(t) {
  if (TL.on) TL.seek(t); else video.currentTime = t;
}

function zoomSelect(s) {
  return `<select data-segzoom="${esc(s.id)}" title="How the zoom moves">${Object.entries(ZOOM_NAMES).map(([k, v]) =>
    `<option value="${k}" ${k === s.zoom_style ? "selected" : ""}>${v} zoom ×${s.zoom.toFixed(2)}</option>`).join("")}
    ${s.layout === "face" ? "" : '<option value="off">no zoom</option>'}</select>`;
}

function segRow(s) {
  const who = s.show ? `<span class="badge" title="The picture is cropped to them during these words">shows ${esc(personName(s.show))}</span>` : "";
  return `
    <div class="item">
      <span class="badge l-${s.layout}">${esc(s.layout !== "face" && s.media || s.id)}</span>
      <a href="#" data-jump="${s.from_word}" class="grow">“${esc(wordsText(s.from_word, s.to_word))}”</a>
      ${who}
      ${s.layout === "face" ? (s.zoom > 1 ? zoomSelect(s) : "") : `
        <select data-seglay="${esc(s.id)}" title="Layout">${["cutaway", "split", "bubble"].map(l =>
          `<option value="${l}" ${l === s.layout ? "selected" : ""}>${LAYOUT_NAMES[l]}</option>`).join("")}</select>
        <select data-segmedia="${esc(s.id)}" title="What to show">${(S.clips || []).filter(c => c.role !== "talk").map(c =>
          `<option value="${esc(c.id)}" ${c.id === s.media ? "selected" : ""}>${esc(c.id)} · ${esc(c.name)}</option>`).join("")}</select>
        ${s.media?.startsWith("v") && !s.synced ? `<label class="muted small" title="Where in the clip it begins. It moves back by itself if too little of the clip would be left.">from <input class="at" type="number" min="0" step="0.5" data-segfrom="${esc(s.id)}" value="${+s.media_start.toFixed(1)}"> s</label>` : ""}
        ${s.synced ? '<span class="muted small" title="Follows the talking clip in time">synced</span>' : ""}${s.zoom > 1 ? zoomSelect(s) : ""}`}
      <button class="x" data-delseg="${esc(s.id)}" title="Remove">${icon("x")}</button>
    </div>`;
}

function renderSegments() {
  const box = $("#segments");
  const shown = (S.segments || []).filter(s => s.layout !== "face"), zooms = (S.segments || []).filter(s => s.layout === "face");
  fill(box, shown.map(segRow).join("") || '<p class="muted small">Just you on screen. Select words, then click one of your images or b-roll videos to show it.</p>');
  fill($("#zooms"), zooms.map(segRow).join("") || '<p class="muted small">No zooms. Select words, then press Zoom in.</p>');
}

function ovCard(o) {
  return `
    <div class="ov ${o.id === activeOv ? "active" : ""}" data-ov="${esc(o.id)}">
      <div class="item">
        <span class="badge">${esc(o.id)}</span>
        <a href="#" data-jump="${o.at_word}" class="grow">“${esc(wordsText(o.at_word, o.until_word, 4))}”</a>
        <select data-ovpos title="Where the card appears">
          <option value="top" ${o.position === "top" ? "selected" : ""}>Top</option>
          <option value="center" ${o.position === "center" ? "selected" : ""}>Middle</option>
        </select>
        ${o.asset ? '<button data-ovlarge title="Show this picture full screen instead of as a small card">Larger</button>' : ""}
        <button class="x" data-delov title="Remove">${icon("x")}</button>
      </div>
      <div class="thumbs">${o.candidates.map(a => `
        <img src="${esc(a.url)}" data-asset="${esc(a.id)}" class="${a.id === o.asset ? "on" : ""}"
             title="${esc((a.title || "") + (a.credit ? " — " + a.credit : "") + " (" + a.source + ")")}" loading="lazy">`).join("")
        || '<span class="muted">No image found.</span>'}</div>
      <div class="row">
        <input data-ovq value="${esc(o.query)}" placeholder="Search again…">
        <button data-ovsearch>Search</button>
        <a class="button" data-ovfind href="${findUrl(o.query)}" target="_blank" rel="noopener noreferrer" title="Find it yourself, copy the image, click this card and press Ctrl+V">Google</a>
        <label class="button" title="Use your own image">Upload<input type="file" accept="image/*" data-ovup hidden></label>
      </div>
    </div>`;
}

// Where one of your own images or videos is shown: its mark in the transcript, and when.
function placesOf(img) {
  const live = (a, b) => S.words?.find(w => w.id >= a && w.id <= b && !w.cut && w.t != null);
  const places = (S.segments || []).filter(s => s.media === img.id).map(s => ({ type: "seg", id: s.id, mark: img.id, w: live(s.from_word, s.to_word) }));
  for (const o of S.overlays || []) {
    const shown = o.candidates.find(a => a.id === o.asset);
    if (shown?.source === "user" && shown.url.split("?")[0] === img.url) places.push({ type: "card", id: o.id, mark: o.id, w: live(o.at_word, o.until_word) });
  }
  return places.filter(p => p.w).sort((a, b) => a.w.t - b.w.t);
}
// The image box: everything the user picked for this video, uploaded in one go.
function renderPool() {
  const box = $("#pool"), p = S.pool && { converting: [], failed: [], ...S.pool }, st = S.status.state, gone = st === "archived";
  $("#pooldrop").hidden = gone;
  if (!p?.images.length && !p?.converting.length && !p?.failed.length || gone) { fill(box, gone ? '<div class="muted">The files of this video were deleted.</div>' : ""); return; }
  const choosing = BUSY.has(st) && ["plan", "assets", "render", "review"].includes(S.status.stage) && st === "processing";
  const left = p.images.filter(i => !i.used).length, ready = !!S.plan && !BUSY.has(st);
  fill(box, `
    <div class="pool">${p.images.map(i => `
      <figure class="${i.used ? "used" : ""}" data-pool="${esc(i.id)}" title="${esc(i.name + (i.about ? "\n" + i.about : ""))}">
        <img src="${esc(i.thumb || i.url)}" alt="${esc(i.about || i.name)}" loading="lazy">${i.video ? `<i>${icon("play")}${fmtTime(i.duration)}</i>` : ""}
        <b>${placesOf(i).map(p => `<button data-place="${p.type}:${esc(p.id)}:${p.w.id}" title="Go there">${esc(p.mark)}<span>${fmtTime(p.w.t)}</span></button>`).join("") || esc(i.id) + (i.used && S.words ? " on cut words" : "")}</b><button class="x" data-poolrm title="Remove from the box${i.used ? " and from the video" : ""}" aria-label="Remove ${esc(i.name)}">${icon("x")}</button>
      </figure>`).join("")}</div>
    ${p.failed.map(f => `<div class="warn small">${esc(f)}</div>`).join("")}
    <div class="muted small">${p.converting.length ? `Preparing ${esc(p.converting.join(", "))}…` : p.looking ? "The AI is looking at what they show…" : !p.images.length ? "" : ready ? "Select words and click one to put it there, tell the AI box (“play the gameplay clip from … up to …”), or let the AI do it:" :
      choosing ? "The AI has started placing images. Ones you add now can go in when it's done." : "The AI chooses from these when it gets to the images."}</div>
    ${ready && p.images.length ? `<button data-poolgo ${left ? "" : "disabled"}>${left ? "Let AI place them" : "All are in the video"}</button>` : ""}`);
}
async function addToPool(list) {
  const files = [...list].filter(f => /^(image|video)\//.test(f.type) || /\.(png|jpe?g|webp|gif|bmp|heic|mp4|mov|m4v|mkv|webm|avi)$/i.test(f.name));
  if (!files.length) return;
  const label = $("#pooldrop"), was = [...label.childNodes];
  label.classList.add("busy"); label.replaceChildren(`Uploading ${files.length} file${files.length === 1 ? "" : "s"}…`);
  const fd = new FormData(); files.forEach(f => fd.append("files", f, f.name));
  try {       // not through mutate: this may take a while, and works while the video is processed
    const r = await fetch(jobUrl("/pool"), { method: "POST", body: fd });
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error(data?.detail || r.statusText);
    setState(data);
    if (data.notes.length) { showBanner(data.notes.join(" "), true); bannerUntil = Date.now() + 10000; }
  } catch (e) { showBanner(e.message, true); bannerUntil = Date.now() + 10000; }
  finally { label.classList.remove("busy"); label.replaceChildren(...was); }
}
$("#poolpick").addEventListener("change", e => { addToPool(e.target.files); e.target.value = ""; });
["dragenter", "dragover"].forEach(ev => $("#p-pool").addEventListener(ev, e => { e.preventDefault(); $("#pooldrop").classList.add("over"); }));
["dragleave", "drop"].forEach(ev => $("#p-pool").addEventListener(ev, e => { e.preventDefault(); $("#pooldrop").classList.remove("over"); }));
$("#p-pool").addEventListener("drop", e => addToPool(e.dataTransfer.files));
$("#pool").addEventListener("click", e => {
  const id = e.target.closest("[data-pool]")?.dataset.pool;
  const go = e.target.closest("[data-poolgo]");
  const place = e.target.closest("[data-place]")?.dataset.place.split(":");
  if (place) {
    if (TL.on) { TL.reveal(place[0], place[1]); return; }
    jumpTo(+place[2]);
    const el = tbox.querySelector(`.w[data-id="${place[2]}"]`);
    el?.scrollIntoView({ block: "center", behavior: "smooth" });
    el?.animate([{ background: "#ffc83d", color: "#211800" }, {}], { duration: 1400 });
    return;
  }
  if (go) {
    if (busy) return;
    go.disabled = true; go.textContent = "Placing them… (about a minute)";
    sendPrompt("Put my own images and b-roll videos from the box into the video where they fit best. Where a web image shows the same thing, use mine instead. Leave out the ones that fit nowhere.", true).then(renderPool);
  } else if (e.target.closest("[data-poolrm]")) mutate(`/pool/${encodeURIComponent(id)}`, null, "DELETE");
  else if (id && S.plan) {
    const span = selSpan(), it = S.pool.images.find(i => i.id === id);
    if (span && (it.video || it.reads)) mutate("/segments", { from_word: span[0], to_word: span[1], layout: "cutaway", media: id, closeup: true });
    else if (span) mutate("/overlays", { at_word: span[0], until_word: span[1], kind: "image", media: id });
    else { showBanner("Select the words it belongs to first, then click it."); bannerUntil = Date.now() + 5000; }
  }
});

function renderOverlays() {
  const box = $("#overlays");
  if (!S.overlays) { fill(box, ""); return; }
  if (!S.overlays.length) { fill(box, '<p class="muted small">None yet. Select words, then add a logo or photo above them.</p>'); return; }
  fill(box, S.overlays.map(ovCard).join(""));
}

function renderMusic() {
  const box = $("#music");
  if (!$("#echo").disabled) $("#echo").checked = !!S.plan?.dry;
  if (!S.plan) { fill(box, ""); return; }
  const m = S.music || { enabled: false, volume_db: -16 };
  const lib = S.library || [];
  if (!lib.length) {
    fill(box, '<div class="muted">Music library is empty. <a href="/music">Add songs</a> first.</div>');
    return;
  }
  const moods = [...new Set(lib.map(t => t.mood))].sort(), on = m.enabled && !!m.track;
  fill(box, `
    <div class="row wrap"><label class="check"><input type="checkbox" id="mon" ${on ? "checked" : ""}><span>Music in this video</span></label><span class="grow"></span>
      ${lib.length > 1 ? `<button id="mnext" title="Another song with the same mood">Pick another</button>` : ""}
      ${moods.length > 1 ? `<label class="chk">Mood <select id="mmood" title="Picks a song with this mood">${moods.map(x => `<option ${x === m.mood ? "selected" : ""}>${esc(x)}</option>`).join("")}</select></label>` : ""}</div>
    <label class="field"><span>How loud under your voice</span><span class="row"><input type="range" id="mvol" min="-40" max="-6" step="1" value="${m.volume_db}" class="grow" title="-10 is loud, -16 normal, -22 subtle"><span id="mvoltxt" class="muted num">${m.volume_db} dB</span></span></label>
    <div class="rows songs">${lib.map(t => `<div class="line ${t.file === m.track && on ? "on" : ""}">${songButton(t.file)}<span class="grow"><b title="${esc(t.title)}">${esc(t.title)}</b><small>${esc(t.mood)}, ${esc(t.energy)} energy, ${fmtTime(t.duration)}</small></span>
      ${t.file === m.track && on ? '<span class="tag done">In the video</span>' : `<button data-track="${esc(t.file)}">Use</button>`}</div>`).join("")}</div>`);
  Song.paint();
}

function renderSounds() {
  const box = $("#sounds"), lib = S.effects || [], list = S.sounds || [];
  box.hidden = box.previousElementSibling.hidden = !S.effects;      // an editor from before this needs a restart first
  if (!S.plan || !S.effects) { fill(box, ""); return; }
  if (!lib.length) { fill(box, '<div class="muted">No sound effects yet. <a href="/sounds">Add some</a> first.</div>'); return; }
  const name = f => lib.find(e => e.file === f)?.title || f;
  fill(box, `${list.length ? `<div class="rows songs">${[...list].sort((a, b) => (a.at ?? 1e9) - (b.at ?? 1e9)).map(s => `<div class="line" data-sound="${esc(s.id)}">${effectButton(s.file)}
      <button type="button" class="quiet grow" data-soundgo ${s.at == null ? "disabled" : ""} title="Go there"><b>${esc(name(s.file))}</b><small>${s.at == null ? "Its moment is cut out" : "at " + fmtTime(s.at)}</small></button>
      <select data-soundvol aria-label="How loud">${opts(SOUND_LEVELS.some(([v]) => v === String(s.volume_db)) ? SOUND_LEVELS : [...SOUND_LEVELS, [String(s.volume_db), s.volume_db + " dB"]], String(s.volume_db))}</select>
      <button type="button" class="iconbtn" data-sounddel title="Remove" aria-label="Remove ${esc(name(s.file))}">${icon("trash")}</button></div>`).join("")}</div>` : '<p class="muted small">None in this video yet.</p>'}
    <div class="row wrap"><label class="chk">Add where the video is now <select id="soundadd">${opts([["", "Choose…"], ...lib.map(e => [e.file, e.title])], "")}</select></label>
      <button type="button" id="soundai" title="Looks at what is shown and said, and replaces nothing that is there">Let the AI place them</button></div>`);
  Song.paint();
}
const SOUND_LEVELS = [["-12", "Very quiet"], ["-6", "Quieter"], ["0", "Normal"], ["6", "Louder"]];
$("#sounds").addEventListener("change", e => {
  const id = e.target.closest("[data-sound]")?.dataset.sound;
  if (e.target.id === "soundadd" && e.target.value) mutate("/sounds", { file: e.target.value, at: TL.on ? TL.t : video.currentTime });
  else if (id && e.target.matches("[data-soundvol]")) mutate(`/sounds/${encodeURIComponent(id)}`, { volume_db: +e.target.value });
});
$("#sounds").addEventListener("click", e => {
  const id = e.target.closest("[data-sound]")?.dataset.sound, s = S.sounds?.find(s => s.id === id);
  if (e.target.closest("[data-sounddel]")) mutate(`/sounds/${encodeURIComponent(id)}`, null, "DELETE");
  else if (e.target.closest("[data-soundgo]")) { if (TL.on) TL.revealSound(id); else goTo(Math.max(0, s.at - 0.5)); }
  else if (e.target.id === "soundai" && !busy) { e.target.disabled = true; e.target.textContent = "Placing them…"; sendPrompt("Put my sound effects into the video where they fit best: on pictures coming in, zooms, punchlines and reveals. Leave the ones that are already there.", true).then(() => { fill($("#sounds"), ""); renderSounds(); }); }
});

function findUrl(q) { return "https://www.google.com/search?tbm=isch&q=" + encodeURIComponent(q || ""); }
let activeOv = null;   // the image card last clicked: Ctrl+V replaces its picture

function renderReview() {
  const box = $("#review");
  const todo = (S.review?.issues || []).filter(it => !it.applied).length;
  $("#rvcount").hidden = !todo; $("#rvcount").textContent = todo;
  $("#breview").textContent = S.review ? "Review again" : "Review this edit";
  $("#breview").disabled = !S.plan || S.status.state === "archived" || BUSY.has(S.status.state);
  const rv = S.review;
  if (!rv) { fill(box, '<div class="muted">Not reviewed yet. Runs automatically after processing when an AI key is set.</div>'); return; }
  const stale = S.plan && rv.plan_version !== S.plan.version && !(rv.auto?.applied?.length);
  const open = rv.issues.flatMap((it, i) => it.applied || it.ops.length || it.tried ? [] : [i]);
  const autoN = (rv.auto?.applied || []).length;
  fill(box, `
    <div class="rvhead"><b class="score s${rv.score >= 8 ? "hi" : rv.score >= 5 ? "mid" : "lo"}">${rv.score}/10</b>
      <span>${esc(rv.summary)}</span></div>
    <div class="muted small">${esc(rv.backend)} · ${esc(rv.at.replace("T", " "))}${autoN ? ` · auto-fixed ${autoN}` : ""}${stale ? " · edit changed since" : ""}
      ${open.length > 1 ? `<button class="small" data-rvfix="${open.join()}">Fix all ${open.length} open notes</button>` : ""}</div>
    ${rv.issues.length ? rv.issues.map((it, i) => `
      <div class="issue sev-${it.severity} ${it.applied ? "done" : ""}">
        <a href="#" data-jumpt="${it.t}">${fmtTime(it.t)}</a>
        <span class="grow">${esc(it.problem)}${it.notes?.length ? `<br><span class="muted small">${esc(it.notes.join(" "))}</span>` : ""}</span>
        ${it.applied ? '<span class="muted small">fixed</span>' :
          it.ops.length ? `<button data-rvapply="${i}" title="${esc(it.ops.map(o => o.op).join(", "))}">Apply</button>` : (it.tried ? '<span class="muted small">for you</span> ' : "") + `<button data-rvfix="${i}" title="The AI listens to and looks at this moment again and fixes it, or says why not">${it.tried ? "Try again" : "Fix it"}</button>`}
      </div>`).join("") : '<div class="muted">No problems found.</div>'}`);
}

function renderSelbar2() {
  const ready = S.plan && S.status.state !== "archived";
  $("#selbar2").hidden = !ready || !sel.size || !!S.captions;
  if ($("#selbar2").hidden) return;
  const media = (S.clips || []).filter(c => c.role !== "talk");
  const stills = media.filter(c => c.role === "still");
  const keep = $("#laymedia").value;
  fill($("#laymedia"), media.map(c => `<option value="${esc(c.id)}">${esc(c.id)} · ${esc(c.name)}</option>`).join("")
    || '<option value="">(no screenshots or recordings uploaded)</option>');
  if (keep) $("#laymedia").value = keep;
  fill($("#ovmedia"), stills.map(c => `<option value="${esc(c.id)}">${esc(c.id)} · ${esc(c.name)}</option>`).join(""));
  // Without screenshots or recordings only "just me" makes sense: hide the rest.
  const kind = $("#ovkind").value, img = kind === "image";
  $("#lay").closest(".grp").hidden = !media.length;
  $("#ovq").placeholder = kind === "photo" ? "e.g. RTX 5090 graphics card" : "e.g. OpenAI, Claude, Gemini";
  $("#ovkind").querySelector('[value="image"]').hidden = !stills.length;
  $("#ovmedia").hidden = !img; $("#ovq").hidden = img || kind === "file";
  $("#ovfind").hidden = img || kind === "file";
  $("#ovfind").href = findUrl($("#ovq").value || wordsText(...selSpan(), 4));
  $("#bov").textContent = kind === "file" ? "Choose file…" : "Add image";
  $("#laymedia").hidden = !media.length || $("#lay").value === "face";
  // Who says it and who is shown
  const people = S.people?.list || [];
  $("#gpeople").hidden = !people.length;
  if (people.length) {
    const ws = [...sel].map(i => S.words[i]).filter(Boolean), one = vs => vs.length && vs.every(v => v === vs[0]) ? vs[0] || "" : null;
    const who = one(ws.map(w => w.who || "")), show = one(ws.map(w => S.segments.find(s => s.show && s.from_word <= w.id && s.to_word >= w.id)?.show || ""));
    const list = now => people.map(p => `<option value="${esc(p.id)}" ${p.id === now ? "selected" : ""}>${esc(p.name)}</option>`).join("");
    fill($("#whosel"), (who ? "" : `<option value="" selected>${who === null ? "(several people)" : "(nobody yet)"}</option>`) + list(who) + '<option value="new">Someone else…</option>');
    fill($("#showsel"), (show === null ? '<option value="" selected>(mixed)</option>' : `<option value="" ${show === "" ? "selected" : ""}>Normal</option>`) + `<option value="all" ${show === "all" ? "selected" : ""}>Everyone (whole picture)</option>` + list(show));
  }
}

function selSpan() {
  const ids = [...sel].sort((a, b) => a - b);
  return ids.length ? [ids[0], ids[ids.length - 1]] : null;
}

// Long stretches that were cut are folded into one button, so the video reads as it is now.
const FOLD = 4;                 // fewer cut words than that stay visible
const unfolded = new Set();     // first word ids of the stretches opened by hand
let folding = true;
try { folding = localStorage.getItem("fold") !== "off"; } catch { /* private window */ }
function foldable() {
  const runs = new Map(); let run = [];
  const end = () => { if (run.length >= FOLD) run.forEach(w => runs.set(w.id, run)); run = []; };
  for (const w of S.words) { if (!w.cut || run.length && run[0].clip !== w.clip) end(); if (w.cut) run.push(w); }
  end();
  return runs;
}
$("#hidecut").onchange = e => {
  folding = e.target.checked; unfolded.clear();
  try { localStorage.setItem("fold", folding ? "on" : "off"); } catch { /* private window */ }
  renderTranscript();
};

function renderTranscript() {
  const box = $("#transcript");
  if (!S.words) {
    const cur = S.status.stage;
    const stages = S.captions ? CAP_STAGES : STAGES;
    const idx = stages.findIndex(([k]) => k === cur);
    fill(box, S.status.state === "error" ? `<div class="muted">Processing failed. See the message above.</div>` :
      `<div class="stages">${stages.map(([k, label], i) =>
        `<div class="doing ${i < idx ? "done" : i === idx ? "active" : ""}">${i < idx ? "✓" : i === idx ? "●" : "○"} ${label}</div>`).join("")}</div>`);
    return;
  }
  const names = Object.fromEntries((S.clips || []).map(c => [c.id, c.name]));
  const segOf = {}, ovOf = {};
  (S.segments || []).forEach(s => { for (let i = s.from_word; i <= s.to_word; i++) segOf[i] = s; });
  (S.overlays || []).forEach(o => { for (let i = o.at_word; i <= o.until_word; i++) ovOf[i] = o; });
  let html = "", lastClip = null, lastWho = null, lastSeg = null;
  const runs = folding && !S.captions ? foldable() : new Map();
  $("#hidecut").checked = folding;
  const turns = (S.people?.list || []).filter(p => p.words).length > 1;
  for (const w of S.words) {
    if (w.clip !== lastClip) {
      html += `<span class="clipsep">${esc(w.clip)} · ${esc(names[w.clip] || "")}</span>`;
      lastClip = w.clip; lastWho = null;
    }
    const run = runs.get(w.id);
    if (run && !unfolded.has(run[0].id)) {
      if (run[0] === w) html += `<button class="fold" data-unfold="${w.id}" title="${esc(run.slice(0, 40).map(x => x.display || x.text).join(" ") + (run.length > 40 ? " …" : ""))}">${run.length} words cut</button> `;
      continue;
    }
    if (run && run[0] === w) html += `<button class="fold" data-refold="${w.id}">Hide</button> `;
    if (turns && w.who && w.who !== lastWho && !w.cut) { lastWho = w.who; html += `<span class="whotag" style="--pc:${personColor(w.who)}">${esc(personName(w.who))}</span>`; }
    const cls = ["w"];
    if (w.cut) cls.push("cut", "r-" + (w.reason || "manual"));
    if (w.display != null && w.display !== w.text) cls.push("edited");
    if (sel.has(w.id)) cls.push("sel");
    if (segOf[w.id]) cls.push("seg", "l-" + segOf[w.id].layout);
    if (ovOf[w.id]) cls.push("ovw");
    if (ovOf[w.id] && ovOf[w.id].at_word === w.id) html += `<span class="ovtag" title="image card ${esc(ovOf[w.id].id)}">${esc(ovOf[w.id].id)}</span>`;
    const shows = segOf[w.id];
    if (shows?.media && shows !== lastSeg && !w.cut) {
      lastSeg = shows;
      html += `<span class="ovtag l-${shows.layout}" title="${esc(`${LAYOUT_NAMES[shows.layout]}: ${clipName(shows.media)}`)}">${esc(shows.media)}</span>`;
    }
    const title = w.cut ? (w.why ? `AI cut this: ${w.why}` : `${S.captions ? "no caption" : "cut"}: ${w.reason || "manual"}`) + (w.display ? ` · caption: ${w.display}` : "")
                        : (w.display && w.display !== w.text ? `heard: ${w.text}` : `${fmtTime(w.t)}`);
    if (w.display === "") cls.push("nocap");
    const label = w.display === "" ? w.text : (w.display ?? w.text);
    html += `<span class="${cls.join(" ")}" data-id="${w.id}" title="${esc(w.display === "" ? "caption hidden (audio kept)" : title)}">${esc(label)}</span> `;
  }
  if (!editing) fill(box, html);
  kept = S.words.filter(w => at(w) != null).sort((a, b) => at(a) - at(b));
  updateSelbar();
}

function updateSelbar() {
  const ids = [...sel];
  const words = ids.map(id => S.words[id]).filter(Boolean);
  const nCut = words.filter(w => w.cut).length;
  $("#selinfo").textContent = ids.length ? nCut && nCut < ids.length ? `${ids.length - nCut} selected, ${nCut} cut between` : `${ids.length} word${ids.length === 1 ? "" : "s"} selected` : !S.words ? "" : S.captions ? "Select words to fix or hide their captions" : HINTS[TL.on ? "captions" : $("#work").dataset.now] || "";
  const ready = S.status.state !== "archived";
  $("#bcut").disabled = !ready || !words.length || nCut === words.length;
  $("#brestore").disabled = !ready || !nCut;
  $("#bedit").disabled = !ready || !words.length || remaking();
  $("#bedit").title = remaking() ? "The captions are being made again. You can edit them in a moment." : "";
  $("#blisten").disabled = !ready || !words.length || words.length > 60 || busy;
  renderSelbar2();
  TL.onSel();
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
  if (activeOv) { activeOv = null; renderOverlays(); }  // pasting now adds a new card for these words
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
    if (w && at(w) != null) { video.currentTime = at(w) + 0.01; }
  }
});
tbox.addEventListener("click", e => {
  const d = e.target.closest(".fold")?.dataset; if (!d) return;
  d.unfold ? unfolded.add(+d.unfold) : unfolded.delete(+d.refold);
  renderTranscript();
});
tbox.addEventListener("dblclick", e => { const el = wordEl(e.target); if (el) editCaption(); });

// ---------------------------------------------------------------- edits
async function mutate(path, body, method) {
  if (busy) return;
  if (remaking()) {
    showBanner("The cut and captions are being made again. You can change things in a moment.");
    bannerUntil = Date.now() + 5000;
    return;
  }
  busy = true;
  try {
    // Always POST with a JSON body (undo has no payload; without a body api() would send a GET).
    const url = jobUrl(path);
    const res = method === "DELETE" ? await api(url, { method }) : await api(url, { json: body ?? {} });
    setState(res.state || res);
    return res;
  } catch (e) {
    showBanner(e.message, true);
  } finally { busy = false; }
}

function cutSel() {
  const ids = [...sel].filter(id => !S.words[id].cut);
  if (ids.length) mutate("/words", { cut: ids, label: `${S.captions ? "Hide" : "Cut"} ${ids.length} word(s)` });
}
function restoreSel() {
  const ids = [...sel].filter(id => S.words[id].cut);
  if (ids.length) mutate("/words", { restore: ids, label: `Restore ${ids.length} word(s)` });
}

// "Redo edit" makes the cut and all captions anew: what is changed before that is done would be lost.
const remaking = () => S.words && S.status.state === "processing" && ["ingest", "transcribe", "clean", "direct", "polish"].includes(S.status.stage);
function editCaption() {
  const ids = [...sel].sort((a, b) => a - b);
  if (!ids.length || S.status.state === "archived" || remaking()) return;
  if (TL.on) return TL.editText();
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
  editing = true;
  let done = false;
  const finish = async save => {
    if (done) return; done = true; editing = false;
    if (!save || input.value.trim() === current) { renderTranscript(); return; }
    const parts = input.value.trim().split(/\s+/);
    let display = {};
    if (ids.length === 1) display[ids[0]] = input.value.trim();
    else if (parts.length === ids.length) ids.forEach((id, i) => display[id] = parts[i]);
    else {
      showBanner(`Keep the same number of words (${ids.length}), or edit one word at a time.`, true);
      renderTranscript(); return;
    }
    first.textContent = input.value.trim();                  // so the next caption can be opened right away
    while (busy) await new Promise(r => setTimeout(r, 100));  // another change is still being saved
    if (!await mutate("/words", { display, label: "Edit caption" })) renderTranscript();
  };
  input.addEventListener("keydown", e => {
    e.stopPropagation();
    if (e.key === "Enter") finish(true);
    if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
}

$("#title").onclick = async () => {
  const name = await ask("Leave it empty to go back to the name of the file.", { title: "Rename", ok: "Save", input: S?.title || "" });
  if (name == null) return;
  try { S.title = (await api(`/api/jobs/${encodeURIComponent(JOB)}/title`, { json: { title: name } })).title; render(); } catch (e) { showBanner(e.message, true); }
};
$("#bcut").onclick = cutSel;
$("#brestore").onclick = restoreSel;
$("#bedit").onclick = editCaption;
$("#blisten").onclick = async e => {
  const b = e.target; b.disabled = true; b.textContent = "Listening…";
  const r = await mutate("/listen", { ids: [...sel].sort((x, y) => x - y) });
  b.textContent = "Listen again"; b.disabled = !sel.size;
  if (r) { showBanner(r.notes.length ? r.notes.join(" ") : "Captions checked against what is said."); bannerUntil = Date.now() + 10000; }
};
$("#undo").onclick = async () => {
  const r = await mutate("/undo");
  if (r?.undone) log("note", `Undid: ${r.undone}`);
};
$("#pendgo").onclick = $("#rprev").onclick = () => mutate("/render", { quality: "preview" });
$("#rfinal").onclick = () => mutate("/render", { quality: "final" });
$("#hooksave").onclick = () => mutate("/hook", { text: $("#hook").value });
$("#hook").addEventListener("keydown", e => { if (e.key === "Enter") $("#hooksave").click(); });
$("#clips").addEventListener("change", e => {
  const c = e.target.dataset.clip;
  if (c) mutate(`/clips/${encodeURIComponent(c)}`, { frame: e.target.value });
});
// Layout / image / music controls
$("#lay").onchange = renderSelbar2;
$("#ovkind").onchange = renderSelbar2;
$("#blay").onclick = () => {
  const span = selSpan(); if (!span) return;
  const layout = $("#lay").value;
  mutate("/segments", { from_word: span[0], to_word: span[1], layout, media: layout === "face" ? null : $("#laymedia").value });
};
$("#bzoom").onclick = () => {
  const span = selSpan(); if (span) zoomOn(span, $("#zwhat").value, +$("#zamount").value, $("#zstyle").value, $("#bzoom"));
};
// "the red car" is looked for in the picture, a person's name is their tile, nothing is the face.
async function zoomOn(span, what, zoom, style, button) {
  what = what.trim();
  const p = (S.people?.list || []).find(p => p.name.toLowerCase() === what.toLowerCase());
  const label = button.textContent;
  if (what && !p) { button.disabled = true; button.textContent = "Looking for it…"; }
  const r = await mutate("/zoom", { from_word: span[0], to_word: span[1], zoom, style, ...(p ? { person: p.id } : what ? { find: what } : {}) });
  button.disabled = false; button.textContent = label;
  if (r && what) $("#zwhat").value = "";
  return r;
}
$("#zwhat").addEventListener("keydown", e => { e.stopPropagation(); if (e.key === "Enter") $("#bzoom").click(); });
$("#bzdraw").onclick = () => { if (selSpan()) TL.drawZoom([...sel].sort((a, b) => a - b), $("#zstyle").value); };
$("#bzoomoff").onclick = () => {
  const span = selSpan(); if (span) mutate("/zoom", { from_word: span[0], to_word: span[1], zoom: 1 });
};
$("#bov").onclick = async () => {
  const span = selSpan(); if (!span) return;
  const kind = $("#ovkind").value;
  if (kind === "file") { $("#ovfile").click(); return; }
  const body = { at_word: span[0], until_word: span[1], kind, query: $("#ovq").value, media: kind === "image" ? $("#ovmedia").value : null };
  $("#bov").textContent = kind === "image" ? "Adding…" : "Searching…";
  await mutate("/overlays", body);
  renderSelbar2();
};
$("#ovq").addEventListener("input", () => { $("#ovfind").href = findUrl($("#ovq").value); });

async function postForm(path, fd) {
  if (busy) return;
  busy = true;
  try {
    const r = await fetch(jobUrl(path), { method: "POST", body: fd });
    let data = null; try { data = await r.json(); } catch {}
    if (!r.ok) throw new Error((data && data.detail) || r.statusText);
    setState(data);
  } catch (err) { showBanner(err.message, true); }
  finally { busy = false; }
}
function addImageFile(file) {
  const span = selSpan(); if (!span || !file) return false;
  const fd = new FormData();
  fd.append("at_word", span[0]); fd.append("until_word", span[1]); fd.append("file", file, file.name || "pasted.png");
  postForm("/overlays/upload", fd);
  return true;
}
function replaceImageFile(ov, file) {
  const fd = new FormData(); fd.append("file", file, file.name || "pasted.png");
  postForm(`/overlays/${encodeURIComponent(ov)}/upload`, fd);
}
$("#ovfile").addEventListener("change", e => { addImageFile(e.target.files[0]); e.target.value = ""; });
// Paste an image copied from any website: replaces the picture on the last-clicked card,
// or adds a new card over the selected words.
document.addEventListener("paste", e => {
  if (["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName) && !document.activeElement.matches("[data-ovq]")) return;
  const file = [...(e.clipboardData?.files || [])].find(f => f.type.startsWith("image/"));
  if (!file || !S?.plan) return;
  e.preventDefault();
  if (activeOv && S.overlays?.some(o => o.id === activeOv)) { replaceImageFile(activeOv, file); log("note", `Pasted image into ${activeOv}.`); }
  else if (addImageFile(file)) log("note", "Added your pasted image as a new card.");
  else showBanner("Select some words first (or click an image card), then paste.", true);
});
// Dropping an image file on a card works too.
document.addEventListener("dragover", e => { if (e.target.closest?.("[data-ov], #transcript")) e.preventDefault(); });
document.addEventListener("drop", e => {
  const file = [...(e.dataTransfer?.files || [])].find(f => f.type.startsWith("image/"));
  if (!file) return;
  const ov = e.target.closest?.("[data-ov]")?.dataset.ov;
  if (ov) { e.preventDefault(); replaceImageFile(ov, file); }
  else if (e.target.closest?.("#transcript")) { e.preventDefault(); addImageFile(file); }
});
$("#ovq").addEventListener("keydown", e => { e.stopPropagation(); if (e.key === "Enter") $("#bov").click(); });
document.addEventListener("click", e => {
  const j = e.target.closest("[data-jump]");
  if (j) { e.preventDefault(); jumpTo(+j.dataset.jump); }
  const ds = e.target.closest("[data-delseg]");
  if (ds) mutate(`/segments/${encodeURIComponent(ds.dataset.delseg)}`, null, "DELETE");
  const ov = e.target.closest("[data-ov]")?.dataset.ov;
  if (!e.target.closest("#overlays")) { /* clicks elsewhere keep the active card */ }
  if (!ov) return;
  activeOv = ov;
  document.querySelectorAll("#overlays .ov").forEach(el => el.classList.toggle("active", el.dataset.ov === ov));
  const base = `/overlays/${encodeURIComponent(ov)}`;
  if (e.target.matches("[data-asset]")) mutate(base, { asset: e.target.dataset.asset });
  else if (e.target.closest("[data-ovlarge]")) mutate(base + "/large", {});
  else if (e.target.closest("[data-delov]")) mutate(base, null, "DELETE");
  else if (e.target.closest("[data-ovsearch]")) {
    const q = e.target.closest(".ov").querySelector("[data-ovq]").value;
    e.target.textContent = "Searching…";
    mutate(base, { query: q });
  }
});
document.addEventListener("keydown", e => {
  if (e.target.matches?.("[data-ovq]") && e.key === "Enter") {
    e.target.closest(".ov").querySelector("[data-ovsearch]").click();
  }
}, true);
document.addEventListener("change", async e => {
  const ov = e.target.closest?.("[data-ov]")?.dataset.ov;
  if (ov && e.target.matches("[data-ovpos]")) mutate(`/overlays/${encodeURIComponent(ov)}`, { position: e.target.value });
  if (ov && e.target.matches("[data-ovup]") && e.target.files[0]) {
    const fd = new FormData(); fd.append("file", e.target.files[0]);
    try {
      const r = await fetch(jobUrl(`/overlays/${encodeURIComponent(ov)}/upload`), { method: "POST", body: fd });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || r.statusText);
      setState(data);
    } catch (err) { showBanner(err.message, true); }
  }
  if (e.target.dataset?.segzoom) {
    const s = S.segments.find(x => x.id === e.target.dataset.segzoom), v = e.target.value;
    if (s) mutate("/zoom", { from_word: s.from_word, to_word: s.to_word, zoom: v === "off" ? 1 : s.zoom,
                             style: v === "off" ? "cut" : v, at: s.zoom_at ? s.zoom_at.join(",") : "" });
    return;
  }
  const sl = e.target.dataset?.seglay || e.target.dataset?.segmedia || e.target.dataset?.segfrom;
  if (sl) {
    const seg = S.segments.find(x => x.id === sl);
    const row = e.target.closest(".item");
    if (seg) mutate("/segments", { from_word: seg.from_word, to_word: seg.to_word,
      layout: row.querySelector("[data-seglay]").value, media: row.querySelector("[data-segmedia]").value,
      media_start: e.target.dataset.segmedia ? 0 : +(row.querySelector("[data-segfrom]")?.value || 0) });
  }
  if (e.target.id === "mon") mutate("/music", { enabled: e.target.checked });
  if (e.target.id === "mmood") mutate("/music", { mood: e.target.value });
  if (e.target.id === "mvol") mutate("/music", { volume_db: +e.target.value });
});
document.addEventListener("input", e => { if (e.target.id === "mvol") $("#mvoltxt").textContent = e.target.value + " dB"; });
document.addEventListener("click", e => {
  if (e.target.id === "mnext") mutate("/music", { next: true });
  if (e.target.dataset?.track) mutate("/music", { track: e.target.dataset.track });
});

$("#breview").onclick = () => mutate("/review");
let redoBrief = null;
$("#bredo").onclick = async () => {
  if (S.captions) return captionsAgain(true);
  try { redoBrief = briefForm($("#redobrief"), await api("/api/prefs"), S.brief); $("#redobox").showModal(); }
  catch (e) { showBanner(e.message, true); }
};
$("#redono").onclick = () => $("#redobox").close();
$("#redoyes").onclick = () => { $("#redobox").close(); mutate("/redo", { brief: redoBrief.value() }); };
$("#bfinish").onclick = () => mutate("/finish");
$("#hooks").onclick = e => { const h = e.target.dataset.hook; if (h) mutate("/hook", { text: h }); };
$("#pacebox").addEventListener("change", e => { e.stopPropagation(); mutate("/pace", { pace: e.target.dataset.v }); });
$("#look").addEventListener("click", e => { const k = e.target.closest("[data-look]"); if (k) mutate("/look", { style: k.dataset.look }); const t = e.target.closest("[data-font]"); if (t) mutate("/look", { font: t.dataset.font }); });
fontsReady.then(() => { if (S) renderLook(); });
$("#echo").addEventListener("change", async e => {
  const on = e.target.checked;
  e.target.disabled = true; $("#echobusy").hidden = !on;
  try { await mutate("/echo", { on }); } finally { e.target.disabled = false; $("#echobusy").hidden = true; e.target.checked = !!S.plan?.dry; }
});
$("#look").addEventListener("change", e => { const f = e.target.dataset.f; if (f) mutate("/look", { [f]: lookValue(e.target) }); });
$("#capagain").onclick = () => captionsAgain();
$("#bexport").onclick = () => mutate("/export");
document.addEventListener("click", e => {
  const a = e.target.closest("[data-rvapply]");
  if (a) mutate("/review/apply", { index: +a.dataset.rvapply });
  const f = e.target.closest("[data-rvfix]");
  if (f) {
    document.querySelectorAll("[data-rvfix]").forEach(b => { b.disabled = true; }); f.textContent = "Working on it… (about a minute)";
    mutate("/review/fix", { indexes: f.dataset.rvfix.split(",").map(Number) }).then(renderReview);
  }
  const j = e.target.closest("[data-jumpt]");
  if (j) { e.preventDefault(); goTo(+j.dataset.jumpt); }
});

$("#srt").onclick = () => { location.href = `/api/jobs/${encodeURIComponent(JOB)}/download/srt`; };
$("#cleanup").onclick = async () => {
  if (!await ask("The clips, previews and the finished video are deleted. Only the small edit files stay, so it can't be rendered again.", { title: "Delete the media?", ok: "Delete media", danger: true })) return;
  closeMedia();
  try {
    const r = await api(`/api/jobs/${encodeURIComponent(JOB)}/cleanup`, { json: {} });
    log("note", `Freed ${r.freed_mb} MB.`); load();
  } catch (e) { showBanner(e.message, true); }
};
$("#del").onclick = async () => {
  if (!await ask("All its files go, including the finished video and the edit history. This can't be undone.", { title: "Delete this video?", ok: "Delete", danger: true })) return;
  closeMedia();
  try { await api(`/api/jobs/${encodeURIComponent(JOB)}`, { method: "DELETE" }); location.href = "/videos"; }
  catch (e) { showBanner(e.message, true); }
};

// ---------------------------------------------------------------- AI edit box
function log(kind, text) {
  const div = document.createElement("div");
  div.className = "msg " + kind; div.textContent = text;
  $("#log").appendChild(div); $("#log").scrollTop = 1e9;
  $("#p-ai").classList.add("has");
}
const talk = open => { $("#p-ai").classList.toggle("open", open); $("#log").scrollTop = 1e9; };
$("#aimore").onclick = () => talk(true); $("#ailess").onclick = () => talk(false);
let chatShown = false;
function renderChat() {  // earlier messages, once after a page load
  if (chatShown || !S.chat) return;
  chatShown = true;
  S.chat.forEach(m => { log("you", m.prompt); if (m.reply) log("ai", m.reply); (m.notes || []).forEach(n => log("note", n)); });
}
async function sendPrompt(text = "", everywhere = false) {
  chatShown = true;
  const prompt = text || $("#prompt").value.trim();
  if (!prompt || busy) return;
  log("you", prompt); talk(true);
  if (!text) $("#prompt").value = "";
  $("#send").disabled = true; $("#send").textContent = "Thinking…";
  const t0 = Date.now(), tick = setInterval(() => { $("#send").textContent = `Thinking… ${Math.round((Date.now() - t0) / 1000)}s`; }, 1000);
  busy = true;
  try {
    const r = await api(jobUrl("/ai"), { json: { prompt, selected: everywhere ? [] : [...sel].sort((a, b) => a - b), playhead: everywhere ? null : (TL.on ? TL.t : editTime(video.currentTime)) || null } });
    if (r.result.reply) log("ai", r.result.reply);
    r.result.notes.forEach(n => log("note", n));
    setState(r.state);
  } catch (e) {
    log("err", e.message);
  } finally {
    clearInterval(tick); busy = false; $("#send").disabled = false; $("#send").textContent = "Apply";
  }
}
$("#send").onclick = () => sendPrompt();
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
  else if (e.key === "Escape") { sel.clear(); activeOv = null; paintSelection(); renderOverlays(); }
});

// ---------------------------------------------------------------- playhead highlight
let nowId = null;
function tick() {
  let id = null;
  if (kept.length) {
    const t = video.currentTime;
    let lo = 0, hi = kept.length - 1, found = -1;
    while (lo <= hi) { const mid = (lo + hi) >> 1; if (at(kept[mid]) <= t) { found = mid; lo = mid + 1; } else hi = mid - 1; }
    if (found >= 0 && t <= atEnd(kept[found]) + 0.15) id = kept[found].id;
  }
  if (id !== nowId) {
    tbox.querySelector(".w.now")?.classList.remove("now");
    if (id != null) {
      const el = tbox.querySelector(`.w[data-id="${id}"]`);
      el?.classList.add("now");
      if (el && !video.paused) {
        const r = el.getBoundingClientRect(), b = tbox.getBoundingClientRect();
        if (r.top < Math.max(b.top, 0) + 30 || r.bottom > Math.min(b.bottom, innerHeight) - 30) el.scrollIntoView({ block: "center", behavior: "smooth" });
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

let etabWas = null;
try { etabWas = sessionStorage.getItem("etab"); } catch { /* private window */ }
etab(etabWas && $(`[data-etab="${etabWas}"]`) ? etabWas : "captions");
load();
