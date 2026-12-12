/* CarrierShield "Field Study" — iron-filings magnetic field (Canvas 2D, no deps).
   Each rule that fired is a dipole magnet sized by its real risk_engine.py points.
   Clicking a magnet (or its row) lifts that rule and rescores with the engine's own
   semantics: sum, credits voided by cancellation/suspension codes, clamp 0–100.
   Strict-CSP safe: no inline styles, no innerHTML with data; the server-rendered
   list and score stay fully readable without JS. */
(function () {
  "use strict";

  var roots = document.querySelectorAll("[data-field]");
  if (!roots.length) { return; }

  var DPR = Math.min(2, window.devicePixelRatio || 1);
  var RMQ = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : { matches: false };
  function RM() { return !!RMQ.matches; }
  function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }
  function lerp(a, b, t) { return a + (b - a) * t; }
  function now() { return performance.now() / 1000; }
  function ptsText(p) { return p > 0 ? "+" + p : p < 0 ? "−" + Math.abs(p) : "0 · logged"; }

  var SEVC = { critical: "#EE7246", high: "#EE7246", moderate: "#E0AE4C", low: "#E0AE4C", positive: "#74CBAE", info: "#A4ADB7" };
  var COL = ["rgba(236,230,218,.2)", "rgba(236,230,218,.44)", "rgba(236,230,218,.82)", "rgba(238,114,70,.95)",
    "rgba(224,174,76,.92)", "rgba(116,203,174,.92)", "rgba(236,230,218,.07)"];
  // [x, y, dipole angle] as fractions of the canvas. Wide hero keeps magnets between copy and instrument.
  var SLOT_W = [[.56, .24, .4], [.66, .57, 2.3], [.535, .78, -.8], [.705, .3, 1.2], [.6, .45, -2.5], [.7, .84, .9], [.63, .12, 1.9], [.55, .62, .2]];
  var SLOT_N = [[.27, .26, .4], [.72, .36, 2.3], [.38, .7, -.8], [.8, .76, 1.2], [.2, .55, -2.5], [.6, .14, .9], [.5, .5, 1.7], [.86, .18, -1.4]];

  function parseDot(v) {
    var d = String(v || "").trim().replace(/^(us\s*dot|dot)\s*[#:.\-]?\s*/i, "").replace(/[\s,.\-]/g, "");
    return /^\d{1,8}$/.test(d) ? String(parseInt(d, 10)) : null;
  }

  function makeField(root) {
    var cv = root.querySelector("[data-field-canvas]");
    var ctx = cv && cv.getContext ? cv.getContext("2d") : null;
    var mode = root.getAttribute("data-field-mode") || "record";
    var fxEl = root.querySelector("[data-field-fx]");
    var scEl = root.querySelector("[data-field-score]");
    var lvEl = root.querySelector("[data-field-level]");
    var wiEl = root.querySelector("[data-field-whatif]");
    var tipEl = root.querySelector("[data-field-tip]");
    var resetBtn = root.querySelector("[data-field-reset]");
    var badge = root.querySelector("[data-field-badge]");
    var dotEl = root.querySelector("[data-field-dot]");
    var liveEl = root.querySelector("[data-field-live]");
    var liveName = root.querySelector("[data-field-live-name]");
    var liveLink = root.querySelector("[data-field-live-link]");
    var inst = root.querySelector(".fs-inst");
    var form = root.querySelector("[data-field-lookup]");
    var presetBtns = Array.prototype.slice.call(root.querySelectorAll("[data-preset]"));
    var voids = (root.getAttribute("data-void-codes") || "").split(/\s+/).filter(Boolean);
    var tiers = (root.getAttribute("data-tiers") || "70:CRITICAL 45:HIGH 25:MODERATE 0:LOW").split(/\s+/).map(function (t) {
      var p = t.split(":"); return [parseInt(p[0], 10), p[1]];
    }).sort(function (a, b) { return b[0] - a[0]; });
    var TIP0 = tipEl ? tipEl.textContent : "";

    var factors = [], off = {}, base = scEl ? parseInt(scEl.textContent, 10) : 0, label = "";
    // A record whose supplemental checks did not all answer never reads LOW.
    var incomplete = root.hasAttribute("data-field-incomplete");
    var W = 0, H = 0, N = 0, g = 12, K = 1, eps = 900, FX, FY, FA, FB, poles = [], zones = [], wide = false;
    var tmx = -1e4, tmy = 0, pmx = -1e4, pmy = 0, ph = 0, phT = 0, visible = true, dirty = true, rs = 7, raf = 0;
    function rand() { rs = (rs * 16807) % 2147483647; return rs / 2147483647; }

    function level(s) {
      var l = "LOW";
      for (var i = 0; i < tiers.length; i++) { if (s >= tiers[i][0]) { l = tiers[i][1]; break; } }
      return incomplete && l === "LOW" ? "INCOMPLETE" : l;
    }
    function rescore() {
      var on = factors.filter(function (f) { return !off[f.code]; });
      var vd = on.some(function (f) { return voids.indexOf(f.code) !== -1; });
      var s = 0;
      on.forEach(function (f) { if (vd && f.pts < 0) { return; } s += f.pts; });
      s = clamp(s, 0, 100);
      return { score: s, level: level(s) };
    }
    function liftedCount() { return Object.keys(off).filter(function (k) { return off[k]; }).length; }

    function countTo(to) {
      if (!scEl) { return; }
      var from = parseInt(scEl.textContent, 10);
      cancelAnimationFrame(scEl._raf || 0);
      if (RM() || isNaN(from) || from === to) { scEl.textContent = String(to); return; }
      var t0 = now();
      (function step() {
        var p = clamp((now() - t0) / 0.45, 0, 1), e = 1 - Math.pow(1 - p, 3);
        scEl.textContent = String(Math.round(lerp(from, to, e)));
        if (p < 1) { scEl._raf = requestAnimationFrame(step); }
      })();
    }

    function render() {
      var r = rescore(), n = liftedCount();
      countTo(r.score);
      if (lvEl) { lvEl.textContent = r.level; lvEl.setAttribute("data-l", r.level); }
      if (wiEl) {
        wiEl.hidden = n === 0;
        wiEl.textContent = n ? "What-if · " + n + " rule" + (n === 1 ? "" : "s") + " lifted · engine score " + base : "";
      }
      if (fxEl) {
        fxEl.querySelectorAll("li[data-code]").forEach(function (li) {
          var b = li.querySelector("button.fx-btn");
          if (b) { b.setAttribute("aria-pressed", off[li.getAttribute("data-code")] ? "true" : "false"); }
        });
      }
      root.setAttribute("data-field-score-now", String(r.score));
      dirty = true;
      kick();
    }

    function toggle(code) {
      var f = factors.filter(function (x) { return x.code === code; })[0];
      if (!f || f.pts === 0) { return; }
      off[code] = !off[code];
      if (tipEl) { tipEl.textContent = off[code] ? "Lifted " + code : TIP0; }
      render();
    }

    function readFactors() {
      factors = [];
      if (fxEl) {
        fxEl.querySelectorAll("li[data-code]").forEach(function (li) {
          factors.push({ code: li.getAttribute("data-code"), pts: parseInt(li.getAttribute("data-pts"), 10) || 0, sev: li.getAttribute("data-sev") || "info" });
          var b = li.querySelector("button.fx-btn");
          if (b && !b._bound) { b._bound = true; b.addEventListener("click", function () { toggle(li.getAttribute("data-code")); }); }
        });
      }
      off = {};
      placePoles(false);
    }

    function placePoles(keep) {
      var S = wide ? SLOT_W : SLOT_N, old = poles;
      poles = factors.map(function (f, i) {
        var s = S[i % S.length], wrap = Math.floor(i / S.length) * 0.06;
        var o = keep ? old.filter(function (p) { return p.code === f.code; })[0] : null;
        return { code: f.code, pts: f.pts, sev: f.sev, x: (s[0] + wrap) * W, y: (s[1] + wrap) * H, ux: Math.cos(s[2]), uy: Math.sin(s[2]), s: o ? o.s : 0, v: 0, lab: null };
      });
    }

    function layout() {
      wide = mode === "preset" && root.clientWidth > 980;
      g = W < 600 ? 11 : 12;
      var cols = Math.ceil(W / g) + 1, rows = Math.ceil(H / g) + 1, i = 0;
      N = cols * rows;
      FX = new Float32Array(N); FY = new Float32Array(N); FA = new Float32Array(N); FB = new Uint8Array(N); rs = 7;
      for (var r = 0; r < rows; r++) {
        for (var c = 0; c < cols; c++) {
          FX[i] = c * g + (r % 2 ? g * 0.5 : 0) + (rand() - 0.5) * g * 0.7;
          FY[i] = r * g + (rand() - 0.5) * g * 0.7;
          FA[i] = (rand() - 0.5) * 0.4; i++;
        }
      }
      var sf = clamp(Math.min(W, H * 1.6) / 1100, 0.7, 1.15);
      K = 520 * sf * sf; eps = 900 * sf;
      zones = [];
      if (wide) {
        var hr = cv.getBoundingClientRect();
        [".fs-eye", "h1", ".fs-low"].forEach(function (sel) {
          var el = root.querySelector(sel); if (!el) { return; }
          var b = el.getBoundingClientRect();
          zones.push([b.left - hr.left - 16, b.top - hr.top - 12, b.right - hr.left + 16, b.bottom - hr.top + 12]);
        });
      }
      root.setAttribute("data-field-filings", String(N));
      placePoles(true);
    }

    function fit() {
      var r = cv.getBoundingClientRect(), w = Math.max(2, Math.round(r.width * DPR)), h = Math.max(2, Math.round(r.height * DPR));
      if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
      if (Math.abs(r.width - W) > 0.5 || Math.abs(r.height - H) > 0.5 || !FX) { W = r.width; H = r.height; layout(); }
    }

    function frame(t) {
      fit();
      var rm = RM(), moving = false, i, j;
      for (i = 0; i < poles.length; i++) {
        var p = poles[i], tg = (off[p.code] || p.pts === 0) ? 0 : Math.abs(p.pts) * K;
        if (rm) { p.s = tg; p.v = 0; } else { p.v += (tg - p.s) * 0.07; p.v *= 0.78; p.s += p.v; if (Math.abs(tg - p.s) > 0.5 || Math.abs(p.v) > 0.5) { moving = true; } }
      }
      ph = lerp(ph, rm ? 0 : phT, rm ? 1 : 0.1); pmx = lerp(pmx, tmx, rm ? 1 : 0.2); pmy = lerp(pmy, tmy, rm ? 1 : 0.2);
      var pa = t * 0.9, pux = Math.cos(pa), puy = Math.sin(pa), pS = ph * 10 * K, rate = rm ? 1 : 0.13, np = poles.length;
      for (i = 0; i < N; i++) {
        var x = FX[i], y = FY[i], bx = 1, by = 0, best = -1, bm = 1.7;
        for (j = 0; j < np; j++) {
          var q = poles[j]; if (q.s < 1) { continue; }
          var dx = x - q.x, dy = y - q.y, r2 = dx * dx + dy * dy + eps, ir = 1 / Math.sqrt(r2), ux = dx * ir, uy = dy * ir;
          var sg = q.pts < 0 ? -1 : 1, mx = q.ux * q.s * sg, my = q.uy * q.s * sg, dt = mx * ux + my * uy;
          var fx = (2 * dt * ux - mx) / r2, fy = (2 * dt * uy - my) / r2;
          bx += fx; by += fy;
          var mg = Math.abs(fx) + Math.abs(fy); if (mg > bm) { bm = mg; best = j; }
        }
        if (pS > 1) {
          var ddx = x - pmx, ddy = y - pmy, rr = ddx * ddx + ddy * ddy + eps, iir = 1 / Math.sqrt(rr), vx = ddx * iir, vy = ddy * iir;
          var mmx = pux * pS, mmy = puy * pS, d2 = mmx * vx + mmy * vy;
          bx += (2 * d2 * vx - mmx) / rr; by += (2 * d2 * vy - mmy) / rr;
        }
        var da = Math.atan2(by, bx) - FA[i]; da -= Math.PI * Math.round(da / Math.PI); FA[i] += da * rate;
        if (Math.abs(da) > 0.02) { moving = true; }
        var M = Math.hypot(bx, by), b = M < 1.5 ? 0 : M < 3.2 ? 1 : 2;
        if (best >= 0) { var sv = poles[best].sev; b = (sv === "high" || sv === "critical") ? 3 : (sv === "moderate" || sv === "low") ? 4 : sv === "positive" ? 5 : b; }
        for (var z = 0; z < zones.length; z++) { var Z = zones[z]; if (x > Z[0] && x < Z[2] && y > Z[1] && y < Z[3]) { b = 6; break; } }
        FB[i] = b;
      }
      ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
      ctx.fillStyle = "#0C0C0B"; ctx.fillRect(0, 0, W, H);
      ctx.lineCap = "round"; ctx.lineWidth = 1.15;
      var L0 = g * 0.4;
      for (var k = 0; k < 7; k++) {
        var Lk = k >= 2 && k < 6 ? L0 * 1.15 : L0;
        ctx.strokeStyle = COL[k]; ctx.beginPath();
        for (i = 0; i < N; i++) {
          if (FB[i] !== k) { continue; }
          var cx = Math.cos(FA[i]) * Lk, cy = Math.sin(FA[i]) * Lk;
          ctx.moveTo(FX[i] - cx, FY[i] - cy); ctx.lineTo(FX[i] + cx, FY[i] + cy);
        }
        ctx.stroke();
      }
      if (mode === "preset" && !wide && label) {
        ctx.font = '600 10px "JetBrains Mono", monospace'; ctx.textBaseline = "middle";
        var tw = ctx.measureText(label).width + 14;
        ctx.fillStyle = "#ECE6DA"; ctx.fillRect(12, 12, tw, 20); ctx.fillStyle = "#0C0C0B"; ctx.fillText(label, 19, 22.5);
      }
      ctx.font = '500 11px "JetBrains Mono", monospace'; ctx.textBaseline = "middle";
      var rEdge = wide && inst ? W - (inst.offsetWidth + 32) - 12 : W - 8;
      poles.forEach(function (p) {
        var isOff = !!off[p.code], col = SEVC[p.sev] || SEVC.info, vis = p.pts === 0 ? 1 : clamp(p.s / (Math.abs(p.pts) * K || 1), 0, 1);
        if (p.pts === 0) { ctx.strokeStyle = col; ctx.lineWidth = 1.3; ctx.strokeRect(p.x - 4.5, p.y - 4.5, 9, 9); }
        else {
          var rad = 4 + Math.abs(p.pts) * 0.15; ctx.beginPath(); ctx.arc(p.x, p.y, rad, 0, Math.PI * 2);
          if (isOff) { ctx.strokeStyle = col; ctx.lineWidth = 1.4; ctx.stroke(); }
          else { ctx.fillStyle = col; ctx.fill(); ctx.strokeStyle = "#0C0C0B"; ctx.lineWidth = 2.5; ctx.stroke(); }
        }
        var txt = p.code + "  " + ptsText(p.pts), w = ctx.measureText(txt).width + 16;
        var lx = p.x + 18; if (lx + w > rEdge) { lx = p.x - 18 - w; }
        lx = clamp(lx, 8, Math.max(8, W - w - 8));
        var ly = clamp(p.y - 18, 14, H - 14);
        ctx.globalAlpha = isOff ? 0.55 : Math.max(0.25, vis);
        ctx.fillStyle = "rgba(12,12,11,.92)"; ctx.fillRect(lx, ly - 11, w, 22);
        ctx.strokeStyle = isOff ? "rgba(236,230,218,.3)" : col; ctx.lineWidth = 1; ctx.strokeRect(lx + 0.5, ly - 10.5, w - 1, 21);
        ctx.fillStyle = isOff ? "#A8A296" : "#ECE6DA"; ctx.fillText(txt, lx + 8, ly + 0.5);
        if (isOff) { ctx.fillRect(lx + 8, ly, w - 16, 1); }
        ctx.globalAlpha = 1; p.lab = [lx, ly - 11, w, 22];
      });
      if (!cv.classList.contains("is-live")) { cv.classList.add("is-live"); root.setAttribute("data-field-ready", "1"); }
      dirty = false;
      return moving || ph > 0.01 || phT > 0;
    }

    function tick(ms) {
      raf = 0;
      if (!visible || document.hidden) { return; }
      var more = frame(ms / 1000);
      if (more && !RM()) { raf = requestAnimationFrame(tick); }
      else if (dirty) { raf = requestAnimationFrame(tick); }
    }
    function kick() { dirty = true; if (!raf && ctx) { raf = requestAnimationFrame(tick); } }

    function setPressed(key) {
      presetBtns.forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-preset") === key ? "true" : "false"); });
    }
    function setRecord(dot, badgeText, isLive) {
      if (dotEl) { dotEl.textContent = "USDOT " + dot; }
      if (badge) { badge.textContent = badgeText; badge.classList.toggle("is-live", !!isLive); }
      label = (isLive ? "LIVE FMCSA RECORD" : "SYNTHETIC EXAMPLE") + " · USDOT " + dot;
    }

    function loadPreset(key) {
      var tpl = root.querySelector('template[data-field-preset-tpl="' + key + '"]');
      if (!tpl || !fxEl) { return false; }
      while (fxEl.firstChild) { fxEl.removeChild(fxEl.firstChild); }
      fxEl.appendChild(tpl.content.cloneNode(true));
      base = parseInt(tpl.getAttribute("data-score"), 10) || 0;
      incomplete = false;
      setPressed(key); setRecord(tpl.getAttribute("data-dot"), "SYNTHETIC EXAMPLE", false);
      if (liveEl) { liveEl.hidden = true; }
      if (tipEl) { tipEl.textContent = TIP0; }
      readFactors(); render();
      return true;
    }

    function liveItem(f) {
      var li = document.createElement("li"), pts = parseInt(f.points, 10) || 0, sev = String(f.severity || "info");
      li.className = "fx sev-" + sev.replace(/[^a-z]/g, "");
      li.setAttribute("data-code", String(f.code)); li.setAttribute("data-pts", String(pts)); li.setAttribute("data-sev", sev);
      var el = document.createElement(pts ? "button" : "span");
      el.className = pts ? "fx-btn" : "fx-btn fx-static";
      if (pts) { el.type = "button"; el.setAttribute("aria-pressed", "false"); el.title = "Lift " + f.code + " for a what-if rescore"; }
      var i = document.createElement("i"), s = document.createElement("span"), e = document.createElement("em");
      i.setAttribute("aria-hidden", "true"); s.textContent = String(f.code); e.textContent = ptsText(pts);
      el.appendChild(i); el.appendChild(s); el.appendChild(e); li.appendChild(el);
      return li;
    }

    function loadLive(dot, data) {
      var risk = data.risk || {}, carrier = data.carrier || {};
      while (fxEl.firstChild) { fxEl.removeChild(fxEl.firstChild); }
      (risk.factors || []).forEach(function (f) { fxEl.appendChild(liveItem(f)); });
      base = parseInt(risk.score, 10) || 0;
      incomplete = risk.complete === false;
      setPressed(""); setRecord(carrier.dot_number || dot, "LIVE FMCSA RECORD", true);
      if (liveEl) {
        liveEl.hidden = false;
        if (liveName) { liveName.textContent = String(carrier.legal_name || "USDOT " + dot) + (risk.factors && risk.factors.length ? "" : " — no rule fired."); }
        if (liveLink) { liveLink.href = "/carrier/" + encodeURIComponent(carrier.dot_number || dot); }
      }
      if (tipEl) { tipEl.textContent = TIP0; }
      readFactors(); render();
    }

    // ── wiring ──
    readFactors();
    if (resetBtn) { resetBtn.addEventListener("click", function () { off = {}; if (tipEl) { tipEl.textContent = TIP0; } render(); }); }
    presetBtns.forEach(function (b) {
      function go(ev) { if (loadPreset(b.getAttribute("data-preset"))) { ev.preventDefault(); } }
      b.addEventListener("click", go);
      b.addEventListener("keydown", function (ev) { if (ev.key === " ") { go(ev); } });
    });
    var pressed = presetBtns.filter(function (b) { return b.getAttribute("aria-pressed") === "true"; })[0];
    if (pressed) { setRecord((dotEl ? dotEl.textContent : "").replace(/^USDOT\s*/, ""), "SYNTHETIC EXAMPLE", false); }

    if (form && fxEl && window.fetch) {
      form.addEventListener("submit", function (ev) {
        var input = form.querySelector("input[name='q']"), dot = parseDot(input ? input.value : "");
        if (!dot) { return; }  // company names go to the real /search page
        var synth = presetBtns.map(function (b) { return b.getAttribute("data-preset"); }).filter(function (k) {
          var t = root.querySelector('template[data-field-preset-tpl="' + k + '"]'); return t && t.getAttribute("data-dot") === dot;
        })[0];
        ev.preventDefault();
        if (synth) { loadPreset(synth); return; }
        var btn = form.querySelector("button[type='submit']");
        if (btn) { btn.disabled = true; }
        if (tipEl) { tipEl.textContent = "Measuring USDOT " + dot + "…"; }
        fetch("/api/v1/carrier/" + encodeURIComponent(dot), { headers: { Accept: "application/json" } })
          .then(function (resp) { if (!resp.ok) { throw new Error(String(resp.status)); } return resp.json(); })
          .then(function (data) { loadLive(dot, data); })
          // Not a live USDOT answer: /search reads the raw input, so bare digits that are an MC
          // docket get "No USDOT n; did you mean MC-n?" instead of a dead end.
          .catch(function () { window.location.href = "/search?q=" + encodeURIComponent(input ? input.value.trim() : dot); })
          .then(function () { if (btn) { btn.disabled = false; } });
      });
    }

    if (!ctx) { return; }
    cv.addEventListener("pointermove", function (e) {
      var r = cv.getBoundingClientRect(); tmx = e.clientX - r.left; tmy = e.clientY - r.top;
      if (pmx < -9e3) { pmx = tmx; pmy = tmy; }
      phT = e.pointerType === "mouse" ? 1 : 0; if (phT) { kick(); }
    });
    cv.addEventListener("pointerleave", function () { phT = 0; kick(); });
    cv.addEventListener("click", function (e) {
      var r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top, hit = null, bd = 30;
      poles.forEach(function (p) {
        if (p.pts === 0) { return; }
        var d = Math.hypot(x - p.x, y - p.y); if (d < bd) { bd = d; hit = p; }
        if (p.lab && x >= p.lab[0] && x <= p.lab[0] + p.lab[2] && y >= p.lab[1] && y <= p.lab[1] + p.lab[3]) { hit = p; }
      });
      if (hit) { toggle(hit.code); }
    });
    if ("IntersectionObserver" in window) {
      new IntersectionObserver(function (es) { visible = es[0].isIntersecting; if (visible) { kick(); } }).observe(cv);
    }
    document.addEventListener("visibilitychange", function () { if (!document.hidden) { kick(); } });
    window.addEventListener("resize", kick);
    if (RMQ.addEventListener) { RMQ.addEventListener("change", kick); }
    if (document.fonts && document.fonts.ready) { document.fonts.ready.then(kick); }
    kick();
  }

  Array.prototype.forEach.call(roots, makeField);
})();
