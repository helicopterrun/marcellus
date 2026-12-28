// Spectrograms computed in the browser: decode, FFT, draw, playhead.
// Exposes window.MarcellusSpectrogram (and module.exports for Node tests).
// Nothing here talks to the server; callers hand it bytes or samples.
(function () {
  "use strict";

  var NFFT = 2048;
  var MAX_COLS = 4000;
  var SLICE_MS = 12;            // yield to the event loop this often
  var DB_FLOOR = -140;
  var SILENCE = 1e-7;           // a frame whose peak is below this is silence

  // ---------------------------------------------------------------- FFT

  // Complex radix-2 FFT of size n with precomputed twiddles and bit reversal,
  // plus a real-input transform built on a half-size complex one.
  function makeFFT(n) {
    var h = n >> 1;
    var bits = Math.round(Math.log(h) / Math.LN2);
    if ((1 << bits) !== h) throw new Error("FFT size must be a power of two >= 4");
    var rev = new Uint32Array(h);
    for (var i = 0; i < h; i++) {
      var r = 0;
      for (var b = 0; b < bits; b++) if (i & (1 << b)) r |= 1 << (bits - 1 - b);
      rev[i] = r;
    }
    var cosT = new Float64Array(h >> 1 || 1), sinT = new Float64Array(h >> 1 || 1);
    for (var k = 0; k < (h >> 1); k++) {
      cosT[k] = Math.cos(-2 * Math.PI * k / h);
      sinT[k] = Math.sin(-2 * Math.PI * k / h);
    }
    var wc = new Float64Array(h + 1), ws = new Float64Array(h + 1);
    for (var q = 0; q <= h; q++) {
      wc[q] = Math.cos(-2 * Math.PI * q / n);
      ws[q] = Math.sin(-2 * Math.PI * q / n);
    }
    var zr = new Float64Array(h), zi = new Float64Array(h);

    function complexInPlace(re, im) {
      for (var a = 0; a < h; a++) {
        var j = rev[a];
        if (j > a) {
          var t = re[a]; re[a] = re[j]; re[j] = t;
          t = im[a]; im[a] = im[j]; im[j] = t;
        }
      }
      for (var size = 2; size <= h; size <<= 1) {
        var half = size >> 1, step = h / size;
        for (var s = 0; s < h; s += size) {
          for (var m = 0, tw = 0; m < half; m++, tw += step) {
            var c = cosT[tw], sn = sinT[tw];
            var p = s + m, qq = p + half;
            var xr = re[qq] * c - im[qq] * sn;
            var xi = re[qq] * sn + im[qq] * c;
            re[qq] = re[p] - xr; im[qq] = im[p] - xi;
            re[p] += xr; im[p] += xi;
          }
        }
      }
    }

    // x: n real samples. outRe/outIm: n/2 + 1 bins.
    function real(x, outRe, outIm) {
      for (var a = 0; a < h; a++) { zr[a] = x[2 * a]; zi[a] = x[2 * a + 1]; }
      complexInPlace(zr, zi);
      for (var k2 = 0; k2 <= h; k2++) {
        var ar = zr[k2 % h], ai = zi[k2 % h];
        var br = zr[(h - k2) % h], bi = -zi[(h - k2) % h];
        var er = (ar + br) / 2, ei = (ai + bi) / 2;          // even part
        var dr = (ar - br) / 2, di = (ai - bi) / 2;          // (odd part) * i
        var orr = di, oi = -dr;                              // divide by i
        outRe[k2] = er + wc[k2] * orr - ws[k2] * oi;
        outIm[k2] = ei + wc[k2] * oi + ws[k2] * orr;
      }
    }
    return { n: n, real: real };
  }

  function hann(n) {
    var w = new Float64Array(n);
    for (var i = 0; i < n; i++) w[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / n);
    return w;
  }

  // ---------------------------------------------------------- scheduling

  function yieldNow() {
    return new Promise(function (resolve) {
      if (typeof MessageChannel !== "undefined") {
        var ch = new MessageChannel();
        ch.port1.onmessage = function () { ch.port1.close(); resolve(); };
        ch.port2.postMessage(0);
      } else {
        setTimeout(resolve, 0);
      }
    });
  }

  function abortError() {
    var e = new Error("Aborted");
    e.name = "AbortError";
    return e;
  }

  function now() {
    return (typeof performance !== "undefined" ? performance.now() : Date.now());
  }

  // -------------------------------------------------------------- compute

  function percentile(sorted, p) {
    if (!sorted.length) return 0;
    var i = Math.min(sorted.length - 1, Math.max(0, Math.round(p * (sorted.length - 1))));
    return sorted[i];
  }

  // Colour range from a sample of the non-silent dB values.
  function colourRange(db, silent, cols, bins) {
    var live = [];
    for (var c = 0; c < cols; c++) if (!silent[c]) live.push(c);
    if (!live.length) return { lo: -100, hi: -40 };
    var target = 200000;
    var per = Math.max(1, Math.floor(live.length * bins / target));
    var vals = [];
    for (var li = 0; li < live.length; li++) {
      var base = live[li] * bins;
      for (var b = (li % per); b < bins; b += per) vals.push(db[base + b]);
    }
    var arr = Float32Array.from(vals).sort();
    var lo = percentile(arr, 0.20), hi = percentile(arr, 0.999);
    if (hi - lo < 6) hi = lo + 6;
    return { lo: lo, hi: hi };
  }

  // samples: Float32Array (mono). Returns a spectrogram:
  //   db[col * bins + bin] in dBFS (a full-scale sine reads 0), silent[col] = 1
  //   for columns that are digital silence, lo/hi = colour range, binHz, hopS.
  // opts: {nfft, maxCols, maxHz, signal}
  async function compute(samples, rate, opts) {
    opts = opts || {};
    var n = opts.nfft || NFFT;
    var maxCols = opts.maxCols || MAX_COLS;
    var maxHz = opts.maxHz || 20000;
    var signal = opts.signal;
    var len = samples.length;
    var hop = Math.max(256, Math.ceil(len / maxCols));
    var cols = Math.max(1, Math.ceil(len / hop));
    var m = Math.max(1, Math.ceil(hop / n));          // FFTs per column
    var binHz = rate / n;
    var bins = Math.min(n / 2, Math.ceil(maxHz / binHz)) + 1;
    var fft = makeFFT(n);
    var win = hann(n);
    var norm = 0;
    for (var i = 0; i < n; i++) norm += win[i];
    norm /= 2;                                        // full-scale sine -> magnitude 1
    var frame = new Float64Array(n), re = new Float64Array(n / 2 + 1), im = new Float64Array(n / 2 + 1);
    var db = new Float32Array(cols * bins);
    var silent = new Uint8Array(cols);
    var peakDb = new Float32Array(bins);
    var tick = now();

    for (var c = 0; c < cols; c++) {
      var colSilent = true;
      var colDb = db.subarray(c * bins, (c + 1) * bins);
      colDb.fill(DB_FLOOR);
      for (var k = 0; k < m; k++) {
        var centre = c * hop + (k + 0.5) * hop / m;
        var start = Math.round(centre - n / 2);
        var peak = 0;
        for (var j = 0; j < n; j++) {
          var idx = start + j;
          var v = idx >= 0 && idx < len ? samples[idx] : 0;
          var a = v < 0 ? -v : v;
          if (a > peak) peak = a;
          frame[j] = v * win[j];
        }
        if (peak < SILENCE) continue;
        colSilent = false;
        fft.real(frame, re, im);
        for (var b = 0; b < bins; b++) {
          var mag = Math.sqrt(re[b] * re[b] + im[b] * im[b]) / norm;
          var d = mag > 1e-7 ? 20 * Math.log(mag) / Math.LN10 : DB_FLOOR;
          if (d > colDb[b]) colDb[b] = d;
        }
      }
      silent[c] = colSilent ? 1 : 0;
      if (now() - tick > SLICE_MS) {
        await yieldNow();
        if (signal && signal.aborted) throw abortError();
        tick = now();
      }
    }
    if (signal && signal.aborted) throw abortError();
    var range = colourRange(db, silent, cols, bins);
    return {
      cols: cols, bins: bins, hopS: hop / rate, db: db, silent: silent,
      lo: range.lo, hi: range.hi, rate: rate, nfft: n, binHz: binHz,
      duration: len / rate, hop: hop
    };
  }

  function decode(arrayBuffer) {
    var Ctx = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!Ctx) return Promise.reject(new Error("This browser cannot decode audio."));
    var ctx = new Ctx(1, 1, 48000);
    return new Promise(function (resolve, reject) {
      var p = ctx.decodeAudioData(arrayBuffer, resolve, reject);
      if (p && p.then) p.then(resolve, reject);
    });
  }

  // ------------------------------------------------------------- colours

  var STOPS = [
    [0, 0, 0, 4], [0.125, 31, 12, 72], [0.25, 85, 15, 109], [0.375, 136, 34, 106],
    [0.5, 186, 54, 85], [0.625, 227, 89, 51], [0.75, 249, 140, 10],
    [0.875, 249, 201, 50], [1, 252, 255, 164]
  ];
  var LUT = (function () {
    var out = new Uint8ClampedArray(256 * 3);
    for (var i = 0; i < 256; i++) {
      var t = i / 255, s = 1;
      while (s < STOPS.length - 1 && STOPS[s][0] < t) s++;
      var a = STOPS[s - 1], b = STOPS[s];
      var f = (t - a[0]) / (b[0] - a[0]);
      for (var ch = 0; ch < 3; ch++) out[i * 3 + ch] = a[ch + 1] + (b[ch + 1] - a[ch + 1]) * f;
    }
    return out;
  })();

  // --------------------------------------------------------------- draw

  var MARGIN = { l: 46, r: 8, t: 6, b: 20 };

  function niceStep(span, maxTicks) {
    var steps = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];
    for (var i = 0; i < steps.length; i++) if (span / steps[i] <= maxTicks) return steps[i];
    return 3600;
  }

  function pad2(v) { return (v < 10 ? "0" : "") + v; }

  function fmtRel(t, step) {
    if (step < 1) return t.toFixed(1) + " s";
    var m = Math.floor(t / 60), sec = Math.round(t - m * 60);
    if (sec === 60) { m += 1; sec = 0; }
    return m ? m + ":" + pad2(sec) : sec + " s";
  }

  function fmtClock(epoch, step) {
    var d = new Date(epoch * 1000);
    var base = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    return step >= 60 ? base : base + ":" + pad2(d.getSeconds());
  }

  function plotBox(canvas) {
    var w = canvas.clientWidth, h = canvas.clientHeight;
    return { w: w, h: h, x: MARGIN.l, y: MARGIN.t,
             pw: Math.max(10, w - MARGIN.l - MARGIN.r), ph: Math.max(10, h - MARGIN.t - MARGIN.b) };
  }

  function visibleBins(spec, maxHz) {
    return Math.max(2, Math.min(spec.bins, Math.floor(maxHz / spec.binHz) + 1));
  }

  // Rasterise the visible part at device-pixel size. Each pixel takes the
  // maximum of the cells it covers, so a short call survives downscaling.
  function raster(spec, pxW, pxH, vb) {
    var img = new ImageData(pxW, pxH);
    var data = img.data;
    var span = spec.hi - spec.lo;
    var bins = spec.bins, db = spec.db, silent = spec.silent;
    var colAt = new Int32Array(pxW + 1);
    for (var x = 0; x <= pxW; x++) colAt[x] = Math.min(spec.cols, Math.floor(x / pxW * spec.cols));
    for (var y = 0; y < pxH; y++) {
      // y = 0 is the top, the highest frequency
      var b1 = Math.min(vb, Math.ceil((pxH - y) / pxH * (vb - 1)) + 1);
      var b0 = Math.max(0, Math.floor((pxH - y - 1) / pxH * (vb - 1)));
      if (b1 <= b0) b1 = b0 + 1;
      for (var xx = 0; xx < pxW; xx++) {
        var c0 = colAt[xx], c1 = Math.max(c0 + 1, colAt[xx + 1]);
        var best = -Infinity;
        for (var c = c0; c < c1 && c < spec.cols; c++) {
          if (silent[c]) continue;
          var base = c * bins;
          for (var b = b0; b < b1; b++) { var v = db[base + b]; if (v > best) best = v; }
        }
        var o = (y * pxW + xx) * 4;
        var li = 0;
        if (best > -Infinity) {
          var t = (best - spec.lo) / span;
          li = t <= 0 ? 0 : t >= 1 ? 255 : (t * 255) | 0;
        }
        data[o] = LUT[li * 3]; data[o + 1] = LUT[li * 3 + 1]; data[o + 2] = LUT[li * 3 + 2]; data[o + 3] = 255;
      }
    }
    return img;
  }

  // canvas: sized by CSS. opts: {maxHz, epoch, hum, showHum}.
  // Returns the geometry the overlay needs.
  function draw(canvas, spec, opts) {
    opts = opts || {};
    var maxHz = Math.min(opts.maxHz || 20000, spec.rate / 2);
    var dpr = window.devicePixelRatio || 1;
    var g = plotBox(canvas);
    canvas.width = Math.round(g.w * dpr);
    canvas.height = Math.round(g.h * dpr);
    var ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, g.w, g.h);
    var cs = window.getComputedStyle(canvas);
    var ink = (cs.getPropertyValue("--muted") || "#96979D").trim() || "#96979D";
    var line = (cs.getPropertyValue("--stroke") || "#303238").trim() || "#303238";
    var vb = visibleBins(spec, maxHz);
    var pxW = Math.max(1, Math.round(g.pw * dpr)), pxH = Math.max(1, Math.round(g.ph * dpr));
    ctx.fillStyle = "#000004";
    ctx.fillRect(g.x, g.y, g.pw, g.ph);
    var key = [pxW, pxH, vb, spec.lo, spec.hi].join("/");
    if (!spec._img || spec._imgKey !== key) {
      spec._img = raster(spec, pxW, pxH, vb);
      spec._imgKey = key;
    }
    ctx.putImageData(spec._img, Math.round(g.x * dpr), Math.round(g.y * dpr));
    // draw at css scale: putImageData ignores the transform, which is what we want

    // hum guides
    if (opts.showHum && opts.hum && opts.hum.length) {
      var hzMax = (vb - 1) * spec.binHz;
      opts.hum.forEach(function (h) {
        if (!(h.hz > 0 && h.hz < hzMax)) return;
        var y = g.y + g.ph * (1 - h.hz / hzMax);
        var bw = Math.max(0, (h.width_hz || 0) / hzMax * g.ph);
        if (bw > 1.5) {
          ctx.fillStyle = "rgba(120, 220, 255, 0.10)";
          ctx.fillRect(g.x, y - bw, g.pw, bw * 2);
        }
        ctx.strokeStyle = "rgba(120, 220, 255, 0.55)";
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(g.x, Math.round(y) + 0.5); ctx.lineTo(g.x + g.pw, Math.round(y) + 0.5); ctx.stroke();
      });
    }

    // frame + axes
    ctx.strokeStyle = line; ctx.lineWidth = 1;
    ctx.strokeRect(g.x - 0.5, g.y - 0.5, g.pw + 1, g.ph + 1);
    ctx.fillStyle = ink;
    ctx.font = "11px ui-monospace, SFMono-Regular, Menlo, monospace";
    var hzTop = (vb - 1) * spec.binHz;
    var fstep = hzTop <= 5000 ? 500 : hzTop <= 9000 ? 1000 : 2000;
    while (hzTop / fstep > g.ph / 22) fstep *= 2;
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    for (var f = 0; f <= hzTop + spec.binHz; f += fstep) {
      var fy = Math.round(g.y + g.ph * (1 - f / hzTop));
      ctx.fillText(f === 0 ? "0" : (f / 1000) + " k", g.x - 6, Math.min(Math.max(fy, g.y + 6), g.y + g.ph - 1));
      ctx.fillRect(g.x - 3, fy, 3, 1);
    }
    var dur = spec.duration;
    var tstep = niceStep(dur, Math.max(2, Math.floor(g.pw / 70)));
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    var t0 = opts.epoch ? Math.ceil(opts.epoch / tstep) * tstep - opts.epoch : 0;
    for (var t = t0; t <= dur + 1e-6; t += tstep) {
      var tx = Math.round(g.x + g.pw * t / dur);
      ctx.fillRect(tx, g.y + g.ph, 1, 3);
      var label = opts.epoch ? fmtClock(opts.epoch + t, tstep) : fmtRel(t, tstep);
      var tw = ctx.measureText(label).width;
      if (tx - tw / 2 < 0 || tx + tw / 2 > g.w) continue;
      ctx.fillText(label, tx, g.y + g.ph + 5);
    }
    return g;
  }

  // ------------------------------------------------------------- attach

  // Overlay on top of a canvas: playhead, dimmed outside a region, hover
  // readout, click/drag/keyboard seeking. `host` must contain the canvas.
  // opts: {getTime(), isPlaying(), onSeek(t), keyboard, label, maxHz, epoch,
  //        hum, showHum, region:{from,to}, seekRegionOnly}
  function attach(host, canvas, spec, opts) {
    opts = opts || {};
    var o = {};
    var geom = null, raf = 0, dragging = false, lastAria = 0, dead = false;
    if (window.getComputedStyle(host).position === "static") host.style.position = "relative";
    var head = document.createElement("div"); head.className = "spec-playhead"; head.hidden = true;
    var dimL = document.createElement("div"), dimR = document.createElement("div");
    dimL.className = dimR.className = "spec-dim";
    var tip = document.createElement("div"); tip.className = "spec-tip"; tip.hidden = true;
    [dimL, dimR, head, tip].forEach(function (n) { host.appendChild(n); });
    var keyboard = opts.keyboard !== false;
    if (keyboard) {
      host.tabIndex = 0;
      host.setAttribute("role", "slider");
      host.setAttribute("aria-label", opts.label || "Recording position");
      host.setAttribute("aria-valuemin", "0");
    }

    function set(k, v) { opts[k] = v; }
    function redraw() {
      if (dead) return;
      geom = draw(canvas, spec, opts);
      var r = opts.region;
      var dur = spec.duration;
      function px(t) { return geom.x + geom.pw * Math.min(1, Math.max(0, t / dur)); }
      if (r) {
        dimL.hidden = dimR.hidden = false;
        dimL.style.left = geom.x + "px"; dimL.style.top = geom.y + "px";
        dimL.style.width = (px(r.from) - geom.x) + "px"; dimL.style.height = geom.ph + "px";
        dimR.style.left = px(r.to) + "px"; dimR.style.top = geom.y + "px";
        dimR.style.width = (geom.x + geom.pw - px(r.to)) + "px"; dimR.style.height = geom.ph + "px";
      } else { dimL.hidden = dimR.hidden = true; }
      head.style.top = geom.y + "px"; head.style.height = geom.ph + "px";
      host.setAttribute("aria-valuemax", String(Math.round(dur * 10) / 10));
      update(true);
    }

    function update(force) {
      if (dead || !geom) return;
      var t = opts.getTime ? opts.getTime() : 0;
      var dur = spec.duration;
      if (t < 0 || t > dur || !isFinite(t)) { head.hidden = true; }
      else {
        head.hidden = false;
        head.style.transform = "translateX(" + (geom.x + geom.pw * t / dur - 0.5).toFixed(2) + "px)";
      }
      var ts = now();
      if (keyboard && (force || ts - lastAria > 250)) {
        lastAria = ts;
        host.setAttribute("aria-valuenow", String(Math.round(Math.max(0, t) * 10) / 10));
        host.setAttribute("aria-valuetext", (Math.max(0, t)).toFixed(1) + " of " + dur.toFixed(1) + " seconds");
      }
    }

    function loop() {
      raf = 0;
      if (dead) return;
      update(false);
      if (opts.isPlaying && opts.isPlaying() || dragging) raf = requestAnimationFrame(loop);
    }
    function kick() { if (!raf && !dead) raf = requestAnimationFrame(loop); }

    function timeAt(ev) {
      var rect = canvas.getBoundingClientRect();
      var x = ev.clientX - rect.left - geom.x;
      return Math.min(spec.duration, Math.max(0, x / geom.pw * spec.duration));
    }
    function binAt(ev) {
      var rect = canvas.getBoundingClientRect();
      var y = ev.clientY - rect.top - geom.y;
      var vb = visibleBins(spec, Math.min(opts.maxHz || 20000, spec.rate / 2));
      var frac = 1 - Math.min(1, Math.max(0, y / geom.ph));
      return Math.round(frac * (vb - 1));
    }
    function inPlot(ev) {
      var rect = canvas.getBoundingClientRect();
      var x = ev.clientX - rect.left, y = ev.clientY - rect.top;
      return x >= geom.x && x <= geom.x + geom.pw && y >= geom.y && y <= geom.y + geom.ph;
    }
    function seekable(t) {
      var r = opts.region;
      return !(r && opts.seekRegionOnly && (t < r.from || t > r.to));
    }
    function seekTo(t) {
      if (!seekable(t)) return;
      if (opts.onSeek) opts.onSeek(t);
      update(true);
    }

    function onDown(ev) {
      if (!geom || ev.button || !inPlot(ev)) return;
      var t = timeAt(ev);
      if (!seekable(t)) return;
      dragging = true;
      try { host.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
      seekTo(t); kick();
      if (keyboard) host.focus({ preventScroll: true });
    }
    function onMove(ev) {
      if (!geom) return;
      if (dragging) seekTo(timeAt(ev));
      if (ev.pointerType === "touch" && !dragging) return;
      if (!inPlot(ev) && !dragging) { tip.hidden = true; return; }
      var t = timeAt(ev), bin = binAt(ev);
      var hz = bin * spec.binHz;
      var c = Math.min(spec.cols - 1, Math.floor(t / spec.hopS));
      var d = spec.silent[c] ? null : spec.db[c * spec.bins + Math.min(bin, spec.bins - 1)];
      var when = opts.epoch ? fmtClock(opts.epoch + t, 1) : t.toFixed(1) + " s";
      tip.textContent = when + " · " + (hz >= 1000 ? (hz / 1000).toFixed(1) + " kHz" : Math.round(hz) + " Hz") +
        (d === null ? " · silence" : " · " + Math.round(d) + " dB");
      tip.hidden = false;
      var rect = host.getBoundingClientRect();
      var tx = ev.clientX - rect.left + 12;
      if (tx + 170 > rect.width) tx = ev.clientX - rect.left - 170;
      tip.style.transform = "translate(" + Math.max(0, tx) + "px," + Math.max(0, ev.clientY - rect.top - 28) + "px)";
    }
    function onUp() { dragging = false; }
    function onLeave() { if (!dragging) tip.hidden = true; }
    function onKey(ev) {
      if (!keyboard) return;
      var t = opts.getTime ? opts.getTime() : 0, step = ev.shiftKey ? 10 : 2, n = null;
      if (ev.key === "ArrowLeft") n = t - step;
      else if (ev.key === "ArrowRight") n = t + step;
      else if (ev.key === "Home") n = 0;
      else if (ev.key === "End") n = spec.duration;
      if (n === null) return;
      ev.preventDefault();
      seekTo(Math.min(spec.duration, Math.max(0, n)));
    }
    host.addEventListener("pointerdown", onDown);
    host.addEventListener("pointermove", onMove);
    host.addEventListener("pointerup", onUp);
    host.addEventListener("pointercancel", onUp);
    host.addEventListener("pointerleave", onLeave);
    host.addEventListener("keydown", onKey);
    var ro = null;
    if (typeof ResizeObserver !== "undefined") {
      var lastW = 0, lastH = 0;
      ro = new ResizeObserver(function () {
        var w = canvas.clientWidth, h = canvas.clientHeight;
        if (w === lastW && h === lastH) return;
        lastW = w; lastH = h;
        if (w > 0 && h > 0) redraw();
      });
      ro.observe(canvas);
    }

    redraw();
    return {
      set: set, redraw: redraw, update: function () { update(true); }, kick: kick,
      geometry: function () { return geom; },
      destroy: function () {
        dead = true;
        if (raf) cancelAnimationFrame(raf);
        if (ro) ro.disconnect();
        host.removeEventListener("pointerdown", onDown);
        host.removeEventListener("pointermove", onMove);
        host.removeEventListener("pointerup", onUp);
        host.removeEventListener("pointercancel", onUp);
        host.removeEventListener("pointerleave", onLeave);
        host.removeEventListener("keydown", onKey);
        [dimL, dimR, head, tip].forEach(function (n) { if (n.parentNode) n.parentNode.removeChild(n); });
      }
    };
  }

  var api = {
    makeFFT: makeFFT, hann: hann, compute: compute, decode: decode, draw: draw,
    attach: attach, colourRange: colourRange, LUT: LUT, NFFT: NFFT, MAX_COLS: MAX_COLS
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof window !== "undefined") window.MarcellusSpectrogram = api;
})();
