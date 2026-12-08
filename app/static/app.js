/* CarrierShield by VelaGrid — Progressive Enhancement Client Script (no external deps) */
(function () {
  "use strict";

  // 1. Pro Early Access & Carrier Watchlist lead forms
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

  // 2. Batch Screener sample loader & CSV export
  var sampleBtn = document.querySelector("[data-load-batch-sample]");
  var batchInput = document.querySelector("#batch-dots");
  if (sampleBtn && batchInput) {
    sampleBtn.addEventListener("click", function () {
      batchInput.value = "264184\n239039\n80806\n21800\n125550";
      batchInput.focus();
    });
  }

  // 3. Progressive "Copy" buttons for terminal snippets (hidden until JS runs)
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

  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    var target = document.querySelector(btn.getAttribute("data-copy-target"));
    if (!target) {
      return;
    }
    btn.hidden = false;
    var resetTimer = null;
    function flash(label, copied) {
      btn.textContent = label;
      btn.classList.toggle("is-copied", copied);
      if (resetTimer) {
        clearTimeout(resetTimer);
      }
      resetTimer = setTimeout(function () {
        btn.textContent = "Copy";
        btn.classList.remove("is-copied");
      }, 1800);
    }
    btn.addEventListener("click", function () {
      var text = target.textContent.trim();
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(
          function () { flash("Copied", true); },
          function () { var ok = fallbackCopy(text); flash(ok ? "Copied" : "Press Ctrl+C", ok); }
        );
      } else {
        var ok = fallbackCopy(text); flash(ok ? "Copied" : "Press Ctrl+C", ok);
      }
    });
  });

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
})();
