// /sound: spectrogram player for sighting recordings and the microphone
// history. The recording is downloaded once, decoded in the browser and drawn
// by spectrogram.js. Nothing is stored. No-op when the page is absent.
(function () {
  "use strict";
  var root = document.querySelector("[data-snd]");
  var SP = window.MarcellusSpectrogram;
  if (!root || !SP) return;

  function q(name) { return root.querySelector("[data-snd-" + name + "]"); }
  var el = {
    chips: q("chips"), list: q("list"), listNote: q("listnote"), more: q("more"),
    empty: q("empty"), player: q("player"), title: q("title"), sub: q("sub"),
    spec: q("spec"), canvas: q("canvas"), msg: q("msg"), play: q("play"), time: q("time"),
    boost: q("boost"), hum: q("hum"), humWrap: q("humwrap"), maxHz: q("maxhz"),
    clip: q("clip"), around: q("around"), legend: q("legend"), audio: q("audio"),
    hist: q("hist"), histNote: q("histnote"), histBody: q("histbody"), bar: q("bar"),
    axis: q("axis"), len: q("len"), hPrev: q("hprev"), hNext: q("hnext"),
    hLatest: q("hlatest"), hWhen: q("hwhen")
  };
  var sources = [];
  try { sources = JSON.parse(root.getAttribute("data-sources") || "[]"); } catch (e) { /* none */ }
  if (!sources.length) return;

  var PREFS = "marcellus_sound";
  var prefs = { boost: true, hum: false, maxHz: 20000, len: 120 };
  try { Object.assign(prefs, JSON.parse(localStorage.getItem(PREFS) || "{}")); } catch (e) { /* ignore */ }
  function savePrefs() { try { localStorage.setItem(PREFS, JSON.stringify(prefs)); } catch (e) { /* ignore */ } }
  el.boost.checked = !!prefs.boost;
  el.hum.checked = !!prefs.hum;
  el.maxHz.value = String(prefs.maxHz);
  if (el.maxHz.value !== String(prefs.maxHz)) el.maxHz.value = "20000";
  el.len.value = String(prefs.len);
  if (el.len.value !== String(prefs.len)) el.len.value = "120";

  var srcId = sources[0].id;
  var lists = {};        // per source: {items (with audio), all, next, loading, loaded}
  var covs = {};         // per source: the /audio JSON, or {error}
  var selected = null;   // {kind: "sighting"|"history", item?, src}
  var job = null;        // the current load: {token, abort, blobUrl, spec, ctl}
  var tokenSeq = 0;
  var audioCtx = null, gainNode = null, gainDb = 0;
  var hwin = null;       // history window {start, seconds}
  var histTimer = 0, loadTimer = 0;
  var params = new URLSearchParams(location.search);

  // ------------------------------------------------------------ helpers

  function node(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function pad2(v) { return (v < 10 ? "0" : "") + v; }
  function mmss(t) {
    t = Math.max(0, t);
    var m = Math.floor(t / 60), s = Math.floor(t - m * 60);
    return m + ":" + pad2(s);
  }
  function clock(epoch, secs) {
    var d = new Date(epoch * 1000);
    var s = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    return secs ? s + ":" + pad2(d.getSeconds()) : s;
  }
  function dayLabel(epoch) {
    var d = new Date(epoch * 1000), n = new Date();
    var a = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    var b = new Date(n.getFullYear(), n.getMonth(), n.getDate()).getTime();
    var diff = Math.round((b - a) / 86400000);
    if (diff === 0) return "Today";
    if (diff === 1) return "Yesterday";
    return d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
  }
  function srcName(id) {
    for (var i = 0; i < sources.length; i++) if (sources[i].id === id) return sources[i].name;
    return id;
  }
  function enc(v) { return encodeURIComponent(v); }

  async function errorOf(resp) {
    var code = "", message = "";
    try {
      var j = await resp.json();
      // Route errors nest under `detail`; the media relay's are top level.
      var d = j && (j.detail || j);
      if (d && typeof d === "object") { code = d.error || ""; message = d.message || ""; }
      else if (typeof d === "string") message = d;
    } catch (e) { /* not JSON */ }
    return { status: resp.status, code: code, message: message };
  }

  function plainError(err, history) {
    if (err.status === 404 && err.code === "media_gone") {
      return history ? "Nothing was recorded at that time."
                     : "The camera has already deleted this recording.";
    }
    if (err.status === 404) return history ? "No microphone history is available for this source."
                                           : "This recording is not available.";
    if (err.status === 403 && err.code === "mic_history_off") return "Microphone history is turned off.";
    if (err.status === 403 && err.code === "mic_history_lan_only") return "Microphone history can only be played from the home network.";
    if (err.status === 401) return "Not authorized. Open Frigate and log in first, then reload this page.";
    if (err.status === 502 || err.status === 503 || err.status === 504) return "The camera did not answer. Try again in a moment.";
    if (err.status === 416) return "That part of the recording is not available.";
    return "Could not load the recording (HTTP " + err.status + ").";
  }

  function fillWithCode(p, before, code, after) {
    p.textContent = "";
    p.appendChild(document.createTextNode(before));
    p.appendChild(node("code", "", code));
    p.appendChild(document.createTextNode(after));
  }

  // --------------------------------------------------------- sources

  function renderChips() {
    el.chips.textContent = "";
    if (sources.length < 2) { el.chips.hidden = true; return; }
    el.chips.hidden = false;
    sources.forEach(function (s) {
      var b = node("button", "snd-chip" + (s.id === srcId ? " on" : ""), s.name);
      b.type = "button";
      b.setAttribute("aria-pressed", s.id === srcId ? "true" : "false");
      b.addEventListener("click", function () { switchSource(s.id); });
      el.chips.appendChild(b);
    });
  }

  function switchSource(id) {
    if (id === srcId) return;
    srcId = id;
    clearPlayer();
    hwin = null;
    renderChips();
    renderList();
    loadList(false);
    loadCoverage(true);
  }

  // ------------------------------------------------------------- list

  function listOf(id) {
    if (!lists[id]) lists[id] = { items: [], all: [], next: null, loading: false, loaded: false, error: "" };
    return lists[id];
  }

  async function loadList(more) {
    var id = srcId, L = listOf(id);
    if (L.loading || (L.loaded && !more && L.items.length)) { renderList(); return; }
    if (more && L.next === null) return;
    L.loading = true; L.error = "";
    renderList();
    var want = L.items.length + (more ? 15 : 20), pages = 0;
    try {
      var before = more ? L.next : null;
      while (pages < 6) {
        var url = "/v1/sightings?source=" + enc(id) + "&limit=100" + (before !== null ? "&before=" + before : "");
        var resp = await fetch(url);
        if (!resp.ok) throw await errorOf(resp);
        var data = await resp.json();
        pages++;
        (data.sightings || []).forEach(function (s) {
          L.all.push(s);
          if (s.audio_url) L.items.push(s);
        });
        before = data.next_before === undefined ? null : data.next_before;
        L.next = before;
        if (before === null || L.items.length >= want) break;
      }
      L.loaded = true;
    } catch (e) {
      L.error = e && e.status ? plainError(e, false).replace("recording", "list") : "Could not load the list of sightings.";
    }
    L.loading = false;
    if (id === srcId) { renderList(); renderBar(); maybeDeepLink(); }
  }

  function renderList() {
    var L = listOf(srcId);
    el.list.textContent = "";
    var lastDay = "", group = null;
    L.items.forEach(function (s) {
      var day = dayLabel(s.start);
      if (day !== lastDay) {
        lastDay = day;
        group = node("div", "snd-day");
        group.appendChild(node("h3", "snd-dayhead", day));
        el.list.appendChild(group);
      }
      var b = node("button", "snd-item");
      b.type = "button";
      b.setAttribute("data-key", s.key);
      var on = selected && selected.kind === "sighting" && selected.item.key === s.key && selected.src === srcId;
      if (on) { b.classList.add("on"); b.setAttribute("aria-current", "true"); }
      if (s.poster_url) {
        var img = node("img", "snd-thumb");
        img.alt = ""; img.loading = "lazy"; img.src = s.poster_url;
        b.appendChild(img);
      } else {
        b.appendChild(node("span", "snd-thumb snd-nothumb"));
      }
      var txt = node("span", "snd-itemtxt");
      txt.appendChild(node("span", "snd-itemtime", clock(s.start, false)));
      var t = node("span", "snd-itemname", s.title || "Sighting");
      if (s.subject && s.subject !== "unknown" && s.subject !== "none") t.style.setProperty("--c", "var(--lane-" + s.subject + ", var(--muted))");
      txt.appendChild(t);
      b.appendChild(txt);
      b.addEventListener("click", function () { selectSighting(s); });
      group.appendChild(b);
    });
    if (L.loading) el.listNote.textContent = "Loading sightings…";
    else if (L.error) el.listNote.textContent = L.error;
    else if (!L.items.length) el.listNote.textContent = L.loaded
      ? "No sighting has a recording yet. A sighting appears here once the camera has finished with it and kept its sound."
      : "";
    else el.listNote.textContent = "";
    el.more.hidden = L.next === null || !L.items.length;
    el.more.disabled = L.loading;
  }

  // ------------------------------------------------------ the player

  function clearPlayer() {
    tokenSeq++;
    if (job) endJob(job);
    job = null;
    selected = null;
    el.player.hidden = true;
    el.empty.hidden = false;
  }

  function endJob(j) {
    j.abort.abort();
    if (j.ctl) j.ctl.destroy();
    el.audio.pause();
    el.audio.removeAttribute("src");
    el.audio.load();
    if (j.blobUrl) URL.revokeObjectURL(j.blobUrl);
    j.blobUrl = null;
  }

  function setMsg(text) {
    el.msg.hidden = !text;
    el.msg.textContent = text || "";
  }

  function setPlayLabel() {
    var playing = !el.audio.paused && !el.audio.ended;
    el.play.textContent = playing ? "Pause" : "Play";
    el.play.setAttribute("aria-label", playing ? "Pause" : "Play");
  }

  function peakDb(samples) {
    var p = 0;
    for (var i = 0; i < samples.length; i++) { var a = samples[i]; if (a < 0) a = -a; if (a > p) p = a; }
    return p > 1e-7 ? 20 * Math.log(p) / Math.LN10 : null;
  }

  function applyBoost() {
    var g = el.boost.checked ? Math.pow(10, gainDb / 20) : 1;
    if (gainNode) gainNode.gain.value = g;
  }

  function ensureAudioGraph() {
    if (audioCtx) { if (audioCtx.state === "suspended") audioCtx.resume(); return; }
    var Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    try {
      audioCtx = new Ctx();
      var src = audioCtx.createMediaElementSource(el.audio);
      gainNode = audioCtx.createGain();
      src.connect(gainNode); gainNode.connect(audioCtx.destination);
      applyBoost();
    } catch (e) { audioCtx = null; gainNode = null; }
  }

  function humList() {
    var c = covs[srcId];
    return c && c.hum ? c.hum : [];
  }

  function updateLegend(j) {
    var bits = [];
    if (j && j.spec) {
      bits.push(gainDb > 0.5 ? "Boost lifts this recording by " + Math.round(gainDb) + " dB." : "This recording is already loud; no boost needed.");
    }
    var hum = humList();
    if (el.hum.checked && hum.length) {
      bits.push("Hum lines: " + hum.map(function (h) {
        return Math.round(h.hz * 10) / 10 + " Hz" + (h.width_hz ? " (±" + Math.round(h.width_hz * 10) / 10 + ")" : "");
      }).join(", ") + ".");
    }
    el.legend.textContent = bits.join(" ");
    el.legend.hidden = !bits.length;
  }

  function updateHumControl() {
    el.humWrap.hidden = !humList().length;
  }

  function specOpts(j) {
    return { maxHz: parseInt(el.maxHz.value, 10) || 20000, epoch: j.epoch, hum: humList(), showHum: el.hum.checked && humList().length > 0 };
  }

  // Download, decode and draw. `req`: {url, title, sub, epoch, clipUrl, history, okHeaders}
  async function loadClip(req) {
    if (job) endJob(job);
    var token = ++tokenSeq;
    var j = { token: token, abort: new AbortController(), blobUrl: null, spec: null, ctl: null, epoch: req.epoch };
    job = j;
    el.empty.hidden = true;
    el.player.hidden = false;
    el.title.textContent = req.title;
    el.sub.textContent = req.sub || "";
    el.play.disabled = true;
    el.time.textContent = "0:00 / 0:00";
    setPlayLabel();
    if (el.clip) {
      el.clip.hidden = !req.clipUrl;
      if (req.clipUrl) el.clip.href = req.clipUrl;
    }
    el.around.hidden = !(req.canAround && histAvailable());
    el.canvas.width = el.canvas.width;   // blank the old picture
    el.legend.hidden = true;
    setMsg("Loading the recording…");
    var live = function () { return job === j && token === tokenSeq; };
    try {
      var resp = await fetch(req.url, { signal: j.abort.signal });
      if (!live()) return;
      if (!resp.ok) throw await errorOf(resp);
      var xs = resp.headers.get("X-Audio-Start");
      var missing = parseFloat(resp.headers.get("X-Audio-Missing-S") || "0");
      var buf = await resp.arrayBuffer();
      if (!live()) return;
      if (xs && isFinite(parseFloat(xs))) j.epoch = parseFloat(xs);
      var type = (resp.headers.get("Content-Type") || "audio/flac").split(";")[0];
      j.blobUrl = URL.createObjectURL(new Blob([buf], { type: type }));
      el.audio.src = j.blobUrl;
      setMsg("Drawing the spectrogram…");
      var audioBuf = await SP.decode(buf.slice(0));
      if (!live()) return;
      var samples = audioBuf.getChannelData(0);
      var pk = peakDb(samples);
      gainDb = pk === null ? 0 : Math.max(0, Math.min(24, -3 - pk));
      applyBoost();
      var spec = await SP.compute(samples, audioBuf.sampleRate, { signal: j.abort.signal });
      if (!live()) return;
      j.spec = spec;
      setMsg("");
      j.ctl = SP.attach(el.spec, el.canvas, spec, Object.assign(specOpts(j), {
        label: "Recording position",
        getTime: function () {
          var t = el.audio.currentTime || 0;
          showTime(t, spec.duration);
          return t;
        },
        isPlaying: function () { return !el.audio.paused && !el.audio.ended; },
        onSeek: function (t) { el.audio.currentTime = t; showTime(t, spec.duration); }
      }));
      el.play.disabled = false;
      showTime(0, spec.duration);
      updateLegend(j);
      if (req.history && missing > 1.5) {
        el.sub.textContent = (req.sub ? req.sub + " " : "") + Math.round(missing) + " s of this window was not recorded and shows as silence.";
      }
    } catch (e) {
      if (!live() || (e && e.name === "AbortError")) return;
      if (e && e.status) setMsg(plainError(e, !!req.history));
      else setMsg("This browser could not read the recording. " + (e && e.message ? e.message : ""));
    }
  }

  var lastShown = "";
  function showTime(t, dur) {
    var s = mmss(t) + " / " + mmss(dur);
    if (s !== lastShown) { lastShown = s; el.time.textContent = s; }
  }

  function selectSighting(s, silent) {
    selected = { kind: "sighting", item: s, src: srcId };
    renderList();
    renderBar();
    // No epoch: `start` is the trigger, and the recording begins some seconds
    // earlier (how many depends on the camera's pre-roll), so the axis counts
    // seconds from the start instead of claiming clock times.
    loadClip({
      url: s.audio_url,
      title: s.title || "Sighting",
      sub: dayLabel(s.start) + " at " + clock(s.start, true) + ". The recording starts some seconds before that.",
      clipUrl: s.clip_url,
      canAround: true
    });
    if (!silent) {
      try {
        history.replaceState(null, "", "/sound?source=" + enc(s.source || srcId) + "&key=" + enc(s.key));
      } catch (e) { /* ignore */ }
      if (window.matchMedia && window.matchMedia("(max-width: 720px)").matches) {
        el.player.scrollIntoView({ block: "start", behavior: "smooth" });
      }
    }
  }

  var deepDone = false;
  async function maybeDeepLink() {
    if (deepDone) return;
    var key = params.get("key");
    if (!key) { deepDone = true; return; }
    var L = listOf(srcId);
    var hit = null;
    for (var i = 0; i < L.all.length; i++) if (L.all[i].key === key) hit = L.all[i];
    if (!hit) {
      deepDone = true;
      try {
        var resp = await fetch("/v1/sources/" + enc(srcId) + "/sightings/" + enc(key));
        if (resp.ok) hit = await resp.json();
      } catch (e) { /* fall through */ }
    }
    deepDone = true;
    if (hit && hit.audio_url) selectSighting(hit, true);
    else if (hit) {
      el.empty.textContent = "That sighting has no recording, or it was dropped.";
    }
  }

  // ------------------------------------------------------ controls

  el.play.addEventListener("click", function () {
    if (el.audio.paused || el.audio.ended) {
      ensureAudioGraph();
      var p = el.audio.play();
      if (p && p.catch) p.catch(function () {});
    } else {
      el.audio.pause();
    }
  });
  ["play", "playing"].forEach(function (ev) {
    el.audio.addEventListener(ev, function () { setPlayLabel(); if (job && job.ctl) job.ctl.kick(); });
  });
  ["pause", "ended", "seeked"].forEach(function (ev) {
    el.audio.addEventListener(ev, function () { setPlayLabel(); if (job && job.ctl) job.ctl.update(); });
  });
  el.boost.addEventListener("change", function () { prefs.boost = el.boost.checked; savePrefs(); applyBoost(); });
  el.hum.addEventListener("change", function () {
    prefs.hum = el.hum.checked; savePrefs();
    if (job && job.ctl) { job.ctl.set("showHum", el.hum.checked && humList().length > 0); job.ctl.set("hum", humList()); job.ctl.redraw(); }
    updateLegend(job);
  });
  el.maxHz.addEventListener("change", function () {
    prefs.maxHz = parseInt(el.maxHz.value, 10) || 20000; savePrefs();
    if (job && job.ctl) { job.ctl.set("maxHz", prefs.maxHz); job.ctl.redraw(); }
  });
  el.more.addEventListener("click", function () { loadList(true); });
  el.around.addEventListener("click", function () {
    if (!selected || selected.kind !== "sighting") return;
    pickWindow(selected.item.start - 60, 120, true);
  });

  // ------------------------------------------------- history coverage

  function histAvailable() {
    var c = covs[srcId];
    return !!(c && c.history && c.history.available && c.history.end && c.history.start !== null);
  }

  async function loadCoverage(force) {
    var id = srcId;
    try {
      var resp = await fetch("/v1/sources/" + enc(id) + "/audio", { cache: "no-store" });
      if (!resp.ok) throw await errorOf(resp);
      covs[id] = await resp.json();
    } catch (e) {
      covs[id] = { history: { available: false, reason: "error", status: e && e.status || 0, start: null, end: null, ranges: [], max_s: 0 }, hum: [] };
    }
    if (id !== srcId) return;
    renderHistory();
    updateHumControl();
    if (job && job.ctl) {
      job.ctl.set("hum", humList());
      job.ctl.set("showHum", el.hum.checked && humList().length > 0);
      job.ctl.redraw();
      updateLegend(job);
    }
    if (job && el.around.hidden === true && selected && selected.kind === "sighting") el.around.hidden = !histAvailable();
    scheduleCoverage();
  }

  function scheduleCoverage() {
    clearTimeout(histTimer);
    var c = covs[srcId], reason = c && c.history && c.history.reason;
    if (reason === "off" || reason === "lan_only" || reason === "unsupported") return;
    histTimer = setTimeout(function () {
      if (document.visibilityState === "visible") loadCoverage(false);
      else scheduleCoverage();
    }, 60000);
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && covs[srcId] && histAvailable()) loadCoverage(false);
  });

  function renderHistory() {
    var c = covs[srcId], h = c && c.history;
    el.histBody.hidden = true;
    if (!h) { el.histNote.textContent = "Checking what the microphone recorded."; return; }
    if (!h.available) {
      var msg = {
        lan_only: "Microphone history can only be played from the home network. Open Marcellus from there to browse the last 48 hours.",
        unsupported: "This camera does not keep a microphone history.",
        unavailable: "The camera is not answering, so its microphone history cannot be checked right now. Marcellus tries again every minute.",
        error: "Could not check the microphone history" + (h.status ? " (HTTP " + h.status + ")" : "") + "."
      }[h.reason];
      if (h.reason === "off") {
        fillWithCode(el.histNote, "Microphone history is off. Set ", "mic_history: true", " on this source in the sidecar configuration to browse the last 48 hours here.");
      } else {
        el.histNote.textContent = msg || "Microphone history is not available.";
      }
      return;
    }
    if (!histAvailable()) {
      el.histNote.textContent = "The microphone has not recorded anything yet.";
      return;
    }
    el.histNote.textContent = "";
    el.histBody.hidden = false;
    renderBar();
  }

  function span() {
    var h = covs[srcId] && covs[srcId].history;
    return h && h.available ? { start: h.start, end: h.end, total: Math.max(1, h.end - h.start) } : null;
  }

  function renderBar() {
    var sp = span();
    if (!sp || el.histBody.hidden) return;
    var h = covs[srcId].history;
    el.bar.textContent = "";
    function pct(t) { return Math.min(100, Math.max(0, (t - sp.start) / sp.total * 100)); }
    (h.ranges || []).forEach(function (r) {
      var seg = node("i", "snd-seg");
      seg.style.left = pct(r.start) + "%";
      seg.style.width = Math.max(0.15, pct(r.end) - pct(r.start)) + "%";
      el.bar.appendChild(seg);
    });
    listOf(srcId).all.forEach(function (s) {
      if (s.start < sp.start || s.start > sp.end) return;
      var m = node("b", "snd-mark");
      m.style.left = pct(s.start) + "%";
      el.bar.appendChild(m);
    });
    if (hwin) {
      var w = node("u", "snd-win");
      w.style.left = pct(hwin.start) + "%";
      w.style.width = Math.max(0.4, pct(hwin.start + hwin.seconds) - pct(hwin.start)) + "%";
      el.bar.appendChild(w);
    }
    // axis labels every 6 local hours
    el.axis.textContent = "";
    var d0 = new Date(sp.start * 1000);
    for (var tt = new Date(d0.getFullYear(), d0.getMonth(), d0.getDate(), Math.ceil(d0.getHours() / 6) * 6).getTime() / 1000;
         tt <= sp.end; tt += 21600) {
      if (tt < sp.start) continue;
      if (pct(tt) < 3 || pct(tt) > 97) continue;
      var lab = node("span", "snd-tick", clock(tt, false));
      lab.style.left = pct(tt) + "%";
      el.axis.appendChild(lab);
    }
    var dis = !hwin;
    el.hPrev.disabled = dis || hwin.start <= sp.start + 0.5;
    el.hNext.disabled = dis || hwin.start + hwin.seconds >= sp.end - 0.5;
    el.hWhen.textContent = hwin ? dayLabel(hwin.start) + " " + clock(hwin.start, true) + " to " + clock(hwin.start + hwin.seconds, true) : "Click the bar to pick a time.";
  }

  // Clamp a requested window to coverage and the device's cut limit, then load it.
  function pickWindow(start, seconds, fromAround) {
    var sp = span();
    if (!sp) return;
    var h = covs[srcId].history;
    var len = Math.min(seconds, h.max_s || 600, Math.floor(sp.total));
    if (len < 1) return;
    start = Math.max(sp.start, Math.min(start, sp.end - len));
    hwin = { start: start, seconds: len };
    selected = { kind: "history", src: srcId };
    renderList();
    renderBar();
    clearTimeout(loadTimer);
    loadTimer = setTimeout(function () { loadHistory(hwin); }, fromAround ? 0 : 200);
  }

  function loadHistory(w) {
    var url = "/v1/sources/" + enc(srcId) + "/audio/history?start=" + w.start.toFixed(3) + "&seconds=" + Math.round(w.seconds);
    loadClip({
      url: url,
      title: "Microphone history",
      sub: dayLabel(w.start) + ", " + Math.round(w.seconds / 60 * 10) / 10 + " min from " + clock(w.start, true) + ".",
      epoch: w.start,
      history: true
    });
  }

  el.bar.addEventListener("click", function (ev) {
    var sp = span();
    if (!sp) return;
    var r = el.bar.getBoundingClientRect();
    var t = sp.start + (ev.clientX - r.left) / r.width * sp.total;
    var len = parseInt(el.len.value, 10) || 120;
    pickWindow(t - len / 2, len, false);
  });
  el.len.addEventListener("change", function () {
    prefs.len = parseInt(el.len.value, 10) || 120; savePrefs();
    if (hwin) pickWindow(hwin.start + hwin.seconds / 2 - prefs.len / 2, prefs.len, false);
  });
  el.hPrev.addEventListener("click", function () { if (hwin) pickWindow(hwin.start - hwin.seconds, hwin.seconds, false); });
  el.hNext.addEventListener("click", function () { if (hwin) pickWindow(hwin.start + hwin.seconds, hwin.seconds, false); });
  el.hLatest.addEventListener("click", function () {
    var sp = span();
    if (sp) pickWindow(sp.end, parseInt(el.len.value, 10) || 120, false);
  });

  // ------------------------------------------------------------ start

  var want = params.get("source");
  if (want && sources.some(function (s) { return s.id === want; })) srcId = want;
  renderChips();
  renderList();
  loadList(false);
  loadCoverage(true);
})();
