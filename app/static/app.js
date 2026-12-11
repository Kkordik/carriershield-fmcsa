/* CarrierShield by VelaGrid — progressive enhancement (no deps, strict-CSP safe:
   no inline styles, no el.style — only classes, attributes and SVG presentation attributes). */
(function () {
  "use strict";


  // ---------------------------------------------------------------------------
  // 1. Pro & Carrier Watchlist waitlist forms (planned features; nothing is billed)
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
  // 5. Integration switcher (REST / MCP / Batch) + copy on the homepage
  // ---------------------------------------------------------------------------
  document.querySelectorAll("[data-term]").forEach(function (term) {
    var tabs = Array.prototype.slice.call(term.querySelectorAll("[data-t]"));
    var panes = Array.prototype.slice.call(term.querySelectorAll("[data-pane]"));
    var copyBtn = term.querySelector("[data-copy]");
    function select(name, focus) {
      tabs.forEach(function (tab) {
        var on = tab.getAttribute("data-t") === name;
        tab.setAttribute("aria-selected", on ? "true" : "false");
        tab.tabIndex = on ? 0 : -1;
        if (on && focus) { tab.focus(); }
      });
      panes.forEach(function (pane) { pane.hidden = pane.getAttribute("data-pane") !== name; });
    }
    tabs.forEach(function (tab, i) {
      tab.addEventListener("click", function () { select(tab.getAttribute("data-t"), false); });
      tab.addEventListener("keydown", function (event) {
        if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "ArrowRight" && event.key !== "ArrowLeft") { return; }
        event.preventDefault();
        var step = (event.key === "ArrowDown" || event.key === "ArrowRight") ? 1 : -1;
        select(tabs[(i + step + tabs.length) % tabs.length].getAttribute("data-t"), true);
      });
    });
    if (copyBtn) {
      copyBtn.hidden = false;
      copyBtn.addEventListener("click", function () {
        var pane = panes.filter(function (p) { return !p.hidden; })[0];
        var text = pane ? (pane.getAttribute("data-cmd") || pane.textContent).trim() : "";
        copyText(text).then(function (ok) { flashCopy(copyBtn, ok); });
      });
    }
  });


  // ---------------------------------------------------------------------------
  // 6. "/" focuses the carrier search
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
  // 7. /carriers state directory: instant client-side filter (the full grid is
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

  // ---------------------------------------------------------------------------
  // Carrier page: filter chips on the observed-history ledger and shared contacts.
  // Without JS the chips stay hidden and every row is listed.
  // ---------------------------------------------------------------------------
  function wireFilter(bar, items, matches, emptyEl) {
    if (!bar || !items.length) {
      return;
    }
    var chips = Array.prototype.slice.call(bar.querySelectorAll("[data-filter]"));
    bar.hidden = false;
    chips.forEach(function (chip) {
      chip.addEventListener("click", function () {
        var key = chip.getAttribute("data-filter");
        var shown = 0;
        chips.forEach(function (c) { c.setAttribute("aria-pressed", c === chip ? "true" : "false"); });
        items.forEach(function (item) {
          var ok = key === "all" || matches(item, key);
          item.hidden = !ok;
          if (ok) {
            shown += 1;
          }
        });
        if (emptyEl) {
          emptyEl.hidden = shown !== 0;
        }
      });
    });
  }

  var ledgerList = document.querySelector("[data-ledger-list]");
  if (ledgerList) {
    wireFilter(
      document.querySelector("[data-ledger-filter]"),
      Array.prototype.slice.call(ledgerList.querySelectorAll("[data-cat]")),
      function (item, key) {
        return key === "adverse" ? item.getAttribute("data-dir") === "adverse" : item.getAttribute("data-cat") === key;
      },
      document.querySelector("[data-ledger-none]")
    );
  }
  var linkList = document.querySelector("[data-link-list]");
  if (linkList) {
    wireFilter(
      document.querySelector("[data-link-filter]"),
      Array.prototype.slice.call(linkList.querySelectorAll("[data-adverse]")),
      function (item) { return item.getAttribute("data-adverse") === "true"; },
      null
    );
  }
})();
