// Progressive enhancement only: every page works without JavaScript.
document.addEventListener("submit", (event) => {
  const form = event.target;
  const question = form.dataset.confirm;
  if (question && !window.confirm(question)) {
    event.preventDefault();
    return;
  }
  if (form.hasAttribute("data-inline")) {
    event.preventDefault();
    sendInline(form, event.submitter);
    return;
  }
  const busy = form.dataset.busy;
  const button = form.querySelector("button[type=submit], button:not([type])");
  if (button) {
    // Defer so the button's value is still submitted.
    setTimeout(() => {
      button.disabled = true;
      if (busy) button.textContent = busy;
    }, 0);
  }
});

document.addEventListener("change", (event) => {
  const el = event.target;
  if (el.matches("select[data-autosubmit]")) el.form.requestSubmit();
});

document.addEventListener("keydown", (event) => {
  // Enter sends a chat question; Shift+Enter adds a new line.
  const el = event.target;
  if (el.matches(".ask textarea") && event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    el.form.requestSubmit();
  }
});

// Online forms: show a question only when the answer it depends on is picked.
// Without JavaScript every question shows, and hidden ones are simply not required.
function formAnswers(form, name) {
  return Array.from(form.elements)
    .filter((el) => el.name === name && (!["checkbox", "radio"].includes(el.type) || el.checked))
    .map((el) => el.value);
}
function updateShown(form) {
  form.querySelectorAll("[data-show-field]").forEach((block) => {
    const parent = form.querySelector(`[data-key="${block.dataset.showField}"]`);
    const parentShown = !parent || !parent.hidden;
    block.hidden = !(parentShown && formAnswers(form, block.dataset.showField).includes(block.dataset.showValue));
  });
}
document.querySelectorAll("form.online-form").forEach((form) => {
  updateShown(form);
  form.addEventListener("change", () => updateShown(form));
});

// Buttons on a list row (the Duties page's Add, Reject, Dismiss and Put back) act without
// reloading, so you stay where you were in a long list: the row turns into a line saying
// what happened. If anything goes wrong, the form is sent the ordinary way instead.
async function sendInline(form, submitter) {
  const row = form.closest("tr");
  const buttons = row ? row.querySelectorAll("button") : [submitter].filter(Boolean);
  buttons.forEach((b) => (b.disabled = true));
  let message = null;
  let undo = null;
  try {
    const resp = await fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: { "X-Requested-With": "fetch", Accept: "application/json" },
      credentials: "same-origin",
    });
    const type = resp.headers.get("content-type") || "";
    if (resp.ok && type.includes("application/json")) ({ message, undo = null } = await resp.json());
  } catch (err) {
    message = null;
  }
  if (message === null || !row) {
    HTMLFormElement.prototype.submit.call(form); // shows the page's own error or result
    return;
  }
  const cell = document.createElement("td");
  cell.colSpan = row.cells.length;
  cell.className = "muted small";
  const title = row.dataset.title;
  cell.textContent = title ? `${title}: ${message}` : message;
  if (undo && /^\/[^/]/.test(undo.action || "")) {
    // Undo sends the same hidden fields (the form's token, the due date) to its own address.
    const back = document.createElement("form");
    back.method = "post";
    back.action = undo.action;
    back.className = "inline";
    back.dataset.inline = "";
    form.querySelectorAll("input[type=hidden]").forEach((el) => back.append(el.cloneNode()));
    const button = document.createElement("button");
    button.className = "link";
    button.textContent = undo.label || "Undo";
    back.append(button);
    cell.append(" ", back);
  }
  row.replaceChildren(cell);
  row.setAttribute("role", "status");
}

// Phones: the menu button shows and hides the site menu.
document.addEventListener("click", (event) => {
  const button = event.target.closest(".menu-toggle");
  if (!button) return;
  const open = button.getAttribute("aria-expanded") !== "true";
  button.setAttribute("aria-expanded", String(open));
  button.closest(".topbar").classList.toggle("open", open);
});

document.addEventListener("keydown", (event) => {
  // Escape closes the phone menu and puts focus back on its button.
  if (event.key !== "Escape") return;
  const bar = document.querySelector(".topbar.open");
  if (!bar) return;
  bar.classList.remove("open");
  const button = bar.querySelector(".menu-toggle");
  button.setAttribute("aria-expanded", "false");
  button.focus();
});

// A Print button on a printable page. It stays hidden without JavaScript, where the
// browser's own Print command does the same.
document.querySelectorAll("button[data-print]").forEach((button) => {
  button.hidden = false;
  button.addEventListener("click", () => window.print());
});

// Talking instead of typing (reports/show.html): the browser's own speech recognition
// types what's said into the box, for the person to check before sending.
document.querySelectorAll("button[data-dictate]").forEach((button) => {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const box = document.getElementById(button.dataset.dictate);
  if (!Recognition || !box) return;
  button.hidden = false;
  const hint = document.querySelector("[data-dictate-hint]");
  if (hint) hint.hidden = false;
  let listening = null;
  const stop = () => {
    if (listening) listening.stop();
  };
  button.addEventListener("click", () => {
    if (listening) return stop();
    const rec = new Recognition();
    rec.lang = document.documentElement.lang || "en-US";
    rec.interimResults = false;
    rec.continuous = true;
    const start = box.value.trim();
    let heard = "";
    rec.onresult = (event) => {
      for (let i = event.resultIndex; i < event.results.length; i++) {
        if (event.results[i].isFinal) heard += event.results[i][0].transcript;
      }
      box.value = [start, heard.trim()].filter(Boolean).join(" ");
    };
    rec.onend = () => {
      listening = null;
      button.classList.remove("listening");
      button.setAttribute("aria-label", "Talk instead of typing");
      box.focus();
    };
    listening = rec;
    button.classList.add("listening");
    button.setAttribute("aria-label", "Stop listening");
    rec.start();
  });
});

// Keep the newest step of a report's conversation in view.
document.querySelectorAll(".turns").forEach((list) => {
  list.scrollTop = list.scrollHeight;
});
