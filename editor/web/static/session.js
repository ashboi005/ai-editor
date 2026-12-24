// Clips mode: topics found in a long recording and the videos made from them.
const JOB = decodeURIComponent(location.pathname.split("/").pop());
const STEPS = [["ingest", "Reading the recording"], ["transcribe", "Transcribing"], ["topics", "AI is looking for topics"], ["cut", "Cutting out the clips"]];
let S = null, timer = null, more = null, brief = null;
document.title = `Clips · ${JOB}`;
$("#title").textContent = JOB;

async function load() {
  clearTimeout(timer);
  try { show(await api(`/api/jobs/${encodeURIComponent(JOB)}`)); }
  catch (e) { $("#info").textContent = e.message; timer = setTimeout(load, 4000); }
}

// More clips can line up while others are being cut out, but not while topics are being looked for.
const canMake = () => S.session.has_recording && (!BUSY.has(S.status.state) || /^(cut|make)/.test(S.status.stage || ""));

function card(t) {
  const c = t.child, st = c?.status.state, busy = c && BUSY.has(st);
  const state = t.waiting ? `<span class="pill queued">Waiting to be cut out</span>` : !c ? "" : `<span class="pill ${esc(st)}">${esc(busy ? c.status.message || st : c.status.awaiting && st === "ready" ? "check the cut" : st)}</span>`;
  const text = `<b>${esc(t.title)}</b> <span class="muted small">${t.target ? `aiming for ${fmtTime(t.target)}, ` : ""}from ${fmtTime(t.seconds)} of talk at ${esc(t.times.slice(0, 5).join(", "))}${t.times.length > 5 ? ` and ${t.times.length - 5} more` : ""}</span>
    <div>${esc(t.about)}</div><details><summary class="muted small">What's said</summary><div class="small">${esc(t.text)}${t.text.length >= 600 ? "…" : ""}</div></details>`;
  return `<div class="topic"><div class="grow">${text}</div><div class="side">${state}
    ${c ? `<a class="button ${st === "ready" ? "primary" : ""}" href="/job/${encodeURIComponent(c.id)}">Open</a>`
        : t.waiting ? "" : `<button data-make="${esc(t.id)}" ${canMake() ? "" : "disabled"}>Make this clip</button>`}</div></div>`;
}

let shown = "";
function show(s) {
  S = s;
  const st = s.status.state, ss = s.session, busy = BUSY.has(st);
  $("#pill").className = "pill " + st; $("#pill").textContent = busy ? s.status.message || st : st;
  $("#info").textContent = [ss.duration ? `${fmtTime(ss.duration)} recording` : "", st === "error" ? "" : ss.summary].filter(Boolean).join(" · ");
  const at = STEPS.findIndex(([k]) => k === s.status.stage);
  $("#stages").innerHTML = busy && !/^make/.test(s.status.stage || "") ? `<div class="stages">${STEPS.map(([k, l], i) => `<div class="stage ${i < at ? "done" : i === at ? "active" : ""}">${i < at ? "✓" : i === at ? "●" : "○"} ${l}</div>`).join("")}</div>` : "";
  $("#notes").innerHTML = (st === "error" || (!busy && !ss.topics.some(t => t.child)) ? `<div class="warn">${esc(s.status.message)}</div>` : "")
    + ss.notes.map(n => `<div class="warn">${esc(n)}</div>`).join("");
  const key = JSON.stringify([ss.topics, canMake()]);
  if (key !== shown) {      // keep opened "What's said" boxes open while nothing changed
    shown = key;
    const made = ss.topics.filter(t => t.child || t.waiting), others = ss.topics.filter(t => !t.child && !t.waiting);
    $("#made").innerHTML = made.map(card).join("");
    $("#others").innerHTML = others.map(card).join("");
    $("#otherbox").hidden = !others.length;
  }
  const can = ss.duration > 0 && ss.has_recording && s.clips;
  $("#morebox").hidden = !can; $("#bfind").disabled = busy;
  if (can && !more) {
    more = clipsForm($("#clipsform"), { count: 0, seconds: ss.request.seconds, wants: [] });
    api("/api/prefs").then(p => { brief = briefForm($("#brief"), p, { ...ss.request.brief, prompt: "" }, true); });
  }
  $("#cleanup").disabled = busy || !ss.has_recording; $("#del").disabled = busy;
  showDisk();
  if (busy || ss.topics.some(t => t.waiting || t.child && BUSY.has(t.child.status.state))) timer = setTimeout(load, 2500);
}

const call = async (path, json) => {
  try { show(await api(path, { json: json ?? {} })); clearTimeout(timer); timer = setTimeout(load, 1500); } catch (e) { alert(e.message); }
};
document.addEventListener("click", e => { const id = e.target.dataset?.make; if (id) { e.target.disabled = true; call(`/api/sessions/${encodeURIComponent(JOB)}/make/${id}`); } });
$("#bfind").onclick = () => { if (brief) { scrollTo({ top: 0, behavior: "smooth" }); call(`/api/sessions/${encodeURIComponent(JOB)}/find`, { ...more.value(), brief: brief.value() }); } };
$("#cleanup").onclick = async () => {
  if (!confirm("Delete the long recording? Clips you already made stay, but you can't make more from it.")) return;
  try { await api(`/api/jobs/${encodeURIComponent(JOB)}/cleanup`, { json: {} }); load(); } catch (e) { alert(e.message); }
};
$("#del").onclick = async () => {
  if (!confirm("Remove this recording and its list of topics? Clips you already made stay.")) return;
  try { await api(`/api/jobs/${encodeURIComponent(JOB)}`, { method: "DELETE" }); location.href = "/"; } catch (e) { alert(e.message); }
};
load();
