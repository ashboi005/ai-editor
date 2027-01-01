// Timeline mode: the edit as tracks you can drag, with an instant view that plays the source clips
// themselves (no render needed). Loaded before job.js; shares S, sel, kept, mutate... with it.
const TL = (() => {
  const box = $("#tracks"), inner = $("#tlin"), stage = $("#stage"), tip = $("#tltip");
  let on = false, D = null, pick = null, px = 0, media = {}, gaps = [], drag = null, asked = new Set(), dry = false;
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const frame = v => Math.round(v * D.fps) / D.fps;
  const secs = v => v.toFixed(v < 10 ? 1 : 0) + " s";
  const dur = b => b.e - b.s;
  const clock = v => `${Math.floor(v / 60)}:${String(Math.floor(v % 60)).padStart(2, "0")}.${Math.floor(v * 10 % 10)}`;

  // ================================================================ the instant view
  const P = (() => {
    let [A, B] = stage.querySelectorAll(".lface video");
    const M = stage.querySelector(".lmedia video"), I = stage.querySelector(".lmedia img");
    const cams = { face: stage.querySelector(".lface .cam"), media: stage.querySelector(".lmedia .cam") };
    const music = new Audio(), fx = {};
    let fxT = 0;          // sound effects that start after this are still to come
    let t = 0, i = 0, playing = false, listen = null, capKey = "", cardEls = {};

    const url = c => media[c]?.video || D.clips[c].url;
    function cue(el, clip, s) {
      const u = url(clip);
      if (el.dataset.src !== u) { el.dataset.src = u; el.src = u; el.next = null; el.currentTime = s; return; }
      if (el.seeking) el.next = s; else if (Math.abs(el.currentTime - s) > 0.004) el.currentTime = s;
    }
    for (const el of [A, B, M]) el.addEventListener("seeked", () => {
      if (el.next != null) { const s = el.next; el.next = null; el.currentTime = s; } else paint();
    });
    for (const el of [A, B]) {
      el.addEventListener("timeupdate", () => { if (el === A) step(); });     // when the tab is in the background
      el.addEventListener("loadeddata", () => paint());
      el.addEventListener("playing", () => { if (el === B && early > 1) warm = clamp(warm * 0.6 + 0.4 * (performance.now() - early) / 1000, 0.02, 0.3); });
    }
    I.addEventListener("load", () => paint());

    const runAt = v => { let k = 0; D.runs.forEach((r, n) => { if (r.t <= v + 1e-4) k = n; }); return k; };
    const srcOf = v => { const r = D.runs[runAt(v)]; return { clip: r.clip, s: clamp(r.s + v - r.t, r.s, r.e) }; };
    // Where a moment of a clip is in the video now; if it was cut, where the video goes on after it.
    function outOf(clip, s) {
      for (const r of D.runs) if (r.clip === clip) { if (s < r.s) return r.t; if (s <= r.e) return r.t + s - r.s; }
      const last = D.runs.filter(r => r.clip === clip).pop();
      return last ? last.t + dur(last) : 0;
    }
    function face() { A.classList.add("on"); B.classList.remove("on"); }
    function cueNext() { const r = D.runs[i + 1]; if (r) cue(B, r.clip, r.s); early = 0; }
    // A paused video needs a moment to get going, so the next piece starts (silently) that much early.
    let early = 0, warm = 0.12;
    function syncMusic(force) {
      const m = D.music;
      if (!m) { music.pause(); return; }
      if (music.dataset.src !== m.url) { music.dataset.src = m.url; music.src = m.url; music.loop = true; }
      music.volume = clamp(m.volume, 0, 1);
      const len = music.duration || 0, want = len ? (m.offset + t) % len : m.offset + t;
      if (force || Math.abs(music.currentTime - want) > 0.35) music.currentTime = want;
      if (playing && !listen) { if (music.paused) music.play().catch(() => {}); } else music.pause();
    }
    const hush = () => Object.values(fx).forEach(a => a.pause());
    function effects() {
      if (listen) return;
      for (const s of D.sounds || []) if (s.t > fxT - 1e-4 && s.t <= t && t - s.t < 0.5) {
        const a = fx[s.id]; if (!a) continue;
        a.volume = clamp(s.volume, 0, 1); a.currentTime = s.skip + t - s.t; a.play().catch(() => {});
      }
      fxT = Math.max(t, fxT) + 2e-4;
    }
    function seek(v) {
      if (!D?.runs.length) return;
      hush();
      listen = null;
      fxT = t = clamp(v, 0, D.length); i = runAt(t);
      const r = D.runs[i];
      cue(A, r.clip, clamp(r.s + t - r.t, r.s, r.e - 0.5 / D.fps) + 0.002); face();
      if (playing) { cueNext(); syncMusic(true); }
      paint();
    }
    function play() {
      if (!D?.runs.length) return;
      if (t > D.length - 0.06) seek(0); else if (!playing) seek(t);
      playing = true;
      A.play().catch(() => pause());
      // Browsers only let a video start by itself later on if a click started it once.
      const el = B; el.muted = true;
      el.play().then(() => { if (el === B) el.pause(); el.muted = false; if (el === B) cueNext(); }).catch(() => { el.muted = false; });
      syncMusic(true); button(); requestAnimationFrame(loop);
    }
    function pause() { playing = false; listen = null; A.pause(); B.pause(); B.muted = A.muted = false; M.pause(); music.pause(); hush(); button(); }
    function button() { $("#tlplay").innerHTML = icon(playing ? "pause" : "play"); $("#tlplay").setAttribute("aria-label", playing ? "Pause" : "Play"); $("#tlplay").title = playing ? "Pause (Space)" : "Play (Space)"; }
    function loop() { step(); if (playing) requestAnimationFrame(loop); }
    function step() {
      if (!playing || !D) return;
      if (listen) {
        if (!A.seeking && A.currentTime >= listen.e - 0.02) { const back = listen.back; pause(); seek(back); }
        return;
      }
      const r = D.runs[i];
      if (!r) return pause();
      if (!A.seeking && A.readyState > 1) {
        t = clamp(r.t + A.currentTime - r.s, r.t, r.t + dur(r));
        if (!early && D.runs[i + 1] && A.currentTime >= r.e - 0.02 - warm && dur(r) > warm && !B.seeking) {
          early = performance.now(); B.muted = true; B.play().catch(() => {});
        }
        if (A.currentTime >= r.e - 0.02 || A.ended) {
          if (i + 1 >= D.runs.length) { t = D.length; pause(); paint(); return; }
          i++;
          const n = D.runs[i], old = A;
          [A, B] = [B, A];
          if (A.dataset.src !== url(n.clip) || (!A.seeking && Math.abs(A.currentTime - n.s) > 0.12)) cue(A, n.clip, n.s);
          A.muted = false; A.play().catch(() => {}); old.pause(); face(); cueNext(); syncMusic();
          t = clamp(n.t + A.currentTime - n.s, n.t, n.t + dur(n));
        }
      }
      effects(); paint(); follow();
    }
    // Hear a stretch that was cut out, without bringing it back.
    function audition(g) {
      pause(); cue(A, g.clip, g.s); face();
      listen = { e: g.e, back: t }; playing = true;
      A.play().catch(() => pause()); button(); requestAnimationFrame(loop);
    }
    function peek(clip, s) { if (playing) pause(); cue(A, clip, s); face(); }

    // Same curves as Zoom.level() in zoom.py.
    function level(z, n) {
      const f = D.fps, last = z.frames - 1, ease = x => x * x * (3 - 2 * x);
      n = clamp(n, 0, last);
      if (z.style === "smooth") {
        const a = Math.max(1, Math.min(0.5 * f, 0.45 * z.frames)), o = Math.max(1, Math.min(0.45 * f, 0.4 * z.frames));
        const up = z.begin + (z.z - z.begin) * ease(Math.min(1, (n + 1) / a));
        return z.stay ? up : up + (1 - up) * ease(Math.max(0, (n - (last - o)) / o));
      }
      let k = 1;
      if (z.style === "impact") {
        const e = Math.min(1, (n + 1) / (0.24 * f)) - 1;
        k = 1 + 2.3 * e ** 3 + 1.3 * e ** 2;
        if (z.frames >= 0.9 * f) k *= 1 - ease(Math.max(0, (n - (last - 0.22 * f)) / (0.22 * f)));
      } else if (z.style === "slow_in") k = n / Math.max(1, last);
      else if (z.style === "slow_out") k = 1 - n / Math.max(1, last);
      return 1 + (z.z - 1) * k;
    }
    // How the source picture lies on the screen at this moment: position and size as fractions of
    // the area it is shown in, and the part of it that is visible (source pixels).
    function lie(cw, ch, aw, ah, fit, v) {
      const s = v || { x: 0, y: 0, w: cw, h: ch }, k = (fit ? Math.min : Math.max)(aw / s.w, ah / s.h);
      return { l: ((aw - s.w * k) / 2 - s.x * k) / aw, t: ((ah - s.h * k) / 2 - s.y * k) / ah, w: cw * k / aw, h: ch * k / ah, s };
    }
    const LAID = ["left", "top", "right", "bottom", "width", "height", "objectFit", "clipPath"];
    function crop(el, cam, c, v) {
      const key = v ? [v.x, v.y, v.w, v.h, v.fit, cam.clientWidth, cam.clientHeight].join() : "";
      if ((el.dataset.view || "") === key) return;
      el.dataset.view = key;
      if (!v) { LAID.forEach(k => { el.style[k] = ""; }); return; }
      const g = lie(c.w, c.h, cam.clientWidth, cam.clientHeight, v.fit, v), pc = x => (x * 100).toFixed(3) + "%";
      Object.assign(el.style, { left: pc(g.l), top: pc(g.t), right: "auto", bottom: "auto", width: pc(g.w), height: pc(g.h), objectFit: "fill",
        clipPath: `inset(${pc(v.y / c.h)} ${pc(1 - (v.x + v.w) / c.w)} ${pc(1 - (v.y + v.h) / c.h)} ${pc(v.x / c.w)})` });
    }
    const viewAt = v => drawing?.whole ? null : D.views.find(x => v >= x.t - 1e-4 && v < x.te - 1e-4);
    const blur = (cam, el, w, h, ratio, s) => {
      const c = cam.querySelector("canvas"), g = c.getContext("2d");
      c.height = Math.round(36 / ratio);
      if (!w || !h) return;
      if (s) {       // only this part of the picture
        const m = Math.max(c.width / s.w, c.height / s.h);
        try { g.drawImage(el, s.x, s.y, s.w, s.h, (c.width - s.w * m) / 2, (c.height - s.h * m) / 2, s.w * m, s.h * m); } catch { /* not loaded yet */ }
        return;
      }
      const k = Math.max(c.width / w, c.height / h);
      try { g.drawImage(el, (c.width - w * k) / 2, (c.height - h * k) / 2, w * k, h * k); } catch { /* not loaded yet */ }
    };
    function paint() {
      if (!D?.runs.length || !on) return;
      const seg = D.segs.find(s => t >= s.t - 1e-4 && t < s.te - 1e-4), mc = seg && D.clips[seg.media];
      const lay = mc && !drawing?.whole ? seg.layout : "face", talk = D.clips[D.runs[i].clip];
      stage.dataset.lay = lay;
      const v = viewAt(t), fit = v ? v.fit : drawing?.whole || (lay === "face" && talk.frame !== "fill");
      cams.face.classList.toggle("fit", !!fit);
      crop(A, cams.face, talk, v);
      if (fit) {
        const m = v && A.videoWidth / talk.w;
        blur(cams.face, A, A.videoWidth, A.videoHeight, cams.face.clientWidth / cams.face.clientHeight || 9 / 16, v && { x: v.x * m, y: v.y * m, w: v.w * m, h: v.h * m });
      }
      const z = drawing ? 1 : seg?.zoom ? level(seg.zoom, Math.round((t - seg.t) * D.fps)) : 1;
      const aim = seg?.zoom ? `${seg.zoom.fx * 100}% ${seg.zoom.fy * 100}%` : "50% 50%";
      for (const [k, cam] of Object.entries(cams)) {
        const mine = (k === "face") === (lay === "face");
        cam.style.transform = mine && z !== 1 ? `scale(${z.toFixed(4)})` : ""; cam.style.transformOrigin = aim;
      }
      if (lay !== "face") {
        const still = mc.role === "still", mfit = lay !== "cutaway" || mc.frame === "fitblur";
        I.hidden = !still; M.hidden = still;
        cams.media.classList.toggle("fit", mfit);
        if (still) { if (I.dataset.src !== mc.url) { I.dataset.src = mc.url; I.src = mc.url; } M.pause(); }
        else {
          const want = clamp(seg.sync != null ? srcOf(t).s + seg.sync : mc.pool ? (seg.media_start + t - seg.t) % mc.duration : seg.media_start + t - seg.t, 0, mc.duration - 0.05);
          if (!playing || M.paused || Math.abs(M.currentTime - want) > 0.2) cue(M, seg.media, want);
          if (playing && M.paused) M.play().catch(() => {}); else if (!playing) M.pause();
        }
        const el = still ? I : M;
        if (mfit) blur(cams.media, el, still ? I.naturalWidth : M.videoWidth, still ? I.naturalHeight : M.videoHeight, lay === "split" ? 9 / 8.8 : 9 / 16);
      } else M.pause();
      for (const c of D.cards) {
        const el = cardEls[c.id], up = t >= c.t && t < c.te;
        if (el) { el.hidden = !up; if (up) el.style.opacity = clamp(Math.min((t - c.t) / 0.18, (c.te - t) / 0.18), playing ? 0 : 0.35, 1); }
      }
      caption(); $("#lhook").hidden = !D.hook || t >= D.hook.te;
      $("#tltime").textContent = `${clock(t)} / ${clock(D.length)}`;
      $("#head").style.transform = `translateX(${t * px}px)`;
    }
    function caption() {
      const c = D.caps, n = c.lines.findIndex(l => t >= l.t && t < l.te), l = c.lines[n];
      let w = -1;
      if (l) l.w.forEach((x, k) => { if (k === 0 || t >= x.t) w = k; });
      const key = `${D.version}/${n}/${w}`;
      if (key === capKey) return;
      capKey = key;
      const size = l ? c.em * l.k * 100 : 0, all = ["plain", "single"].includes(c.style);
      $("#lcap").innerHTML = !l ? "" : l.w.map((x, k) => {
        const now = !all && k === w, unseen = c.style === "pop" && k > w;
        return `<span style="font-size:${(size * (now ? c.big : 1)).toFixed(3)}cqw;${now || all ? `color:${esc(c.color)};` : ""}${unseen ? "opacity:0" : ""}">${esc(x.x)}</span>`;
      }).join(" ");
    }
    function setup() {       // new data: rebuild what doesn't change from frame to frame
      capKey = "";
      const c = D.caps, layer = $("#lcards");
      $("#lcap").style.cssText = `top:${c.y * 100}%;-webkit-text-stroke-width:${c.outline * 200}cqw${c.font ? `;font-family:"${c.font}","Arial Black",Arial,sans-serif` : ""}`;
      $("#lhook").style.fontFamily = c.font ? `"${c.font}","Arial Black",Arial,sans-serif` : ""; $("#lhook").style.textTransform = c.caps === false ? "none" : "";
      $("#lhook").textContent = D.hook?.text || "";
      $("#lhook").style.fontSize = (D.hook?.em || 0) * 100 + "cqw";
      const old = cardEls; cardEls = {};
      for (const k of D.cards) {
        const el = old[k.id]?.dataset.src === k.url ? old[k.id] : Object.assign(new Image(), { src: k.url, alt: "" });
        el.dataset.src = k.url; el.hidden = true;
        const size = () => { el.style.width = el.naturalWidth * k.scale * 100 + "%"; el.style.top = k.y * 100 + "%"; };
        el.onload = size; if (el.complete) size();
        cardEls[k.id] = el;
      }
      layer.replaceChildren(...Object.values(cardEls));
      if (!D.music) music.pause();
      for (const id of Object.keys(fx)) if (!D.sounds.some(s => s.id === id)) { fx[id].pause(); delete fx[id]; }
      for (const s of D.sounds) if (fx[s.id]?.dataset.src !== s.url) { fx[s.id]?.pause(); fx[s.id] = new Audio(s.url); fx[s.id].dataset.src = s.url; fx[s.id].preload = "auto"; }
    }
    // ---- drawing a box on the picture: where to zoom, or where someone is
    let drawing = null;
    const sheet = $("#ldraw"), mark = sheet.firstElementChild;
    function draw(o) {
      pause(); drawing = { ...o, a: null }; sheet.hidden = false; mark.hidden = true; $("#lstate").textContent = o.text; paint();
    }
    function stopDraw() { if (!drawing) return; drawing = null; sheet.hidden = true; $("#lstate").textContent = ""; paint(); }
    // Where a point of the stage is in the source picture, as fractions of it.
    function source(x, y) {
      const seg = drawing.whole ? null : D.segs.find(s => t >= s.t - 1e-4 && t < s.te - 1e-4), mc = seg && seg.layout !== "face" && D.clips[seg.media];
      const W = stage.clientWidth, H = stage.clientHeight, ah = mc && seg.layout === "split" ? H * 0.55 : H;
      const c = mc || D.clips[D.runs[i].clip], v = mc ? null : viewAt(t);
      const g = lie(c.w, c.h, W, ah, mc ? seg.layout !== "cutaway" || c.frame === "fitblur" : v ? v.fit : drawing.whole || c.frame !== "fill", v), s = g.s;
      return [clamp((x / W - g.l) / g.w, s.x / c.w, (s.x + s.w) / c.w), clamp((y / ah - g.t) / g.h, s.y / c.h, (s.y + s.h) / c.h)];
    }
    const spot = e => { const r = stage.getBoundingClientRect(); return [clamp(e.clientX - r.left, 0, r.width), clamp(e.clientY - r.top, 0, r.height)]; };
    sheet.addEventListener("pointerdown", e => { if (!drawing || e.button) return; e.preventDefault(); drawing.a = drawing.b = spot(e); try { sheet.setPointerCapture(e.pointerId); } catch { /* gone */ } });
    sheet.addEventListener("pointermove", e => {
      if (!drawing?.a) return;
      const [x, y] = drawing.a, [p, q] = drawing.b = spot(e);
      mark.hidden = false; mark.style.cssText = `left:${Math.min(x, p)}px;top:${Math.min(y, q)}px;width:${Math.abs(p - x)}px;height:${Math.abs(q - y)}px`;
    });
    sheet.addEventListener("pointerup", () => {
      if (!drawing?.a) return;
      const { a, b, done } = drawing;
      if (Math.abs(a[0] - b[0]) < 6 || Math.abs(a[1] - b[1]) < 6) { drawing.a = null; mark.hidden = true; return; }   // a click, not a box
      const p = source(Math.min(a[0], b[0]), Math.min(a[1], b[1])), q = source(Math.max(a[0], b[0]), Math.max(a[1], b[1])), clip = D.runs[i].clip;
      stopDraw(); done([p[0], p[1], q[0] - p[0], q[1] - p[1]], clip);
    });
    return { draw, stopDraw, get drawing() { return !!drawing; }, seek, play, pause, toggle: () => playing ? pause() : play(), audition, peek, srcOf, outOf, setup, level, paint,
             get t() { return t; }, get playing() { return playing; } };
  })();

  // ================================================================ data
  function update() {
    if (!on) return;
    const ready = !!S.timeline;
    $("#tlwait").hidden = ready;
    if (!ready) {
      $("#tlwait").textContent = S.status.state === "archived" ? "The video files of this edit were deleted." :
        S.status.state === "error" ? "Processing failed. See the message above." : `${S.status.message || "Working on it"}…`;
      return;
    }
    if (D && D.version === S.timeline.version && D.length === S.timeline.length) return;
    const at = D?.runs.length ? P.srcOf(P.t) : null, was = P.playing;
    D = S.timeline;
    if (D) D.sounds ||= [];      // the page is newer than the editor that is still running
    if (!px) px = Math.max(fitPx(), 40);      // close enough to grab things; Fit shows it all
    if (pick && !exists(pick)) pick = null;
    P.setup(); draw(); inspector(true);
    P.seek(at && D.clips[at.clip] ? P.outOf(at.clip, at.s) : P.t);
    if (was && !P.playing) P.play();
    prepare();
  }
  async function prepare() {
    if (!!D.dry !== dry) { dry = !!D.dry; asked.clear(); media = {}; }     // the same clips with another sound
    const need = [...new Set([...D.runs.map(r => r.clip), ...D.segs.map(s => s.media).filter(Boolean)])]
      .filter(c => !asked.has(c) && D.clips[c]?.role !== "still");
    if (!need.length) return;
    need.forEach(c => asked.add(c));
    $("#lstate").textContent = "Getting smooth playback ready…";
    for (const c of need) {
      try {
        const m = await api(`/api/jobs/${encodeURIComponent(JOB)}/live/${encodeURIComponent(c)}`);
        m.img = new Image(); m.img.onload = () => D && draw(); m.img.src = m.strip;
        media[c] = m;
      } catch (e) { asked.delete(c); showBanner(`Timeline pictures: ${e.message}`, true); }
    }
    $("#lstate").textContent = "";
    if (D && !P.playing) { draw(); P.seek(P.t); }
  }
  const exists = p => p.type === "seg" ? S.segments.some(s => s.id === p.id) : p.type === "card" ? S.overlays.some(o => o.id === p.id)
    : p.type === "block" ? !!blockBy(p) : p.type === "gap" ? !!gapBy(p) : p.type === "sound" ? D.sounds.some(s => s.id === p.id) : p.type === "hook" ? !!S.plan.hook_text : true;
  // Pieces and gaps have no ids: they are found again by where they start in the clip.
  const near = (a, b) => Math.abs(a - b) < 0.02;
  const blockBy = p => D.blocks.find(b => b.clip === p.clip && (near(b.s, p.s) || near(b.e, p.e)));
  const gapBy = p => findGaps().find(g => g.clip === p.clip && near(g.s, p.s) && near(g.e, p.e));
  const wordsIn = (clip, a, b) => S.words.filter(w => w.clip === clip && D.src[w.id] && (D.src[w.id][0] + D.src[w.id][1]) / 2 >= a && (D.src[w.id][0] + D.src[w.id][1]) / 2 < b);
  // ---------------------------------------------------------------- zooming on things, marking people
  async function ready() { if (!on) { show(true); await load(); } return on && !!D?.runs.length; }
  async function drawZoom(ids, style = "smooth") {
    if (!await ready()) return;
    ids = ids.filter(i => S.words[i] && !S.words[i].cut);
    if (!ids.length) return;
    const a = S.words[ids[0]], z = S.words[ids[ids.length - 1]];
    if (P.t < a.t || P.t > z.te) P.seek((a.t + z.te) / 2);
    P.draw({ text: "Drag a box around what to zoom in on. Esc cancels.", done: async box => {
      const r = await post("/zoom", { from_word: ids[0], to_word: ids[ids.length - 1], style, box });
      const s = r && S.segments.find(s => s.from_word <= ids[0] && s.to_word >= ids[0]);
      if (s) choose({ type: "seg", id: s.id }, spanWords(s.from_word, s.to_word));
    } });
  }
  async function drawPlace(pid) {
    if (!await ready()) return;
    const w = kept.find(w => w.who === pid);
    if (w) P.seek(w.t + 0.05);
    P.draw({ whole: true, text: `Drag a box around ${personName(pid)}. Esc cancels.`, done: (box, clip) => post(`/people/${encodeURIComponent(pid)}`, { clip, box }) });
  }
  async function drawFraming(clip) {
    if (!await ready()) return;
    P.draw({ whole: true, text: "Drag a box around what should be visible, with your face in it. Esc cancels.", done: box => post("/framing", { kind: "box", clip, at: P.t, box }) });
  }
  const say = (ws, max = 14) => ws.slice(0, max).map(w => w.display || w.text).join(" ") + (ws.length > max ? " …" : "");

  function findGaps() {
    const out = [];
    D.blocks.forEach((b, i) => {
      const prev = D.blocks[i - 1]?.clip === b.clip ? D.blocks[i - 1] : null, next = D.blocks[i + 1];
      const from = prev ? prev.e : 0;
      if (b.s - from > 0.5 / D.fps) out.push({ at: b.t, clip: b.clip, s: from, e: b.s });
      else if (prev) out.push({ at: b.t, clip: b.clip, s: b.s, e: b.s, joint: true });
      const end = D.clips[b.clip].duration;
      if (next?.clip !== b.clip && end - b.e > 0.1) out.push({ at: b.t + dur(b), clip: b.clip, s: b.e, e: end, tail: true });
    });
    return out;
  }

  // ================================================================ drawing
  const fitPx = () => Math.max(4, (box.clientWidth - 30) / Math.max(1, D.length));
  const at = (a, b) => `left:${(a * px).toFixed(1)}px;width:${Math.max(3, (b - a) * px - 1).toFixed(1)}px`;
  function curve(z, w) {
    const n = Math.min(60, Math.max(8, Math.round(w / 4))), top = Math.max(z.z, z.begin, 1.3) - 1;
    let d = "M0,30";
    for (let k = 0; k <= n; k++) d += ` L${(k / n * 100).toFixed(1)},${(30 - 24 * (P.level(z, k / n * (z.frames - 1)) - 1) / top).toFixed(1)}`;
    return `<svg viewBox="0 0 100 30" preserveAspectRatio="none"><path d="${d} L100,30 Z"/></svg>`;
  }
  function draw() {
    if (!D || drag) return;
    gaps = findGaps();
    inner.style.width = D.length * px + 24 + "px";
    const steps = [0.5, 1, 2, 5, 10, 15, 30, 60, 120], gap = steps.find(s => s * px >= 64) || 300;
    let ticks = "";
    for (let s = 0; s <= D.length; s += gap) ticks += `<span style="left:${s * px}px">${gap < 1 ? s.toFixed(1) : fmtTime(s)}</span>`;
    $("#lruler").innerHTML = ticks;
    const H = '<i class="h l" data-edge="l"></i><i class="h r" data-edge="r"></i>';
    const filmed = D.segs.filter(s => s.layout !== "face" && D.clips[s.media]);      // your images and b-roll have a row of their own
    $("#tl").classList.toggle("nomed", !filmed.length);
    $("#lmed").innerHTML = filmed.map(s => {
      const c = D.clips[s.media], file = (S.clips.find(x => x.id === s.media)?.name || s.media).replace(/\.\w{2,4}$/, "");
      const how = { cutaway: "Full screen", split: "Split", bubble: "With your face" }[s.layout];
      return `<div class="ti med l-${s.layout} ${c.role === "still" ? "" : "film"}" data-seg="${esc(s.id)}" style="${at(s.t, s.te)}" title="${esc(`${how}: ${file}`)}">
        ${c.role === "still" ? `<img src="${esc(c.url)}" alt="" draggable="false">` : "<canvas></canvas>"}<b>${esc(s.media)} ${how}<small>${esc(file)}</small></b>${H}</div>`;
    }).join("");
    $("#lzoom").innerHTML = D.segs.filter(s => !filmed.includes(s)).map(s => {
      const src = S.segments.find(x => x.id === s.id), name = (s.layout === "face" ? "" : LAYOUT_NAMES[s.layout] + " ") + (src.show ? `shows ${personName(src.show)} ` : "");
      return `<div class="ti l-${s.layout}" data-seg="${esc(s.id)}" style="${at(s.t, s.te)}" title="${esc(name + (s.zoom ? `zoom ×${s.zoom.z.toFixed(2)}, ${ZOOM_NAMES[s.zoom.style]}` : ""))}">
        ${s.zoom ? curve(s.zoom, (s.te - s.t) * px) : ""}<b>${esc(name)}${s.zoom ? "×" + src.zoom.toFixed(2) : ""}</b>${H}</div>`;
    }).join("");
    $("#limg").innerHTML = D.cards.map(c => {
      const o = S.overlays.find(x => x.id === c.id), a = o?.candidates.find(x => x.id === o.asset);
      return `<div class="ti card" data-card="${esc(c.id)}" style="${at(c.t, c.te)}" title="${esc(o?.query || a?.title || "image")}">${a ? `<img src="${esc(a.url)}" alt="" draggable="false">` : ""}<b>${esc(o?.query || a?.title || "")}</b>${H}</div>`;
    }).join("") + (D.hook ? `<div class="ti hookt" data-hook1 style="${at(0, D.hook.te)}" title="Hook text"><b>${esc(D.hook.text)}</b></div>` : "");
    const W = S.words;
    $("#lcaps").innerHTML = D.groups.map((g, n) => {
      const ws = g.map(i => W[i]).filter(w => w?.t != null); if (!ws.length) return "";
      const nx = D.groups[n + 1]?.map(i => W[i]).find(w => w?.t != null), end = ws[ws.length - 1].te;
      return `<div class="ti cap ${ws.every(w => w.display === "") ? "nocap" : ""}" data-line="${n}" style="${at(ws[0].t, nx && nx.t - end < 0.4 ? nx.t : end)}" title="${esc(say(ws))}"><b>${esc(ws.map(w => w.display === "" ? "·" : w.display ?? w.text).join(" "))}</b></div>`;
    }).join("");
    $("#lvid").innerHTML = D.blocks.map((b, n) => `<div class="ti tb" data-b="${n}" style="${at(b.t, b.t + dur(b))}"><canvas></canvas>${H}</div>`).join("")
      + gaps.map((g, n) => g.joint ? `<button class="gap joint" data-g="${n}" style="left:${g.at * px}px" title="You split this piece here. Click to join it again.">┃</button>`
        : `<button class="gap ${g.tail ? "tail" : ""}" data-g="${n}" style="left:${g.at * px}px" title="${secs(g.e - g.s)} cut out here. Click to hear it or bring it back.">✂${px > 45 ? `<span>${secs(g.e - g.s)}</span>` : ""}</button>`).join("");
    $("#tl").classList.toggle("nosfx", !D.sounds.length);
    $("#lsfx").innerHTML = D.sounds.map(s => `<div class="ti sfx" data-sfx="${esc(s.id)}" style="left:${(s.t * px).toFixed(1)}px;width:${Math.max(14, (s.te - s.t) * px).toFixed(1)}px" title="${esc(s.title)}. Drag to move it."><i style="left:${((s.at - s.t) * px).toFixed(1)}px"></i><b>${esc(s.title)}</b></div>`).join("");
    $("#lmus").innerHTML = D.music ? `<div class="ti mus" data-mus style="${at(0, D.length)}"><b>♪ ${esc((S.library || []).find(x => x.file === S.music.track)?.title || S.music.track)} · ${S.music.volume_db} dB</b></div>`
      : `<button class="ghost" data-mus>♪ No music. Click to choose.</button>`;
    films(); marks(); P.paint();
    $("#tlzoom").value = Math.round(Math.log(px / fitPx()) / Math.log(400 / fitPx()) * 100) || 0;
  }
  // Pictures and loudness of a piece, straight from the clip, so a dragged edge shows what comes back.
  function film(el, b) {
    const c = el.querySelector("canvas"), m = media[b.clip], w = Math.max(2, dur(b) * px), h = 70, k = Math.min(devicePixelRatio || 1, 6000 / w);
    c.width = Math.round(w * k); c.height = Math.round(h * k); c.style.width = w + "px";
    if (!m) return;
    const g = c.getContext("2d"); g.scale(c.width / w, k);
    if (m.img?.complete && m.img.naturalWidth) {
      const tw = m.tw * 42 / m.th;
      for (let x = 0; x < w; x += tw) {
        const n = Math.floor((b.s + (x + Math.min(tw, w - x) / 2) / px) / m.every);
        g.drawImage(m.img, (n % m.cols) * m.tw, Math.floor(n / m.cols) * m.th, m.tw, m.th, x, 0, tw, 42);
      }
    }
    if (m.wave) {
      g.fillStyle = "#7fb2ff";
      const bar = Math.max(1, Math.min(3, px / m.hz));
      for (let x = 0; x < w; x += bar) {
        const a = Math.floor((b.s + x / px) * m.hz), z = Math.max(a + 1, Math.floor((b.s + (x + bar) / px) * m.hz));
        let v = 0; for (let j = a; j < z; j++) v = Math.max(v, m.wave[j] || 0);
        const y = Math.max(1, v / 100 * 26); g.fillRect(x, 69 - y, Math.max(0.6, bar - 0.4), y);
      }
    }
  }
  const films = () => {
    inner.querySelectorAll(".tb").forEach(el => film(el, D.blocks[+el.dataset.b]));
    inner.querySelectorAll(".med.film").forEach(el => broll(el, D.segs.find(s => s.id === el.dataset.seg)));
  };
  function broll(el, s) {       // the b-roll itself, from the moment it starts at
    const m = media[s.media], c = el.querySelector("canvas"), w = Math.max(2, (s.te - s.t) * px), h = 40, k = Math.min(devicePixelRatio || 1, 6000 / w);
    c.width = Math.round(w * k); c.height = Math.round(h * k); c.style.width = w + "px";
    if (!m?.img?.complete || !m.img.naturalWidth) return;
    const g = c.getContext("2d"), tw = m.tw * h / m.th, len = D.clips[s.media].duration, from = s.sync != null ? P.srcOf(s.t).s + s.sync : s.media_start || 0;
    g.scale(c.width / w, k);
    for (let x = 0; x < w; x += tw) {
      const n = Math.floor(clamp((from + (x + Math.min(tw, w - x) / 2) / px) % len, 0, len) / m.every);
      g.drawImage(m.img, (n % m.cols) * m.tw, Math.floor(n / m.cols) * m.th, m.tw, m.th, x, 0, tw, h);
    }
  }
  function marks() {
    const pk = pick, b = pk?.type === "block" ? blockBy(pk) : null;
    inner.querySelectorAll(".ti, .gap").forEach(el => {
      const d = el.dataset;
      el.classList.toggle("on", d.seg != null ? pk?.type === "seg" && pk.id === d.seg : d.card != null ? pk?.type === "card" && pk.id === d.card
        : d.b != null ? !!b && D.blocks[+d.b] === b : d.line != null ? sel.size > 0 && pk?.type === "words" && D.groups[+d.line].some(i => sel.has(i))
        : d.g != null ? pk?.type === "gap" && gaps[+d.g] && near(gaps[+d.g].s, pk.s) && near(gaps[+d.g].e, pk.e) && gaps[+d.g].clip === pk.clip
        : d.sfx != null ? pk?.type === "sound" && pk.id === d.sfx : d.mus != null ? pk?.type === "music" : pk?.type === "hook");
    });
  }
  function zoomTo(v, x = P.t * px - box.scrollLeft) {      // x stays where it is on screen
    if (!D) return;
    const s = (box.scrollLeft + x) / px;
    px = clamp(v, fitPx(), 400); draw(); box.scrollLeft = s * px - x;
  }
  function follow() {
    const x = P.t * px - box.scrollLeft;
    if (x > box.clientWidth * 0.88 || x < 0) box.scrollLeft = P.t * px - box.clientWidth * 0.12;
  }

  // ================================================================ choosing things
  function choose(p, ids) {
    pick = p;
    sel = new Set(ids || []);
    if (activeOv !== (p?.type === "card" ? p.id : null)) { activeOv = p?.type === "card" ? p.id : null; renderOverlays(); }
    tab(p?.type === "music" ? "music" : p?.type === "hook" ? "hook" : "item");
    paintSelection();     // calls back into onSel()
  }
  function onSel() {
    if (!on || !D) return;
    if (sel.size && !pick) pick = { type: "words" };
    if (!sel.size && pick?.type === "words") pick = null;
    marks(); inspector();
  }
  const inBlock = b => kept.filter(w => w.t >= b.t - 0.02 && w.t < b.t + dur(b) - 0.02).map(w => w.id);
  const spanWords = (a, b) => kept.filter(w => w.id >= a && w.id <= b).map(w => w.id);
  function here(len = 2.5) {        // what you're saying at the playhead
    if (["words", "block"].includes(pick?.type) && sel.size) return [...sel].filter(i => !S.words[i].cut).sort((a, b) => a - b);
    let ws = kept.filter(w => w.te > P.t && w.t < P.t + len);
    if (!ws.length) ws = kept.slice(-1);
    return ws.map(w => w.id);
  }
  function tab(name) {
    document.querySelectorAll("[data-tab]").forEach(b => b.classList.toggle("on", b.dataset.tab === name));
    document.querySelectorAll("[data-pane]").forEach(p => p.hidden = p.dataset.pane !== name);
  }

  let shown = "";
  function inspector(force = false) {
    const el = $("#insp"), key = JSON.stringify([pick, [...sel], D.version]);
    if (key === shown && !force) return;
    if (force && key === shown && el.contains(document.activeElement)) return;
    shown = key;
    const p = pick, words = [...sel].sort((a, b) => a - b).map(i => S.words[i]).filter(Boolean);
    let h = "", tools = false;
    if (!p) h = `<p class="muted">Click anything on the timeline to change it.</p>
      <ul class="tips muted"><li>Drag the <b>edge of a piece</b> to cut more or bring back what was cut.</li>
      <li>Click <b>✂</b> to hear what was cut there and bring it back.</li>
      <li>Click a <b>caption</b> to fix it, or to add a zoom or image on those words.</li>
      <li>Drag <b>zooms, b-roll and images</b> to move them, and their edges to make them longer.</li>
      <li>Drop or paste an image to add it.</li></ul>`;
    else if (p.type === "block") {
      const b = blockBy(p); tools = true;
      h = `<h4>Piece of your video <span class="muted">${clock(b.t)} to ${clock(b.t + dur(b))}, ${secs(dur(b))}</span></h4>
        <p class="said">“${esc(say(words, 30))}”</p>
        <div class="row wrap"><button data-do="del" class="danger">Delete piece</button><button data-do="split">Split at playhead (S)</button></div>`;
    } else if (p.type === "gap") {
      const g = gapBy(p), ws = wordsIn(g.clip, g.s, g.e), why = ws.find(w => w.why)?.why;
      h = g.joint ? `<h4>Split</h4><p class="muted">Delete the piece on either side, or join them again.</p><button data-do="join">Join</button>`
        : `<h4>Cut out here <span class="muted">${secs(g.e - g.s)}</span></h4>
        <p class="said">${ws.length ? `“${esc(say(ws, 40))}”` : "Only a pause, no words."}</p>${why ? `<p class="muted small">AI cut it: ${esc(why)}</p>` : ""}
        <div class="row wrap"><button data-do="back" class="primary">Bring it back (R)</button><button data-do="hear">${icon("play")} Hear it</button></div>
        <p class="muted small">To bring back only some of it, drag the edge of the piece next to it.</p>`;
    } else if (p.type === "seg") {
      const s = S.segments.find(x => x.id === p.id);
      const only = s.show && s.zoom <= 1 && s.layout === "face";
      h = `<h4>${only ? `Shows ${esc(personName(s.show))}` : s.layout === "face" ? "Zoom" : "Layout"} <span class="muted">“${esc(wordsText(s.from_word, s.to_word))}”</span></h4>
        ${s.layout === "face" ? "" : segRow(s)}
        <div class="row wrap"><label class="chk">Moves <select data-z="style">${Object.entries(ZOOM_NAMES).map(([k, v]) => `<option value="${k}" ${k === s.zoom_style ? "selected" : ""}>${v}</option>`).join("")}</select></label>
        <label class="chk grow">How close <input type="range" data-z="zoom" class="grow" min="${s.layout === "face" && !s.show ? 1.05 : 1}" max="4" step="0.05" value="${s.zoom}"> <span data-zt>×${s.zoom.toFixed(2)}</span></label></div>
        <div class="row wrap"><label class="chk">Towards <select data-z="at">${[["", "my face"], ["center", "the middle"], ["top", "the top"], ["bottom", "the bottom"], ["left", "the left"], ["right", "the right"]].map(([v, l]) =>
          `<option value="${v}" ${v === "" && !s.zoom_at ? "selected" : ""}>${l}</option>`).join("")}${s.zoom_at ? `<option value="${s.zoom_at.join(",")}" selected>a chosen spot</option>` : ""}</select></label>
        <button data-do="del" class="danger">Remove</button></div>
        <div class="row wrap"><input data-find maxlength="200" class="grow" placeholder="Zoom on something: e.g. the red car"><button data-do="find">Zoom on it</button><button data-do="box" title="Drag a box in the picture around what to zoom in on">Draw a box</button></div>`;
    } else if (p.type === "sound") {
      const s = D.sounds.find(x => x.id === p.id);
      h = `<h4>Sound effect <span class="muted">hits at ${clock(s.at)}</span></h4>
        <div class="row wrap">${effectButton(s.file)}<label class="chk">Sound <select data-sx="file">${opts((S.effects || []).map(e => [e.file, e.title]), s.file)}</select></label></div>
        <div class="row wrap"><label class="chk grow">How loud <input type="range" data-sx="volume_db" class="grow" min="-24" max="12" step="1" value="${s.volume_db}"> <span data-sxt>${s.volume_db} dB</span></label></div>
        <div class="row wrap"><button data-do="here" title="Its loudest point lands on the playhead">Move to the playhead</button><button data-do="del" class="danger">Remove</button></div>
        <p class="muted small">The line in it marks its loudest point. Arrow keys move the playhead frame by frame.</p>`;
    } else if (p.type === "card") h = ovCard(S.overlays.find(o => o.id === p.id));
    else if (p.type === "words") {
      tools = true;
      const live = words.filter(w => !w.cut);
      h = `<h4>Caption <span class="muted">${live.length} word${live.length === 1 ? "" : "s"}</span></h4>
        ${live.length && live.length <= 14 ? `<div class="row"><input id="insptext" value="${esc(live.map(w => w.display ?? w.text).join(" "))}" spellcheck="false"><button data-do="text">Save</button></div>`
          : `<p class="said">“${esc(say(words, 40))}”</p><p class="muted small">Select fewer words to edit the text.</p>`}`;
    }
    el.innerHTML = h;
    $("#dockwords").hidden = !tools;
  }

  // ================================================================ changes
  const post = async (path, body, method) => { const r = await mutate(path, body, method); if (!r) draw(); return r; };
  function saveText() {
    const ws = [...sel].sort((a, b) => a - b).map(i => S.words[i]).filter(w => !w.cut), parts = ($("#insptext")?.value || "").trim().split(/\s+/).filter(Boolean);
    const display = {};
    ws.forEach((w, n) => {       // more words than were said: the rest goes on the last one; fewer: those stay empty
      const text = n === ws.length - 1 ? parts.slice(n).join(" ") : parts[n] || "";
      if (text !== (w.display ?? w.text)) display[w.id] = text;
    });
    if (!Object.keys(display).length) return;
    if (!parts.length) {         // an empty caption is stored as "hidden", not as "reset"
      showBanner("To hide these words' captions, ask the AI. To cut them from the video, press Cut.", true); return;
    }
    post("/words", { display, label: "Edit caption" });
  }
  function split() {
    const s = P.srcOf(P.t); P.pause();
    post("/split", { clip: s.clip, t: frame(s.s) });
  }
  function trimTo(side) {           // Q / W: the piece under the playhead starts / ends here
    const s = P.srcOf(P.t), b = D.blocks.find(b => b.clip === s.clip && s.s >= b.s - 1e-3 && s.s <= b.e + 1e-3);
    if (!b) return;
    const [a, z] = side === "l" ? [b.s, s.s] : [s.s, b.e];
    if (z - a > 0.5 / D.fps) post("/span", { clip: b.clip, start: a, end: z, keep: false, label: "Trim" });
  }
  async function bringBack() {
    const g = pick?.type === "gap" && gapBy(pick); if (!g) return;
    if (g.joint) return post("/split", { clip: g.clip, t: g.s, on: false });
    const r = await post("/span", { clip: g.clip, start: g.s, end: g.e, keep: true });
    if (r) { pick = null; P.seek(P.outOf(g.clip, g.s)); inspector(true); }
  }
  function remove() {
    const p = pick;
    if (!p) return;
    if (p.type === "block") { const b = blockBy(p); P.pause(); post("/span", { clip: b.clip, start: b.s, end: b.e, keep: false, label: "Delete piece" }); }
    else if (p.type === "seg") post(`/segments/${encodeURIComponent(p.id)}`, null, "DELETE");
    else if (p.type === "card") post(`/overlays/${encodeURIComponent(p.id)}`, null, "DELETE");
    else if (p.type === "sound") post(`/sounds/${encodeURIComponent(p.id)}`, null, "DELETE");
    else if (p.type === "words") cutSel();
    else if (p.type === "music") post("/music", { enabled: false });
    else if (p.type === "hook") post("/hook", { text: "" });
  }
  async function addZoom() {
    const ids = here(); if (!ids.length) return;
    const r = await post("/zoom", { from_word: ids[0], to_word: ids[ids.length - 1], zoom: 1.2, style: "smooth" });
    const s = r && S.segments.find(s => s.from_word <= ids[0] && s.to_word >= ids[0]);
    if (s) choose({ type: "seg", id: s.id }, spanWords(s.from_word, s.to_word));
  }
  function addImage() {
    const ids = here(); if (!ids.length) return;
    choose({ type: "words" }, ids);
    $("#ovkind").value = "photo"; renderSelbar2();
    $("#dockwords").scrollIntoView({ block: "nearest" }); $("#ovq").focus();
  }

  // ================================================================ dragging
  // Words are the grid for zooms and images: they start and end with a word, so they stay in step with the talk.
  const startWord = v => kept.reduce((m, w) => Math.abs(w.t - v) < Math.abs(m.t - v) ? w : m, kept[0]);
  const endWord = v => kept.reduce((m, w) => Math.abs(w.te - v) < Math.abs(m.te - v) ? w : m, kept[0]);
  const timeAt = e => clamp((e.clientX - inner.getBoundingClientRect().left) / px, 0, D.length);

  box.addEventListener("pointerdown", e => {
    if (!D || e.button || drag) return;
    const el = e.target.closest(".ti, .gap, .ghost"), edge = e.target.closest("[data-edge]")?.dataset.edge, d = el?.dataset || {};
    if (document.activeElement !== document.body) document.activeElement?.blur?.();
    if (!el) { drag = { kind: "scrub" }; P.seek(timeAt(e)); if (pick && !e.target.closest("#lruler")) choose(null); }
    else if (d.b != null) {
      const n = +d.b, b = D.blocks[n], prev = D.blocks[n - 1], next = D.blocks[n + 1];
      drag = edge ? { kind: "edge", edge, n, b, d: 0, scroll: box.scrollLeft,
                      lo: edge === "l" ? (prev?.clip === b.clip ? prev.e : 0) - b.s : Math.min(0, 0.15 - dur(b)),
                      hi: edge === "l" ? Math.max(0, dur(b) - 0.15) : (next?.clip === b.clip ? next.s : D.clips[b.clip].duration) - b.e } : { kind: "tap" };
      if (!edge) P.seek(timeAt(e));
      choose({ type: "block", clip: b.clip, s: b.s, e: b.e }, inBlock(b));
    } else if (d.seg != null || d.card != null) {
      const seg = d.seg != null, id = seg ? d.seg : d.card, list = seg ? D.segs : D.cards, it = list.find(x => x.id === id), src = (seg ? S.segments : S.overlays).find(x => x.id === id);
      const from = seg ? src.from_word : src.at_word, to = seg ? src.to_word : src.until_word;
      choose({ type: seg ? "seg" : "card", id }, spanWords(from, to));
      if (P.t < it.t || P.t >= it.te) P.seek(it.t + Math.min(0.6, (it.te - it.t) / 2));
      const others = list.filter(x => x !== it);
      drag = { kind: "item", seg, id, edge, it, from, to, lo: Math.max(0, ...others.filter(x => x.t < it.t).map(x => x.te)),
               hi: Math.min(D.length, ...others.filter(x => x.t > it.t).map(x => x.t)) };
    } else if (d.line != null) {
      const g = D.groups[+d.line].filter(i => !S.words[i].cut);
      if (e.shiftKey && sel.size) { const all = [...sel, ...g]; choose({ type: "words" }, spanWords(Math.min(...all), Math.max(...all))); }
      else { choose({ type: "words" }, g); P.seek(S.words[g[0]].t + 0.01); }
      drag = { kind: "tap" };
    } else if (d.g != null) { const g = gaps[+d.g]; choose({ type: "gap", clip: g.clip, s: g.s, e: g.e }); if (!P.playing) P.seek(g.at); drag = { kind: "tap" }; }
    else if (d.sfx != null) { const s = D.sounds.find(x => x.id === d.sfx); choose({ type: "sound", id: s.id }); drag = { kind: "sfx", s }; }
    else if (d.mus != null) { choose({ type: "music" }); drag = { kind: "tap" }; }
    else if (d.hook1 != null) { choose({ type: "hook" }); drag = { kind: "tap" }; }
    if (!drag) return;
    Object.assign(drag, { x: e.clientX, el: d.b != null ? inner.querySelector(`[data-b="${d.b}"]`) : el, id2: e.pointerId, moved: false });
    if (drag.kind !== "tap") { e.preventDefault(); try { box.setPointerCapture(e.pointerId); } catch { /* pointer already gone */ } }
  });

  box.addEventListener("pointermove", e => {
    if (!drag || e.pointerId !== drag.id2 || drag.kind === "tap") return;
    if (drag.kind === "scrub") { P.seek(timeAt(e)); return; }
    if (!drag.moved && Math.abs(e.clientX - drag.x) < 3) return;
    drag.moved = true;
    const dx = (e.clientX - drag.x) / px;
    drag.kind === "sfx" ? dragSound(dx, e) : drag.kind === "edge" ? dragEdge(dx, e) : dragItem(dx, e);
  });

  function dragSound(dx, e) {
    const { s, el } = drag;
    drag.to = frame(clamp(s.at + dx, 0, D.length));
    el.style.left = (s.t + drag.to - s.at) * px + "px";
    note(e, `hits at ${clock(drag.to)}`); P.seek(drag.to);
  }

  function dragEdge(dx, e) {
    const { b, edge, el, n } = drag, left = edge === "l";
    let v = clamp(dx, drag.lo, drag.hi);
    if (!e.shiftKey) {          // edges catch just outside a word; hold Shift for any frame
      let best = 7 / px;
      for (const w of S.words) {
        if (w.clip !== b.clip || !D.src[w.id]) continue;
        const c = (left ? D.src[w.id][0] - 0.07 : D.src[w.id][1] + 0.07) - (left ? b.s : b.e);
        if (Math.abs(c - dx) < best && c >= drag.lo && c <= drag.hi) { best = Math.abs(c - dx); v = c; }
      }
    }
    v = drag.d = frame((left ? b.s : b.e) + v) - frame(left ? b.s : b.e);
    const now = left ? { ...b, s: b.s + v } : { ...b, e: b.e + v };
    el.style.left = (left ? b.t + v : b.t) * px + "px"; el.style.width = Math.max(3, dur(now) * px - 1) + "px";
    film(el, now); el.classList.add("on");
    // Everything on the far side of the edge moves along, as it will in the video.
    const line = left ? b.t : b.t + dur(b);
    inner.querySelectorAll(".ti, .gap").forEach(o => {
      if (o === el || o.dataset.mus != null) return;
      const x = parseFloat(o.style.left) / px, own = o.dataset.b != null;
      const moves = left ? (own ? +o.dataset.b < n : x < line - 0.01 || (o.dataset.g != null && x <= line + 0.01))
        : (own ? +o.dataset.b > n : x >= line - 0.01);
      o.style.transform = moves ? `translateX(${v * px}px)` : "";
    });
    const [p, q] = left ? [Math.min(b.s, b.s + v), Math.max(b.s, b.s + v)] : [Math.min(b.e, b.e + v), Math.max(b.e, b.e + v)];
    const more = left ? v < 0 : v > 0, ws = wordsIn(b.clip, p, q).filter(w => w.cut === more);
    note(e, `${more ? "+" : "−"}${Math.abs(v).toFixed(2)} s${ws.length ? ` · ${more ? "brings back" : "cuts"} “${say(ws, 8)}”` : ""}`);
    P.peek(b.clip, left ? now.s + 0.002 : now.e - 1 / D.fps);
  }
  function dragItem(dx, e) {
    const { it, edge, el, lo, hi, seg, id } = drag, len = it.te - it.t;
    let a = it.t, z = it.te;
    if (edge === "l") a = clamp(it.t + dx, lo, it.te - 0.1);
    else if (edge === "r") z = clamp(it.te + dx, it.t + 0.1, hi);
    else { a = clamp(it.t + dx, lo, Math.max(lo, hi - len)); z = a + len; }
    const list = seg ? S.segments : S.overlays, taken = i => list.some(o => o.id !== id && i >= (seg ? o.from_word : o.at_word) && i <= (seg ? o.to_word : o.until_word));
    let first = edge === "r" ? drag.from : startWord(a).id, last = edge === "l" ? drag.to : endWord(z).id;
    if (last < first) edge === "l" ? first = last : last = first;
    const ids = spanWords(first, last).filter(i => !taken(i));
    if (!ids.length) return;
    drag.now = [ids[0], ids[ids.length - 1]];
    const s = S.words[drag.now[0]].t, t = Math.max(S.words[drag.now[1]].te, s + (seg ? 0 : 1.2));
    el.style.left = s * px + "px"; el.style.width = Math.max(3, (t - s) * px - 1) + "px";
    note(e, `${secs(t - s)} · “${say(ids.map(i => S.words[i]), 8)}”`);
  }
  function note(e, text) {
    tip.hidden = false; tip.textContent = text;
    tip.style.left = clamp(e.clientX, 90, innerWidth - 90) + "px"; tip.style.top = box.getBoundingClientRect().top - 6 + "px";
  }
  async function drop(cancel) {
    const g = drag; drag = null; tip.hidden = true;
    if (!g || !g.moved) return;
    if (cancel || (g.kind === "edge" && !g.d) || (g.kind === "item" && (!g.now || (g.now[0] === g.from && g.now[1] === g.to)))) { draw(); P.seek(P.t); return; }
    if (g.kind === "sfx") { await post(`/sounds/${encodeURIComponent(g.s.id)}`, { at: g.to }); return; }
    if (g.kind === "item") { await post(`/${g.seg ? "segments" : "overlays"}/${encodeURIComponent(g.id)}/place`, { from_word: g.now[0], to_word: g.now[1] }); return; }
    const { b, edge, d } = g, left = edge === "l", edgeAt = left ? b.s : b.e, keep = left ? d < 0 : d > 0;
    const r = await post("/span", { clip: b.clip, start: Math.min(edgeAt, edgeAt + d), end: Math.max(edgeAt, edgeAt + d), keep, label: keep ? `Bring back ${Math.abs(d).toFixed(1)} s` : `Trim ${Math.abs(d).toFixed(1)} s` });
    if (!r) { P.seek(P.t); return; }
    if (left) box.scrollLeft = g.scroll - d * px;      // the edge stays under the mouse
    const s = left ? b.s + d : b.s, z = left ? b.e : b.e + d, nb = D.blocks.find(x => x.clip === b.clip && x.s < z - 0.05 && x.e > s + 0.05);
    if (nb) choose({ type: "block", clip: nb.clip, s: nb.s, e: nb.e }, inBlock(nb));
    P.seek(P.outOf(b.clip, left ? s : Math.max(s, z - 1 / D.fps)));
  }
  box.addEventListener("pointerup", () => drop(false));
  box.addEventListener("pointercancel", () => drop(true));
  box.addEventListener("dblclick", e => { if (e.target.closest("[data-line]")) editText(); });
  box.addEventListener("wheel", e => {
    if (!D) return;
    if (e.ctrlKey || e.metaKey) { e.preventDefault(); zoomTo(px * Math.exp(-e.deltaY * (Math.abs(e.deltaY) < 40 ? 0.01 : 0.002)), e.clientX - box.getBoundingClientRect().left); }
    else if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && !e.shiftKey) { e.preventDefault(); box.scrollLeft += e.deltaY; }
  }, { passive: false });
  // An image dropped on the timeline goes where it was dropped (on a card: replaces its picture).
  box.addEventListener("dragover", e => { e.preventDefault(); if (D) P.seek(timeAt(e)); });
  box.addEventListener("drop", e => {
    e.preventDefault(); e.stopPropagation();
    const f = [...(e.dataTransfer?.files || [])].find(f => f.type.startsWith("image/")); if (!f || !D) return;
    const c = e.target.closest("[data-card]")?.dataset.card;
    if (c) return replaceImageFile(c, f);
    choose(null); P.seek(timeAt(e)); choose({ type: "words" }, here()); addImageFile(f);
  });

  // ================================================================ buttons and keys
  function editText() { tab("item"); const i = $("#insptext"); if (i) { i.focus(); i.select(); } }
  $("#insp").addEventListener("click", e => {
    const k = e.target.closest("[data-do]")?.dataset.do;
    if (k === "del") remove(); else if (k === "here") post(`/sounds/${encodeURIComponent(pick.id)}`, { at: P.t }); else if (k === "split") split(); else if (k === "text") saveText();
    else if (k === "find" || k === "box") {
      const s = S.segments.find(x => x.id === pick.id), span = [s.from_word, s.to_word], what = $("#insp [data-find]").value;
      if (k === "box") drawZoom(spanWords(...span), s.zoom_style);
      else if (what.trim()) zoomOn(span, what, s.zoom, s.zoom_style, e.target).then(r => {
        const n = r && S.segments.find(x => x.from_word <= span[0] && x.to_word >= span[0]); if (n) choose({ type: "seg", id: n.id }, spanWords(n.from_word, n.to_word)); });
    }
    else if (k === "back" || k === "join") bringBack(); else if (k === "hear") P.audition(gapBy(pick));
  });
  $("#insp").addEventListener("keydown", e => { if (e.target.dataset.find != null) { e.stopPropagation(); if (e.key === "Enter") $('#insp [data-do="find"]').click(); return; } if (e.target.id === "insptext") { e.stopPropagation(); if (e.key === "Enter") saveText(); if (e.key === "Escape") e.target.blur(); } });
  $("#insp").addEventListener("input", e => { if (e.target.dataset.z === "zoom") $("[data-zt]").textContent = "×" + (+e.target.value).toFixed(2); if (e.target.dataset.sx === "volume_db") $("[data-sxt]").textContent = e.target.value + " dB"; });
  $("#insp").addEventListener("change", e => {
    const sx = e.target.dataset.sx;
    if (sx && pick?.type === "sound") { post(`/sounds/${encodeURIComponent(pick.id)}`, { [sx]: sx === "file" ? e.target.value : +e.target.value }); return; }
    if (!e.target.dataset.z || pick?.type !== "seg") return;
    const s = S.segments.find(x => x.id === pick.id), f = k => $(`#insp [data-z="${k}"]`).value;
    if (+f("zoom") <= 1 && s.zoom <= 1) return;
    post("/zoom", { from_word: s.from_word, to_word: s.to_word, zoom: +f("zoom"), style: f("style"), at: f("at") }).then(() => {
      const n = S.segments.find(x => x.from_word === s.from_word); if (n) choose({ type: "seg", id: n.id }, spanWords(n.from_word, n.to_word));
    });
  });
  document.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => tab(b.dataset.tab));
  $("#tlplay").onclick = () => P.toggle();
  $("#tlsplit").onclick = split; $("#tldel").onclick = remove; $("#tladdz").onclick = addZoom; $("#tladdi").onclick = addImage;
  $("#tlfit").onclick = () => { if (D) { px = fitPx(); draw(); box.scrollLeft = 0; } };
  $("#tlzoom").oninput = e => D && zoomTo(fitPx() * (400 / fitPx()) ** (e.target.value / 100));
  let size = null;
  addEventListener("resize", () => { clearTimeout(size); size = setTimeout(() => { if (on && D) { px = Math.max(px, fitPx()); draw(); } }, 150); });

  document.addEventListener("keydown", e => {
    if (!on || !D || e.ctrlKey || e.metaKey || e.altKey || document.querySelector("dialog[open]")) return;
    const el = document.activeElement;
    if (el?.tagName === "TEXTAREA" || el?.tagName === "SELECT" || (el?.tagName === "INPUT" && !["range", "checkbox"].includes(el.type))) return;
    const k = e.key.toLowerCase(), j = e.shiftKey ? 1 : 1 / D.fps;
    const act = { " ": () => P.toggle(), s: split, q: () => trimTo("l"), w: () => trimTo("r"), delete: remove, backspace: remove, x: remove,
                  r: () => pick?.type === "gap" ? bringBack() : restoreSel(), e: editText, enter: editText, z: addZoom, i: addImage, "+": () => zoomTo(px * 1.4), "=": () => zoomTo(px * 1.4), "-": () => zoomTo(px / 1.4),
                  arrowleft: () => { P.pause(); P.seek(P.t - j); follow(); }, arrowright: () => { P.pause(); P.seek(P.t + j); follow(); },
                  home: () => { P.seek(0); follow(); }, end: () => { P.seek(D.length); follow(); }, escape: () => P.drawing ? P.stopDraw() : drag ? drop(true) : choose(null) }[k];
    if (!act) return;
    e.preventDefault(); e.stopImmediatePropagation(); el?.blur?.(); act();
  }, true);

  // ================================================================ switching modes
  // The panels are the same ones as in transcript mode; they just move over here.
  const DOCK = [["#p-people", "#dockpeople"], ["#p-clips", "#dockpeople"], ["#p-look", "#dockcaps"], ["#p-pace", "#dockcaps"], ["#p-pool", "#dockmedia"], ["#p-music", "#dockmusic"], ["#p-hook", "#dockhook"], ["#selwrap", "#dockwords"], ["#p-ai", "#dockai"]];
  const home = new Map();
  function show(v, first = false) {
    if (v === on) return;
    on = v;
    document.body.classList.toggle("tl", v);
    $("#mtext").classList.toggle("on", !v); $("#mtime").classList.toggle("on", v);
    for (const [a, b] of DOCK) {
      const el = $(a);
      if (v) { const c = document.createComment(a); el.before(c); home.set(a, c); $(b).append(el); }
      else { home.get(a).replaceWith(el); }
    }
    $("#log").scrollTop = 1e9;
    if (first) return;
    try { localStorage.setItem("view", v ? "timeline" : "text"); } catch { /* private window */ }
    if (v) { video.pause(); const t = video.currentTime; load().then(() => { if (D && t) { P.seek(t); follow(); } }); }
    else {
      P.stopDraw(); P.pause(); const t = P.t;
      D = null; pick = null; sel.clear();
      load().then(() => { if (video.duration && !previewStale()) video.currentTime = t; });
    }
  }
  $("#mtext").onclick = () => show(false); $("#mtime").onclick = () => show(true);
  let want = location.hash === "#timeline";
  try { want = want || localStorage.getItem("view") === "timeline"; } catch { /* private window */ }
  if (want) show(true, true);
  tab("item");

  function reveal(type, id) {       // go to one zoom, b-roll or pop-up and choose it
    const it = D && (type === "seg" ? D.segs : D.cards).find(x => x.id === id), src = (type === "seg" ? S.segments : S.overlays).find(x => x.id === id);
    if (!it || !src) return;
    P.pause(); P.seek(it.t + Math.min(0.6, (it.te - it.t) / 2)); follow();
    choose({ type, id }, type === "seg" ? spanWords(src.from_word, src.to_word) : spanWords(src.at_word, src.until_word));
  }
  function revealSound(id) {
    const s = D?.sounds.find(s => s.id === id); if (!s) return;
    P.pause(); P.seek(Math.max(0, s.at - 0.5)); follow(); choose({ type: "sound", id });
  }
  return { update, onSel, reveal, revealSound, drawFraming, editText, show, drawZoom, drawPlace, seek: v => { P.seek(v); follow(); }, get on() { return on; }, get t() { return P.t; }, get player() { return P; }, get data() { return D; } };
})();
