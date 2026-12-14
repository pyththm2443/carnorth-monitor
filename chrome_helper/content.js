(() => {
  const title = document.title || "";

  // 1. Terms page (SC-727-2-101): tick #readFlag1 and click 「繼續」
  if (title.includes("SC-727-2-101")) {
    const errBox = document.getElementById("errorMessage1");
    const hasError = errBox && errBox.style.display !== "none" && errBox.innerText.trim() !== "";
    if (hasError) return;

    const cb = document.getElementById("readFlag1");
    const submitBtn = document.querySelector("form[name='bookingSubmitForm'] input[type='submit']");
    if (cb && submitBtn) {
      cb.checked = true;
      cb.dispatchEvent(new Event("change", { bubbles: true }));
      submitBtn.click();
    }
    return;
  }

  // 2. Calendar page (SC-727-2-102): dismiss reminder modal and highlight 12/24 & 12/25
  if (title.includes("SC-727-2-102")) {
    let modalDone = false;
    let highlighted = false;
    let tries = 0;

    const timer = setInterval(() => {
      tries += 1;

      if (!modalDone) {
        const modal = document.getElementById("bookingStep1ConfirmModal");
        const okBtn = modal ? modal.querySelector("button") : null;
        if (modal && okBtn && (modal.classList.contains("show") || modal.style.display === "block")) {
          okBtn.click();
          modalDone = true;
        }
      }

      if (!highlighted) {
        const targets = ["date-2026-12-25", "date-2026-12-24"];
        const found = targets.map((id) => document.getElementById(id)).filter(Boolean);
        if (found.length > 0) {
          for (const cell of found) {
            cell.style.outline = "3px solid #ff5722";
            cell.style.outlineOffset = "-3px";
            cell.style.boxShadow = "inset 0 0 8px rgba(255, 87, 34, 0.35)";
          }
          highlighted = true;
        }
      }

      if ((modalDone && highlighted) || tries >= 40) {
        clearInterval(timer);
      }
    }, 150);
  }
})();
