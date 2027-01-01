// Shared helpers for all pages.
const $ = (sel, root = document) => root.querySelector(sel);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtTime(sec) {
  if (sec == null || isNaN(sec)) return "–";
  const m = Math.floor(sec / 60), s = Math.round(sec % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

function fmtSize(bytes) {
  return bytes > 1e9 ? (bytes / 1e9).toFixed(1) + " GB" : (bytes / 1e6).toFixed(1) + " MB";
}

const BUSY = new Set(["queued", "processing", "rendering"]);
const icon = name => `<svg class="ic" aria-hidden="true"><use href="/static/icons.svg#${name}"/></svg>`;

// Menus close when you click anywhere else, or on something in them.
document.addEventListener("click", e => document.querySelectorAll("details.menu[open]").forEach(d => { if (!d.contains(e.target) || e.target.closest("details.menu > div")) d.open = false; }));
document.addEventListener("keydown", e => { if (e.key === "Escape") document.querySelectorAll("details.menu[open]").forEach(d => { d.open = false; }); });

// A question in the page's own style. Resolves to true/false, or to the text typed (null = cancelled).
function ask(text, { ok = "OK", cancel = "Cancel", danger = false, input = null, title = "" } = {}) {
  return new Promise(done => {
    const d = document.createElement("dialog");
    d.className = "ask";
    d.innerHTML = `<form method="dialog">${title ? `<h2>${esc(title)}</h2>` : ""}${text.split("\n\n").filter(Boolean).map(p => `<p>${esc(p)}</p>`).join("")}
      ${input != null ? `<input value="${esc(input)}" maxlength="80">` : ""}
      <div class="row end">${cancel ? `<button type="button" data-no>${esc(cancel)}</button>` : ""}<button value="yes" class="${danger ? "primary danger" : "primary"}">${esc(ok)}</button></div></form>`;
    document.body.append(d);
    d.querySelector("[data-no]")?.addEventListener("click", () => d.close());
    d.addEventListener("click", e => { if (e.target === d) d.close(); });
    d.addEventListener("close", () => { const yes = d.returnValue === "yes"; done(input != null ? (yes ? d.querySelector("input").value : null) : yes); d.remove(); });
    d.showModal(); (d.querySelector("input") || d.querySelector("[value=yes]")).focus(); d.querySelector("input")?.select();
  });
}
const tell = text => ask(text, { cancel: "" });

// A row of choices, one of them on. Reads and behaves like a select: data-v is its value.
const seg = (name, list, on, attrs = "") => `<div class="seg" data-f="${name}" data-v="${esc(on)}" role="group" ${attrs}>${list.map(([v, l, tip]) =>
  `<button type="button" data-v="${esc(v)}" aria-pressed="${v === on}" ${tip ? `title="${esc(tip)}"` : ""}>${esc(l)}</button>`).join("")}</div>`;
function setSeg(el, v) { el.dataset.v = v; el.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", b.dataset.v === v)); }
document.addEventListener("click", e => {
  const b = e.target.closest(".seg > button"), box = b?.parentElement;
  if (!b || box.dataset.v === b.dataset.v) return;
  setSeg(box, b.dataset.v); box.dispatchEvent(new Event("change", { bubbles: true }));
});

// Listening to songs: one plays at a time, any button with data-song starts and stops it.
const Song = (() => {
  const a = new Audio(); let file = "";
  const paint = () => document.querySelectorAll("[data-song]").forEach(b => {
    const on = b.dataset.song === file && !a.paused;
    if (b.dataset.on !== String(on)) { b.dataset.on = on; b.innerHTML = icon(on ? "pause" : "play"); b.setAttribute("aria-label", on ? "Stop" : "Listen"); }
  });
  ["play", "pause", "ended"].forEach(ev => a.addEventListener(ev, paint));
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-song]"); if (!b || !b.dataset.song) return;
    if (b.dataset.song === file && !a.paused) return a.pause();
    if (b.dataset.song !== file) { file = b.dataset.song; a.src = (file.startsWith("sounds:") ? "/sounds/" : "/music/") + file.replace("sounds:", "").split("/").map(encodeURIComponent).join("/"); }
    a.play().catch(() => {});
  });
  return { paint, stop() { a.pause(); a.removeAttribute("src"); a.load(); file = ""; paint(); } };
})();
const effectButton = file => songButton("sounds:" + file);
const songButton = file => `<button type="button" class="iconbtn round" data-song="${esc(file)}" aria-label="Listen" title="Listen">${icon("play")}</button>`;

async function api(path, opts = {}) {
  const init = { ...opts };
  if (opts.json !== undefined) {
    init.method = init.method || "POST";
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(opts.json);
  }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) throw new Error((data && data.detail) || `${r.status} ${r.statusText}`);
  return data;
}

// Windows can't delete a file this page is still playing.
function closeMedia() {
  Song.stop();
  document.querySelectorAll("video, audio").forEach(m => { m.pause(); m.removeAttribute("src"); m.load(); });
}

async function showDisk() {
  try {
    const info = await api("/api/info");
    const el = $("#disk");
    if (el) {
      el.textContent = `${info.free_gb} GB free`;
      el.style.color = info.free_gb < info.low_disk_gb ? "var(--red)" : "";
      el.title = info.free_gb < info.low_disk_gb ? "Low disk space: clean up uploaded jobs" : "";
    }
    return info;
  } catch { return null; }
}

// ---------------------------------------------------------------- the brief (what you want from an edit)
const CAPTION_LOOKS = [["highlight", "Highlight", "Spoken word lights up"], ["pop", "Pop-in", "Words pop in as you say them"],
                       ["single", "One word", "One big word at a time"], ["plain", "Plain", "Words just appear"]];
const LENGTHS = [["keep", "Keep everything", "Only retakes and fillers go"], ["tighten", "Tighten", "Rambling and repeats go too"],
                 ["30", "30 seconds"], ["60", "1 minute"], ["90", "1½ minutes"], ["170", "Under 3 minutes"], ["custom", "Other…"]];
const PACES = [["relaxed", "Relaxed", "Natural pauses stay"], ["normal", "Normal"], ["snappy", "Snappy", "Almost no pauses"]];
const AMOUNTS = [["none", "None"], ["some", "Some"], ["lots", "Lots"]];
const LEVELS = [["-22", "Subtle"], ["-16", "Normal"], ["-10", "Loud"]];
const opts = (list, on) => list.map(([v, l]) => `<option value="${esc(v)}" ${v === on ? "selected" : ""}>${esc(l)}</option>`).join("");

// Caption fonts come from the PC that renders, so every device shows the ones the video will have.
let FONTS = null;
const fontsReady = fetch("/api/fonts").then(r => r.ok ? r.json() : null).then(f => {
  if (!f) return;
  FONTS = f;
  document.head.append(Object.assign(document.createElement("style"), { textContent: f.fonts.filter(x => x.hindi !== "only").flatMap(x => x.weights.map(w =>
    `@font-face { font-family: "cap-${x.id}-${w.weight}"; src: url("/fonts/${x.id}/${w.weight}"); font-display: swap; }`)).join("\n") }));
}).catch(() => {});
const SIZES = [["xs", "Extra small"], ["s", "Small"], ["m", "Normal"], ["l", "Large"], ["xl", "Extra large"]];
const OUTLINES = [["none", "None"], ["thin", "Thin"], ["normal", "Normal"], ["thick", "Thick"]];
const fontCss = (id, w) => `font-family:'cap-${id}-${w}','${id === "nirmala" ? "Nirmala UI" : id === "mangal" ? "Mangal" : "Arial Black"}',Arial,sans-serif;font-weight:${["nirmala", "mangal"].includes(id) ? w : 400}`;
// The font and thickness the video will really have for this look.
function faceOf(look, hindi) {
  const list = FONTS.fonts.filter(f => hindi ? f.hindi : f.hindi !== "only");
  const font = list.find(f => f.id === (look.font || "arial")) || list.find(f => f.id === (hindi ? "nirmala" : "arial")) || list[0];
  const want = look.weight || 900, off = w => Math.abs(w.weight - want);
  return { list, font, face: font.weights.reduce((a, b) => off(b) <= off(a) ? b : a) };
}
function captionSample(look, hindi, face, css) {
  const caps = look.caps !== false, single = look.style === "single", all = single || look.style === "plain";
  const size = (hindi ? face.hindi_em : face.em) * FONTS.sizes[look.size] * (single ? 1.6 : 1) / 1080 * 100;
  const words = hindi ? ["यह", "नया", "phone"] : ["Yeh", "naya", "phone"], on = 1;
  return `<div class="capsample" title="As big as on the video, if this were its width"><p style="${css};font-size:${size.toFixed(2)}cqw;-webkit-text-stroke-width:${(FONTS.outline * FONTS.outlines[look.outline || "normal"] / 1080 * 200).toFixed(2)}cqw">${
    words.map((w, i) => single && i !== on ? "" : `<span style="${all || i === on ? `color:${esc(look.color)};` : ""}${!all && i === on ? "font-size:1.12em" : ""}">${esc(caps ? w.toUpperCase() : w)}</span>`).filter(Boolean).join(" ")}</p></div>`;
}
// Draws a picker again without losing the place in the list of fonts.
function drawLook(el, ...args) {
  const at = el.querySelector(".fonts")?.scrollTop || 0;
  el.innerHTML = lookPicker(...args);
  const list = el.querySelector(".fonts"); if (list) list.scrollTop = at;
}
// What a changed field of a picker sets.
const lookValue = el => el.dataset.f === "color" ? el.value.toUpperCase() : el.dataset.f === "weight" ? +el.value : el.dataset.f === "caps" ? el.checked : el.value;
const LOOK_FIELDS = ["color", "size", "place", "weight", "outline", "caps"];

const PLACES = [["", "Usual place"], ["top", "Top"], ["middle", "Middle"], ["bottom", "Bottom"]];
function lookPicker(look, places = false, hindi = false) {
  const has = FONTS && faceOf(look, hindi), css = has ? fontCss(has.font.id, has.face.weight) : "", caps = look.caps !== false;
  const demo = t => caps ? t.toUpperCase() : t;
  return `${has ? captionSample(look, hindi, has.face, css) : ""}
    <div class="looks" role="radiogroup" aria-label="Caption style">${CAPTION_LOOKS.map(([v, l, d]) => `
      <button type="button" class="look lk-${v} ${v === look.style ? "on" : ""}" data-look="${v}" role="radio" aria-checked="${v === look.style}" title="${d}">
        <span class="demo" style="--c:${esc(look.color)};${css}">${v === "single" ? `<b>${demo("Hai")}</b>` : `<i>${demo("Yeh")}</i> <b>${demo("naya")}</b> <i>${demo("hai")}</i>`}</span><small>${l}</small></button>`).join("")}
    </div>
    ${has ? `<div class="fonts" role="radiogroup" aria-label="Caption font">${has.list.map(f => { const w = faceOf({ ...look, font: f.id }, hindi).face.weight; return `
      <button type="button" role="radio" data-font="${f.id}" aria-checked="${f === has.font}" class="${f === has.font ? "on" : ""}" style="${fontCss(f.id, w)}">${esc(f.name)}${
        f.id === (hindi ? "nirmala" : "arial") ? "<small>default</small>" : ""}</button>`; }).join("")}</div>` : ""}
    <div class="lookfields">
      ${has ? `<label class="chk">Thickness <select data-f="weight" ${has.font.weights.length < 2 ? 'disabled title="This font has only one thickness"' : ""}>${
        has.font.weights.map(w => `<option value="${w.weight}" ${w === has.face ? "selected" : ""}>${esc(w.name)}</option>`).join("")}</select></label>` : ""}
      <label class="chk">Colour <input type="color" data-f="color" value="${esc(look.color)}" title="The spoken word, or all the text for One word and Plain"></label>
      <label class="chk">Size <select data-f="size">${opts(has ? SIZES : SIZES.slice(1, 4), look.size)}</select></label>
      ${has ? `<label class="chk">Outline <select data-f="outline" title="The black edge around the letters">${opts(OUTLINES, look.outline || "normal")}</select></label>
      <label class="chk"><input type="checkbox" data-f="caps" ${caps ? "checked" : ""}> Capitals</label>` : ""}
      ${places ? `<label class="chk">Position <select data-f="place" title="Usual: lower third on vertical videos, near the bottom on wide ones">${opts(PLACES, look.place || "")}</select></label>` : ""}
    </div>`;
}
// White is the sensible start where all the text gets the colour, yellow where only one word does.
function lookColor(style, color) {
  return ["#FFE100", "#FFFFFF"].includes(color.toUpperCase()) ? (["plain", "single"].includes(style) ? "#FFFFFF" : "#FFE100") : color;
}

// A form for a brief. value() reads it back. inClips: lengths are asked per clip, elsewhere.
// Its four parts go into the boxes of `into`, or below each other in `root`.
function briefForm(root, prefs, start, inClips = false, into = null) {
  let look;
  if (!into) {
    root.innerHTML = `<section class="part"><h3>Cut</h3><div data-p="cut"></div></section><section class="part"><h3>Pictures and music</h3><div data-p="visuals"></div></section>
      <section class="part"><h3>Captions</h3><div data-p="captions"></div></section><section class="part"><h3>In your own words</h3><div data-p="prompt"></div></section>`;
    into = Object.fromEntries([...root.querySelectorAll("[data-p]")].map(el => [el.dataset.p, el]));
  }
  const boxes = Object.values(into);
  const f = name => { for (const b of boxes) { const el = b.querySelector(`[data-f="${name}"]`); if (el) return el; } };
  const val = name => f(name).dataset.v ?? f(name).value;
  function draw(b) {
    look = { ...b.look };
    const len = b.length !== "target" ? b.length : LENGTHS.some(([v]) => v === String(b.target_s)) ? String(b.target_s) : "custom", db = String(b.music_db);
    into.cut.innerHTML = `
      <div class="field" ${inClips ? "hidden" : ""}><span>How long should it be?</span>${seg("length", LENGTHS, len)}
        <label class="chk" data-custom ${len === "custom" ? "" : "hidden"}>About <input type="number" data-f="target_s" min="10" max="1800" value="${b.target_s}"> seconds</label></div>
      <div class="field"><span>Pauses between words</span>${seg("pace", PACES, b.pace)}</div>
      <label class="check"><input type="checkbox" data-f="reduce_echo" ${b.reduce_echo ? "checked" : ""}><span>Reduce echo in my voice<small>For recordings without a microphone near your mouth.</small></span></label>
      <label class="check"><input type="checkbox" data-f="check_cut" ${b.check_cut ? "checked" : ""}><span>Let me check the cut first<small>Stops before images, zooms and music are added.</small></span></label>`;
    into.captions.innerHTML = `<div data-looks>${lookPicker(look)}</div>`;
    into.visuals.innerHTML = `
      <div class="field"><span>Pop-up images<small>Logos and photos of what you talk about</small></span>${seg("images", AMOUNTS, b.images)}</div>
      <div class="field"><span>Zooms<small>The camera moves closer on strong lines</small></span>${seg("zooms", AMOUNTS, b.zooms)}</div>
      <div class="field"><span>Reactions in calls<small>Cuts to people laughing or reacting, or to everyone</small></span>${seg("camera", AMOUNTS, b.camera)}</div>
      <div class="field"><span>Sound effects<small>From your Sounds page, on pictures coming in and strong moments</small></span>${seg("sounds", AMOUNTS, b.sounds)}</div>
      <div class="field"><span>Music</span><div class="row"><select data-f="music" aria-label="Music">${opts([["auto", "AI picks a song"], ["off", "No music"], ...prefs.tracks.map(t => [t.file, t.title])], b.music)}</select>
        <span data-hear ${["auto", "off"].includes(b.music) ? "hidden" : ""}>${songButton(b.music)}</span></div></div>
      <div class="field"><span>How loud the music is</span>${seg("music_db", [...LEVELS, ...(LEVELS.some(([v]) => v === db) ? [] : [[db, db + " dB (yours)"]])], db)}</div>`;
    into.prompt.innerHTML = `
      <textarea data-f="prompt" rows="5" maxlength="2000" aria-label="What the AI should know" placeholder='${inClips ? 'e.g. "make clips from the funny arguments, skip everything about school"'
        : 'e.g. "focus on the Unity part, skip the Blender rant, make it punchy"'}'>${esc(b.prompt)}</textarea>`;
  }
  into.captions.onclick = e => {
    const k = e.target.closest("[data-look]"), t = e.target.closest("[data-font]"); if (!k && !t) return;
    look = k ? { ...look, style: k.dataset.look, color: lookColor(k.dataset.look, look.color) } : { ...look, font: t.dataset.font };
    drawLook(into.captions.querySelector("[data-looks]"), look);
  };
  into.captions.onchange = e => {
    if (LOOK_FIELDS.includes(e.target.dataset.f)) { look = { ...look, [e.target.dataset.f]: lookValue(e.target) }; drawLook(into.captions.querySelector("[data-looks]"), look); }
  };
  into.cut.onchange = e => { if (e.target.dataset.f === "length") into.cut.querySelector("[data-custom]").hidden = e.target.dataset.v !== "custom"; };
  into.visuals.onchange = e => {
    if (e.target.dataset.f !== "music") return;
    const hear = into.visuals.querySelector("[data-hear]"), v = e.target.value;
    hear.hidden = ["auto", "off"].includes(v); hear.innerHTML = songButton(v); Song.paint();
  };
  draw(start);
  fontsReady.then(() => drawLook(into.captions.querySelector("[data-looks]"), look));
  return {
    set: draw,
    value() {
      const len = val("length"), target = len === "custom" ? +f("target_s").value || 60 : +len || 60;
      return { length: ["keep", "tighten"].includes(len) ? len : "target", target_s: Math.max(10, Math.min(1800, Math.round(target))),
               pace: val("pace"), zooms: val("zooms"), images: val("images"), camera: val("camera"), sounds: val("sounds"), music: val("music"), music_db: +val("music_db"),
               prompt: val("prompt").trim(), reduce_echo: f("reduce_echo").checked, check_cut: f("check_cut").checked,
               look: { ...look, color: look.color.toUpperCase() } };
    },
  };
}

// Captions-only mode: language, look, and anything the AI should know.
const CAPTION_LANGS = [["hinglish", "Hinglish", "yeh game bahut accha hai"], ["hindi", "हिन्दी (Hindi)", "यह game बहुत अच्छा है"], ["english", "English", "this game is really good"]];
function captionsForm(box, start, noteBox) {
  let look = { ...start.look }, lang = start.language;
  box.innerHTML = `
    <div class="langs" role="radiogroup" aria-label="Caption language">${CAPTION_LANGS.map(([v, l, d]) => `
      <button type="button" class="pick" data-lang="${v}" role="radio"><b>${l}</b><small>${d}</small></button>`).join("")}</div>
    <p class="muted">Speak in Hindi, English or a mix. Hindi speech is translated only if you choose English.</p>
    <div data-looks></div>`;
  noteBox.innerHTML = `
    <textarea data-f="prompt" rows="4" maxlength="2000" aria-label="Names or words to get right" placeholder='Names or words to get right (optional), e.g. "it is about Dune 3; names: Pattinson, Chani, Villeneuve"'>${esc(start.prompt || "")}</textarea>`;
  const draw = () => {
    drawLook(box.querySelector("[data-looks]"), look, true, lang === "hindi");
    box.querySelectorAll("[data-lang]").forEach(b => { b.classList.toggle("on", b.dataset.lang === lang); b.setAttribute("aria-checked", b.dataset.lang === lang); });
  };
  box.onclick = e => {
    const l = e.target.closest("[data-lang]"), k = e.target.closest("[data-look]"), t = e.target.closest("[data-font]");
    if (l) lang = l.dataset.lang;
    if (k) look = { ...look, style: k.dataset.look, color: lookColor(k.dataset.look, look.color) };
    if (t) look = { ...look, font: t.dataset.font };
    if (l || k || t) draw();
  };
  box.onchange = e => { const n = e.target.dataset.f; if (LOOK_FIELDS.includes(n)) { look = { ...look, [n]: lookValue(e.target) }; draw(); } };
  draw();
  fontsReady.then(draw);
  return { value: () => ({ language: lang, look: { ...look, color: look.color.toUpperCase() }, prompt: noteBox.querySelector("textarea").value.trim() }) };
}

// Clips mode: how many clips, and what each is about ("Clip 2 is about ___, about ___ long").
const AUTO_COUNT = "as many good clips as the AI finds (up to 5)";
const CLIP_LENGTHS = [["", "as long as it needs"], ["30", "30 seconds"], ["45", "45 seconds"], ["60", "1 minute"], ["90", "1½ minutes"], ["170", "just under 3 minutes"]];
function clipsForm(box, start = { count: 0, seconds: 60, wants: [] }) {
  let wants = start.wants.map(w => ({ topic: w.topic, seconds: w.seconds == null ? "" : String(w.seconds) }));
  box.innerHTML = `
    <div class="fill">Make <select data-c="count">${opts([["0", AUTO_COUNT], ...Array.from({ length: 10 }, (_, i) => [String(i + 1), `${i + 1} clip${i ? "s" : ""}`])], String(start.count))}</select>
      <span>each about</span> <select data-c="seconds">${opts(CLIP_LENGTHS, start.seconds == null ? "" : String(start.seconds))}</select></div>
    <div data-rows></div>
    <button type="button" data-add>${icon("plus")} Name a topic</button>`;
  const rows = box.querySelector("[data-rows]"), count = box.querySelector('[data-c="count"]');
  function draw() {
    rows.innerHTML = wants.map((w, i) => `<div class="fill" data-i="${i}"><span>Clip ${i + 1} is about</span>
      <input data-w="topic" maxlength="300" value="${esc(w.topic)}" placeholder="${i ? "leave empty and the AI picks" : "e.g. why Unity is better than Unreal"}">
      <select data-w="seconds" title="Length of this clip">${opts([["same", "same length"], ...CLIP_LENGTHS.slice(1)], w.seconds || "same")}</select>
      <button type="button" class="x" data-rm title="Remove this line" aria-label="Remove this line">${icon("x")}</button></div>`).join("");
    box.querySelector("[data-add]").hidden = wants.length >= 10;
    count.options[0].textContent = !wants.length ? AUTO_COUNT : wants.length < 5 ? "every topic below, plus the AI's picks (5 in total)" : "every topic below";
  }
  count.onchange = () => {   // one line per clip; lines with something in them are never thrown away
    const n = +count.value;
    while (wants.length < n) wants.push({ topic: "", seconds: "" });
    if (n) while (wants.length > n && !wants[wants.length - 1].topic.trim()) wants.pop();
    if (n && wants.length > n) count.value = String(wants.length);
    draw();
  };
  box.querySelector("[data-add]").onclick = () => {
    wants.push({ topic: "", seconds: "" });
    if (+count.value && +count.value < wants.length) count.value = String(wants.length);
    draw(); rows.lastElementChild.querySelector("input").focus();
  };
  rows.addEventListener("input", e => { const i = e.target.closest("[data-i]")?.dataset.i; if (i != null) wants[i][e.target.dataset.w] = e.target.value === "same" ? "" : e.target.value; });
  rows.addEventListener("click", e => {
    if (!e.target.closest("[data-rm]")) return;
    const was = wants.length;
    wants.splice(+e.target.closest("[data-i]").dataset.i, 1);
    if (+count.value === was && wants.length) count.value = String(wants.length);
    draw();
  });
  draw();
  return {
    value() {
      const sec = box.querySelector('[data-c="seconds"]').value;
      return { count: +count.value, seconds: sec ? +sec : null, wants: wants.map(w => ({ topic: w.topic.trim(), seconds: w.seconds ? +w.seconds : null })) };
    },
  };
}
