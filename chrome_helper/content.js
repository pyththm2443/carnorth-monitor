(() => {
  const title = document.title || "";

  // Priority order (strictly within the 5 configured wanted slots; never auto-submits or touches Step 2/CAPTCHA)
  const PRIORITY_PLAN = [
    {
      date: "2026-12-25",
      periods: ["06:00 - 11:59", "12:00 - 17:59", "00:00 - 05:59"],
    },
    {
      date: "2026-12-24",
      periods: ["18:00 - 23:59", "12:00 - 17:59"],
    },
  ];

  const normalize = (s) =>
    (s || "").replace(/\s*[–—-]\s*/g, " - ").replace(/\s+/g, " ").trim();

  // 1. Terms page (SC-727-2-101): tick #readFlag1 and click 「繼續」
  if (title.includes("SC-727-2-101")) {
    const errBox = document.getElementById("errorMessage1");
    const hasError =
      errBox && errBox.style.display !== "none" && errBox.innerText.trim() !== "";
    if (hasError) return;

    const cb = document.getElementById("readFlag1");
    const submitBtn = document.querySelector(
      "form[name='bookingSubmitForm'] input[type='submit']"
    );
    if (cb && submitBtn) {
      cb.checked = true;
      cb.dispatchEvent(new Event("change", { bubbles: true }));
      submitBtn.click();
    }
    return;
  }

  // 2. Calendar page (SC-727-2-102): dismiss modal, highlight 25/24 Dec, auto-open 25 Dec & pre-tick best wanted slot
  if (title.includes("SC-727-2-102")) {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    async function waitFor(fn, timeoutMs = 6000, stepMs = 120) {
      const start = Date.now();
      while (Date.now() - start < timeoutMs) {
        const val = fn();
        if (val) return val;
        await sleep(stepMs);
      }
      return null;
    }

    async function dismissModal() {
      const okBtn = await waitFor(() => {
        const modal = document.getElementById("bookingStep1ConfirmModal");
        const btn = modal ? modal.querySelector("button") : null;
        if (
          modal &&
          btn &&
          (modal.classList.contains("show") || modal.style.display === "block")
        ) {
          return btn;
        }
        return null;
      }, 4000);
      if (okBtn) okBtn.click();
    }

    async function clickDateAndWaitPeriods(dateStr) {
      const cell = document.getElementById(`date-${dateStr}`);
      const clickable = cell ? cell.querySelector("div[onclick]") : null;
      if (!clickable) return [];

      const periodsBox = document.getElementById("periods");
      if (periodsBox) periodsBox.innerHTML = "";
      clickable.click();

      const rows = await waitFor(() => {
        const list = Array.from(
          document.querySelectorAll("#periods .select-row")
        );
        return list.length > 0 ? list : null;
      }, 5000);
      return rows || [];
    }

    function pickBestPeriodFromRows(rows, wantedPeriods) {
      for (const wanted of wantedPeriods) {
        const wantedNorm = normalize(wanted);
        for (const row of rows) {
          const cb = row.querySelector("input[name='pick-period']");
          const isDirectBookable = !!row.querySelector(
            "img[src*='quota_available.png']"
          );
          if (!cb || cb.disabled || !isDirectBookable) continue;
          const rowText = normalize(row.innerText);
          if (rowText.includes(wantedNorm)) {
            if (!cb.checked) cb.click();
            row.style.background = "#d4edda";
            row.style.borderRadius = "4px";
            row.style.padding = "4px 6px";
            return { cb, label: wantedNorm };
          }
        }
      }
      return null;
    }

    async function runCalendarHelper() {
      // Wait for calendar cells to finish rendering
      await waitFor(() => document.getElementById("date-2026-12-25"), 6000);

      // Highlight 25 Dec (orange) & 24 Dec (amber)
      for (const id of ["date-2026-12-25", "date-2026-12-24"]) {
        const cell = document.getElementById(id);
        if (cell) {
          cell.style.outline = "3px solid #ff5722";
          cell.style.outlineOffset = "-3px";
          cell.style.boxShadow = "inset 0 0 8px rgba(255, 87, 34, 0.35)";
        }
      }

      // Dismiss warning modal
      await dismissModal();
      await sleep(200);

      // Try 25 Dec first, then 24 Dec if 25 Dec has no wanted slot open
      let picked = null;
      for (const plan of PRIORITY_PLAN) {
        const rows = await clickDateAndWaitPeriods(plan.date);
        picked = pickBestPeriodFromRows(rows, plan.periods);
        if (picked) {
          // Highlight 「繼續」 button so user can review #picks and click immediately
          const submitBtn = document.getElementById("submitButton");
          if (submitBtn) {
            submitBtn.style.outline = "4px solid #28a745";
            submitBtn.style.boxShadow = "0 0 12px rgba(40, 167, 69, 0.7)";
            submitBtn.scrollIntoView({ behavior: "smooth", block: "center" });
          }
          break;
        }
      }

      // If neither day currently has a wanted slot open, leave 25 Dec displayed on screen
      if (!picked) {
        await clickDateAndWaitPeriods("2026-12-25");
        const periodsBox = document.getElementById("periods");
        if (periodsBox) {
          periodsBox.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      }
    }

    runCalendarHelper();
  }
})();
