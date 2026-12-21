// Shared helpers for both pages.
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
