// A database table: filters and search, which load the table again in place, and editing
// its cells once "Make edits" is on.
(() => {
  const region = document.getElementById("table-region");
  const toolbar = document.getElementById("table-toolbar");
  const errorBox = document.getElementById("table-error");
  const editSwitch = document.getElementById("make-edits");

  const failure = (response) => (response.redirected ? "Sign in again to continue." : `That didn't work (${response.status}).`);
  const reason = (error) => (error instanceof TypeError ? "The console can't be reached." : error.message);

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = !message;
  }

  // --- the table, for a page address ---

  let request = 0; // the latest one; answers to earlier ones are for other filters

  async function load(search) {
    const current = ++request;
    await finishEditing();
    if (current !== request) return;
    region.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(location.pathname + search, { credentials: "same-origin", cache: "no-store" });
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      if (current !== request) return;
      const loaded = page.getElementById("table-region");
      if (!loaded) throw new Error(failure(response));
      history.replaceState(null, "", location.pathname + search);
      region.replaceChildren(...loaded.childNodes);
      document.querySelectorAll(".admin-message:not(#table-error)").forEach((old) => old.remove());
      showError(page.querySelector(".admin-message[role=alert]:not([hidden])")?.textContent || "");
      prepare();
    } catch (error) {
      if (current === request) showError(reason(error));
    } finally {
      if (current === request) region.removeAttribute("aria-busy");
    }
  }

  function prepare() {
    adminPage.localTimes(region);
    adminPage.selection(region);
    prepareCells();
  }

  const fields = JSON.parse(document.getElementById("table-fields").textContent);
  const builder = createFilterBuilder(document.getElementById("table-builder"), fields, () => search(), { groups: true, noun: "records" });

  function search() {
    const before = new URLSearchParams(location.search);
    const params = new URLSearchParams();
    const text = toolbar.elements.q.value.trim();
    if (text) params.set("q", text);
    const { conditions, match } = builder.value();
    if (conditions.length) params.set("filters", JSON.stringify(conditions));
    if (conditions.length > 1 && match === "any") params.set("match", match);
    const same = ["q", "filters", "match"].every((name) => (before.get(name) || "") === (params.get(name) || ""));
    if (same) return;
    if (before.get("sort")) params.set("sort", before.get("sort"));
    load(params.size ? `?${params}` : "");
  }

  const address = new URLSearchParams(location.search);
  try {
    builder.set(JSON.parse(address.get("filters") || "[]"), address.get("match"));
  } catch { /* a link that was cut off */ }

  let typing;
  toolbar.elements.q.addEventListener("input", () => {
    clearTimeout(typing);
    typing = setTimeout(search, 300);
  });
  toolbar.addEventListener("submit", (event) => {
    event.preventDefault();
    clearTimeout(typing);
    search();
  });
  region.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-in-place]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    load(new URL(link.href).search);
  });

  // --- editing ---

  const editing = () => Boolean(editSwitch?.checked);
  let open = null; // the cell being edited: { cell, input, save, close }

  // Also waits for a save that is under way. What can't be saved is given up.
  async function finishEditing() {
    if (!open) return;
    const { save, close } = open;
    if (!await save()) close();
  }

  async function edit(cell) {
    if (open?.cell === cell) return;
    if (open && !await open.save()) return; // stays there, with what is wrong
    const pk = cell.parentElement.dataset.pk;
    const field = cell.dataset.field;
    const url = region.dataset.cellUrl;
    const shown = [...cell.childNodes];
    const session = { cell, save: async () => true, close: () => { if (open === session) open = null; } };
    open = session;

    let loaded;
    try {
      const response = await fetch(`${url}?${new URLSearchParams({ pk, field })}`, { credentials: "same-origin", cache: "no-store" });
      loaded = await response.json().catch(() => { throw new Error(failure(response)); });
      if (!response.ok) throw new Error(loaded.error || failure(response));
    } catch (error) {
      session.close();
      showError(reason(error));
      return;
    }
    if (open !== session || !cell.isConnected) return;
    showError("");

    // the console's own form field, so its HTML is safe
    const input = new DOMParser().parseFromString(loaded.input, "text/html").body.querySelector("input, select, textarea");
    const time = input.dataset.time;
    if (time !== undefined) {
      const moment = new Date(time);
      input.type = "datetime-local";
      input.step = 1;
      input.removeAttribute("placeholder");
      input.value = time ? new Date(moment - moment.getTimezoneOffset() * 60000).toISOString().slice(0, 19) : "";
    }
    const long = input.tagName === "TEXTAREA";
    const initial = input.value;
    const message = document.createElement("small");
    message.className = "admin-cell-error";
    message.setAttribute("role", "alert");
    message.hidden = true;
    cell.style.setProperty("--cell-width", `${cell.offsetWidth}px`);
    cell.classList.add("is-editing");
    cell.replaceChildren(input, message);
    if (long) {
      const hint = document.createElement("small");
      hint.textContent = `${/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl"} + Enter saves, Escape cancels`;
      cell.append(hint);
    }
    input.focus();
    if (input.select && time === undefined && !long) input.select();

    let saving = null;
    session.close = (focus) => {
      if (open === session) open = null;
      cell.classList.remove("is-editing");
      cell.replaceChildren(...shown);
      if (focus) cell.focus();
    };

    function send() {
      let value = input.value;
      if (time !== undefined && value) value = new Date(value).toISOString();
      const body = new FormData();
      for (const [name, content] of Object.entries({ pk, field, version: loaded.version, [field]: value })) body.append(name, content);
      return fetch(url, { method: "POST", body, credentials: "same-origin", headers: { "X-CSRFToken": region.dataset.csrf } });
    }

    // true if there is nothing left to save
    session.save = () => {
      if (input.value === initial && input.validity.valid) {
        session.close();
        return Promise.resolve(true);
      }
      saving ??= (async () => {
        cell.setAttribute("aria-busy", "true");
        message.hidden = true;
        input.removeAttribute("aria-invalid");
        try {
          if (!input.validity.valid) throw new Error(input.validationMessage);
          const response = await send();
          const answer = await response.json().catch(() => { throw new Error(failure(response)); });
          if (!response.ok) throw new Error(answer.error || failure(response));
          session.close();
          for (const [name, html] of Object.entries(answer.cells)) {
            const target = [...cell.parentElement.children].find((other) => other.dataset.field === name);
            if (open?.cell !== target) target.innerHTML = html;
          }
          adminPage.localTimes(cell.parentElement);
          return true;
        } catch (error) {
          message.textContent = reason(error);
          message.hidden = false;
          input.setAttribute("aria-invalid", "true");
          return false;
        } finally {
          cell.removeAttribute("aria-busy");
          saving = null;
        }
      })();
      return saving;
    };

    input.addEventListener("keydown", async (event) => {
      if (event.isComposing) return;
      event.stopPropagation(); // the table has keys of its own
      if (event.key === "Escape") {
        event.preventDefault();
        session.close(true);
      } else if (event.key === "Enter" && (!long || event.metaKey || event.ctrlKey)) {
        event.preventDefault();
        if (await session.save()) cell.focus();
        else input.focus();
      } else if (event.key === "Tab") {
        event.preventDefault();
        const cells = [...region.querySelectorAll("[data-editable]")];
        const other = cells[cells.indexOf(cell) + (event.shiftKey ? -1 : 1)];
        if (await session.save()) (other ? edit(other) : cell.focus());
        else input.focus();
      }
    });
    input.addEventListener("blur", () => { if (open === session) session.save(); });
    if (input.tagName === "SELECT") {
      input.addEventListener("change", async () => { if (await session.save()) cell.focus(); });
    }
  }

  if (editSwitch) {
    editSwitch.checked = false; // each visit starts with looking
    editSwitch.addEventListener("change", async () => {
      region.classList.toggle("is-editable", editing());
      if (!editing()) await finishEditing();
      prepareCells();
    });
    region.addEventListener("dblclick", (event) => {
      const cell = event.target.closest("[data-editable]");
      if (!editing() || !cell || cell.classList.contains("is-editing")) return;
      getSelection().removeAllRanges();
      edit(cell);
    });
    // the first click of a double-click on a link would leave the page
    region.addEventListener("click", (event) => {
      if (editing() && event.target.closest("[data-editable] a") && !event.metaKey && !event.ctrlKey) event.preventDefault();
    });
    region.addEventListener("keydown", (event) => {
      const cell = event.target;
      if (!editing() || !cell.matches("[data-editable]")) return;
      if (event.key === "Enter" || event.key === "F2") {
        event.preventDefault();
        edit(cell);
        return;
      }
      const row = cell.parentElement;
      const cells = [...row.querySelectorAll("[data-editable]")];
      const at = cells.indexOf(cell);
      const other = {
        ArrowLeft: () => cells[at - 1],
        ArrowRight: () => cells[at + 1],
        ArrowUp: () => row.previousElementSibling?.querySelectorAll("[data-editable]")[at],
        ArrowDown: () => row.nextElementSibling?.querySelectorAll("[data-editable]")[at],
      }[event.key]?.();
      if (!other) return;
      event.preventDefault();
      other.focus();
    });
    addEventListener("beforeunload", (event) => {
      const input = open?.cell.querySelector("[aria-invalid]");
      if (input) event.preventDefault(); // it says why it wasn't saved
    });
  }

  function prepareCells() {
    region.querySelectorAll("[data-editable]").forEach((cell) => {
      if (editing()) cell.tabIndex = 0;
      else cell.removeAttribute("tabindex");
    });
  }

  adminPage.selection(region);
})();
