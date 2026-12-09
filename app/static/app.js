/* CarrierShield by VelaGrid — progressive enhancement (no deps, strict-CSP safe:
   no inline styles, no el.style — only classes, attributes and SVG presentation attributes). */
(function () {
  "use strict";

  var reduceMotion = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  // ---------------------------------------------------------------------------
  // 1. Pro Early Access & Carrier Watchlist lead forms
  // ---------------------------------------------------------------------------
  document.querySelectorAll("form[data-lead-form]").forEach(function (form) {
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var statusEl = form.querySelector("[data-lead-status]");
      var submitBtn = form.querySelector("button[type='submit']");
      if (statusEl) {
        statusEl.className = "alert hidden";
        statusEl.textContent = "";
      }
      if (submitBtn) {
        submitBtn.disabled = true;
      }

      var payload = {
        email: (form.querySelector("[name='email']") || {}).value || "",
        company: (form.querySelector("[name='company']") || {}).value || "",
        fleet_volume: (form.querySelector("[name='fleet_volume']") || {}).value || "",
        source: (form.querySelector("[name='source']") || {}).value || "homepage",
        dot_number: (form.querySelector("[name='dot_number']") || {}).value || "",
        website: (form.querySelector("[name='website']") || {}).value || ""
      };

      try {
        var resp = await fetch("/api/v1/leads", {
          method: "POST",
          headers: { "Content-Type": "application/json", "Accept": "application/json" },
          body: JSON.stringify(payload)
        });
        var data = await resp.json();
        if (!resp.ok) {
          var errMsg = (data && (data.detail || data.message)) || "Unable to submit request.";
          if (Array.isArray(errMsg) && errMsg.length > 0 && errMsg[0].msg) {
            errMsg = errMsg[0].msg;
          }
          if (statusEl) {
            statusEl.className = "alert alert-error";
            statusEl.textContent = String(errMsg);
          }
        } else {
          if (statusEl) {
            statusEl.className = "alert alert-success";
            statusEl.textContent = data.message || "Request received.";
            if (data.checkout_url) {
              var linkWrap = document.createElement("div");
              linkWrap.className = "mt-12";
              var anchor = document.createElement("a");
              anchor.href = data.checkout_url;
              anchor.className = "btn btn-primary btn-sm";
              anchor.rel = "noopener noreferrer";
              anchor.textContent = "Continue to Pro Checkout";
              linkWrap.appendChild(anchor);
              statusEl.appendChild(linkWrap);
            }
          }
          form.reset();
        }
      } catch (_err) {
        if (statusEl) {
          statusEl.className = "alert alert-error";
          statusEl.textContent = "Network error while submitting. Please try again.";
        }
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
        }
      }
    });
  });

  // ---------------------------------------------------------------------------
  // 2. Batch Screener sample loader
  // ---------------------------------------------------------------------------
  var sampleBtn = document.querySelector("[data-load-batch-sample]");
  var batchInput = document.querySelector("#batch-dots");
  if (sampleBtn && batchInput) {
    sampleBtn.addEventListener("click", function () {
      batchInput.value = "264184\n239039\n80806\n21800\n125550";
      batchInput.focus();
    });
  }

  // ---------------------------------------------------------------------------
  // 3. Copy buttons ("Copy" -> green "Copied ✓")
  // ---------------------------------------------------------------------------
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.className = "visually-hidden";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_e) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(
        function () { return true; },
        function () { return fallbackCopy(text); }
      );
    }
    return Promise.resolve(fallbackCopy(text));
  }

  function flashCopy(btn, ok) {
    btn.textContent = ok ? "Copied ✓" : "Press Ctrl+C";
    btn.classList.toggle("is-copied", ok);
    if (btn._resetTimer) {
      clearTimeout(btn._resetTimer);
    }
    btn._resetTimer = setTimeout(function () {
      btn.textContent = "Copy";
      btn.classList.remove("is-copied");
    }, 1800);
  }

  function snippetText(el) {
    // Copy only the runnable snippet: drop the "$" prompt, sample output and notes.
    var clone = el.cloneNode(true);
    clone.querySelectorAll(".tok-prompt, .tok-out").forEach(function (n) { n.remove(); });
    return clone.textContent.trim();
  }

  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    var target = document.querySelector(btn.getAttribute("data-copy-target"));
    if (!target) {
      return;
    }
    btn.hidden = false;
    btn.addEventListener("click", function () {
      copyText(snippetText(target)).then(function (ok) { flashCopy(btn, ok); });
    });
  });

  // ---------------------------------------------------------------------------
  // 4. Batch CSV export (formula-injection safe)
  // ---------------------------------------------------------------------------
  function sanitizeCsvCell(value) {
    var str = value == null ? "" : String(value).replace(/[\r\n\t]+/g, " ").trim();
    // Defuse spreadsheet formula injection (=, +, -, @, tab, cr)
    if (/^[=+\-@\t\r]/.test(str)) {
      str = "'" + str;
    }
    // Always quote: semicolon-delimiter locales would otherwise split a cell and expose a formula.
    return '"' + str.replace(/"/g, '""') + '"';
  }

  var csvBtn = document.querySelector("[data-download-csv]");
  var batchTable = document.querySelector("#batch-results-table");
  if (csvBtn && batchTable) {
    csvBtn.addEventListener("click", function () {
      var rows = [];
      batchTable.querySelectorAll("tr").forEach(function (tr) {
        var cells = [];
        tr.querySelectorAll("th, td").forEach(function (cell) {
          var raw = cell.getAttribute("data-csv");
          cells.push(sanitizeCsvCell(raw !== null ? raw : cell.textContent));
        });
        if (cells.length > 0) {
          rows.push(cells.join(","));
        }
      });
      var blob = new Blob([rows.join("\r\n") + "\r\n"], { type: "text/csv;charset=utf-8;" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "carriershield-batch-screening.csv";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    });
  }

  // ---------------------------------------------------------------------------
  // 5. SVG risk gauge (stroke-dashoffset via setAttribute — CSP safe)
  // ---------------------------------------------------------------------------
  var TIER_CLASSES = ["gauge-low", "gauge-moderate", "gauge-high", "gauge-critical"];

  function tierFor(score) {
    if (score >= 70) { return { key: "critical", label: "Critical risk" }; }
    if (score >= 45) { return { key: "high", label: "High risk" }; }
    if (score >= 25) { return { key: "moderate", label: "Moderate risk" }; }
    return { key: "low", label: "Low risk" };
  }

  function easeOut(t) {
    return 1 - Math.pow(1 - t, 4);
  }

  function paintGauge(gauge, value) {
    var arc = gauge.querySelector("[data-gauge-arc]");
    var num = gauge.querySelector("[data-gauge-num]");
    if (arc) {
      arc.setAttribute("stroke-dashoffset", (100 - value).toFixed(2));
    }
    if (num) {
      num.textContent = String(Math.round(value));
    }
  }

  function animateGauge(gauge, from, to, duration) {
    if (gauge._raf) {
      cancelAnimationFrame(gauge._raf);
      gauge._raf = null;
    }
    if (!duration || reduceMotion) {
      paintGauge(gauge, to);
      return;
    }
    var start = null;
    function frame(ts) {
      if (start === null) {
        start = ts;
      }
      var t = Math.min(1, (ts - start) / duration);
      paintGauge(gauge, from + (to - from) * easeOut(t));
      if (t < 1) {
        gauge._raf = requestAnimationFrame(frame);
      } else {
        gauge._raf = null;
      }
    }
    gauge._raf = requestAnimationFrame(frame);
  }

  function setGaugeTier(gauge, score) {
    var tier = tierFor(score);
    TIER_CLASSES.forEach(function (c) { gauge.classList.remove(c); });
    gauge.classList.add("gauge-" + tier.key);
    var badge = gauge.querySelector("[data-gauge-badge]");
    if (badge) {
      badge.className = "badge badge-" + tier.key;
      badge.textContent = tier.label;
    }
  }

  document.querySelectorAll("[data-gauge-animate]").forEach(function (gauge) {
    var score = parseInt(gauge.getAttribute("data-score"), 10) || 0;
    if (!reduceMotion && score > 0) {
      paintGauge(gauge, 0);
      animateGauge(gauge, 0, score, 900);
    }
  });

  // ---------------------------------------------------------------------------
  // 6. Hero risk sandbox — scenario tabs
  // ---------------------------------------------------------------------------
  function wireTablist(tabs, onSelect) {
    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function () { onSelect(tab, false); });
      tab.addEventListener("keydown", function (event) {
        var next = null;
        if (event.key === "ArrowRight") { next = tabs[(index + 1) % tabs.length]; }
        if (event.key === "ArrowLeft") { next = tabs[(index - 1 + tabs.length) % tabs.length]; }
        if (event.key === "Home") { next = tabs[0]; }
        if (event.key === "End") { next = tabs[tabs.length - 1]; }
        if (next) {
          event.preventDefault();
          onSelect(next, true);
        }
      });
    });
  }

  function markSelected(tabs, active) {
    tabs.forEach(function (t) {
      var on = t === active;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.classList.toggle("is-active", on);
      t.tabIndex = on ? 0 : -1;
    });
  }

  var sandbox = document.querySelector("[data-sandbox]");
  if (sandbox) {
    var sbTabs = Array.prototype.slice.call(sandbox.querySelectorAll("[data-scenario]"));
    var sbPanel = sandbox.querySelector("[data-sb-panel]");
    var sbSwap = sandbox.querySelector("[data-sb-swap]");
    var sbGauge = sandbox.querySelector("[data-gauge]");

    wireTablist(sbTabs, function (tab, focus) {
      if (focus) {
        tab.focus();
      }
      if (tab.getAttribute("aria-selected") === "true") {
        return;
      }
      var tpl = sandbox.querySelector('template[data-sb-tpl="' + tab.getAttribute("data-scenario") + '"]');
      if (!tpl || !sbSwap || !sbGauge) {
        return;
      }
      markSelected(sbTabs, tab);
      sbPanel.setAttribute("aria-labelledby", tab.id);
      sbPanel.classList.add("is-live");
      sbSwap.replaceChildren(tpl.content.cloneNode(true));

      var from = parseInt(sbGauge.getAttribute("data-score"), 10) || 0;
      var to = parseInt(tab.getAttribute("data-score"), 10) || 0;
      sbGauge.setAttribute("data-score", String(to));
      setGaugeTier(sbGauge, to);
      animateGauge(sbGauge, from, to, 560);
    });
  }

  // ---------------------------------------------------------------------------
  // 7. API playground — tabs, Copy, ▶ Run Live
  // ---------------------------------------------------------------------------
  function span(cls, text) {
    var s = document.createElement("span");
    s.className = cls;
    s.textContent = text;
    return s;
  }

  function appendJson(out, value, depth) {
    var pad = "  ";
    var indent = new Array(depth + 1).join(pad);
    var inner = indent + pad;
    if (value === null) {
      out.appendChild(span("tok-lit", "null"));
    } else if (Array.isArray(value)) {
      if (!value.length) {
        out.appendChild(document.createTextNode("[]"));
        return;
      }
      out.appendChild(document.createTextNode("[\n"));
      value.forEach(function (item, i) {
        out.appendChild(document.createTextNode(inner));
        appendJson(out, item, depth + 1);
        out.appendChild(document.createTextNode(i < value.length - 1 ? ",\n" : "\n"));
      });
      out.appendChild(document.createTextNode(indent + "]"));
    } else if (typeof value === "object") {
      var keys = Object.keys(value);
      if (!keys.length) {
        out.appendChild(document.createTextNode("{}"));
        return;
      }
      out.appendChild(document.createTextNode("{\n"));
      keys.forEach(function (key, i) {
        out.appendChild(document.createTextNode(inner));
        out.appendChild(span("tok-key", JSON.stringify(key)));
        out.appendChild(document.createTextNode(": "));
        appendJson(out, value[key], depth + 1);
        out.appendChild(document.createTextNode(i < keys.length - 1 ? ",\n" : "\n"));
      });
      out.appendChild(document.createTextNode(indent + "}"));
    } else if (typeof value === "string") {
      out.appendChild(span("tok-str", JSON.stringify(value)));
    } else if (typeof value === "number") {
      out.appendChild(span("tok-num", String(value)));
    } else {
      out.appendChild(span("tok-lit", String(value)));
    }
  }

  function projectCarrier(data) {
    var c = (data && data.carrier) || {};
    var r = (data && data.risk) || {};
    return {
      carrier: {
        dot_number: c.dot_number,
        legal_name: c.legal_name,
        status_label: c.status_label,
        power_units: c.power_units,
        total_drivers: c.total_drivers
      },
      risk: {
        score: r.score,
        level: r.level,
        factors: (r.factors || []).map(function (f) { return { code: f.code, points: f.points }; })
      },
      cached: !!(data && data.cached),
      fetched_at: (data && data.fetched_at) || null
    };
  }

  var pg = document.querySelector("[data-playground]");
  if (pg) {
    var termTabs = Array.prototype.slice.call(pg.querySelectorAll("[data-term-tab]"));
    var copyBtn = pg.querySelector("[data-term-copy]");
    var runBtn = pg.querySelector("[data-run-live]");
    var latency = pg.querySelector("[data-latency]");
    var jsonOut = pg.querySelector("[data-json-out]");
    var snapshot = jsonOut ? jsonOut.cloneNode(true).childNodes : null;
    var snapshotNodes = snapshot ? Array.prototype.slice.call(snapshot) : [];
    var endpoint = pg.getAttribute("data-endpoint") || "/api/v1/carrier/264184";

    function activePane() {
      return pg.querySelector("[data-term-pane]:not([hidden])");
    }

    function selectTerm(tab, focus) {
      markSelected(termTabs, tab);
      var name = tab.getAttribute("data-term-tab");
      pg.querySelectorAll("[data-term-pane]").forEach(function (pane) {
        pane.hidden = pane.getAttribute("data-term-pane") !== name;
      });
      if (focus) {
        tab.focus();
      }
    }

    wireTablist(termTabs, selectTerm);

    function setLatency(text, state) {
      if (!latency) {
        return;
      }
      latency.textContent = text;
      latency.classList.remove("is-ok", "is-err", "is-loading");
      if (state) {
        latency.classList.add(state);
      }
    }

    function showJson(value, note) {
      if (!jsonOut) {
        return;
      }
      var frag = document.createDocumentFragment();
      if (note) {
        frag.appendChild(span("tok-dim tok-out", "// " + note + "\n"));
      }
      appendJson(frag, value, 0);
      jsonOut.replaceChildren(frag);
    }

    function showSnapshot(note) {
      if (!jsonOut) {
        return;
      }
      var frag = document.createDocumentFragment();
      frag.appendChild(span("tok-dim tok-out", "// " + note + "\n"));
      snapshotNodes.forEach(function (n) { frag.appendChild(n.cloneNode(true)); });
      jsonOut.replaceChildren(frag);
    }

    if (copyBtn) {
      copyBtn.hidden = false;
      copyBtn.addEventListener("click", function () {
        var pane = activePane();
        if (pane) {
          copyText(snippetText(pane)).then(function (ok) { flashCopy(copyBtn, ok); });
        }
      });
    }

    if (runBtn) {
      runBtn.hidden = false;
      runBtn.addEventListener("click", async function () {
        runBtn.disabled = true;
        runBtn.textContent = "Running…";
        setLatency("GET …", "is-loading");
        var jsonTab = pg.querySelector('[data-term-tab="json"]');
        if (jsonTab) {
          selectTerm(jsonTab, false);
        }
        var t0 = performance.now();
        try {
          var resp = await fetch(endpoint, { headers: { "Accept": "application/json" }, cache: "no-store" });
          var ms = Math.max(1, Math.round(performance.now() - t0));
          var body = null;
          try {
            body = await resp.json();
          } catch (_parse) {
            body = null;
          }
          if (resp.ok && body) {
            setLatency(resp.status + " OK · " + ms + "ms", "is-ok");
            showJson(projectCarrier(body), "live response, trimmed · full payload at " + endpoint);
          } else {
            setLatency(resp.status + " · " + ms + "ms", "is-err");
            showSnapshot("FMCSA upstream unavailable (" + resp.status + ") — showing verified snapshot");
          }
        } catch (_err) {
          setLatency("Offline", "is-err");
          showSnapshot("network unavailable — showing verified snapshot");
        } finally {
          runBtn.disabled = false;
          runBtn.textContent = "▶ Run Live";
        }
      });
    }
  }

  // ---------------------------------------------------------------------------
  // 8. Signal cards open the audit drawer at the matching rule group
  // ---------------------------------------------------------------------------
  var drawer = document.querySelector("[data-rules-drawer]");
  document.querySelectorAll("[data-open-rules]").forEach(function (card) {
    card.addEventListener("click", function (event) {
      var group = document.querySelector('[data-rule-group="' + card.getAttribute("data-open-rules") + '"]');
      if (!drawer || !group) {
        return;
      }
      event.preventDefault();
      drawer.open = true;
      group.classList.remove("is-flash");
      void group.getBoundingClientRect();
      group.classList.add("is-flash");
      group.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "center" });
    });
  });

  // ---------------------------------------------------------------------------
  // 9. "/" focuses the carrier search
  // ---------------------------------------------------------------------------
  document.addEventListener("keydown", function (event) {
    if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    var t = event.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) {
      return;
    }
    var input = document.querySelector("[data-search-input]");
    if (!input) {
      return;
    }
    event.preventDefault();
    input.focus();
    input.select();
  });

  // ---------------------------------------------------------------------------
  // 10. Gentle scroll reveal — only for content below the fold, so nothing
  //     visible ever blinks out, and everything stays visible without JS.
  // ---------------------------------------------------------------------------
  if (!reduceMotion && "IntersectionObserver" in window) {
    var fold = window.innerHeight * 0.92;
    var pending = Array.prototype.filter.call(document.querySelectorAll(".reveal"), function (el) {
      return el.getBoundingClientRect().top > fold;
    });
    if (pending.length) {
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-in");
            io.unobserve(entry.target);
          }
        });
      }, { rootMargin: "0px 0px -24px 0px", threshold: 0 });
      pending.forEach(function (el) {
        el.classList.add("reveal-pending");
        io.observe(el);
      });
      window.addEventListener("beforeprint", function () {
        pending.forEach(function (el) { el.classList.add("is-in"); });
      });
    }
  }

  // ---------------------------------------------------------------------------
  // 11. /carriers state directory: instant client-side filter (the full grid is
  //     server-rendered and the filter stays hidden without JS).
  // ---------------------------------------------------------------------------
  var stateFilter = document.querySelector("[data-state-filter]");
  if (stateFilter) {
    var filterWrap = document.querySelector("[data-state-filter-wrap]");
    var filterEmpty = document.querySelector("[data-state-filter-empty]");
    var tiles = Array.prototype.slice.call(document.querySelectorAll("[data-state-tile]"));
    if (filterWrap) {
      filterWrap.hidden = false;
    }
    stateFilter.addEventListener("input", function () {
      var needle = stateFilter.value.trim().toLowerCase();
      var shown = 0;
      tiles.forEach(function (tile) {
        var match = !needle || (tile.getAttribute("data-state-key") || "").indexOf(needle) !== -1;
        tile.hidden = !match;
        if (match) {
          shown += 1;
        }
      });
      if (filterEmpty) {
        filterEmpty.hidden = shown !== 0;
      }
    });
  }
})();
