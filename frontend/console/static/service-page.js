// The page of one service, and the one that makes a new one. An existing one opens for
// viewing, with a card that explains the file; editing is only the file.
(() => {
  const { element, request, state, isUp, canStart, atBoot, pill } = Services;
  const page = document.getElementById("service");
  const { name, url, actionUrl, logsUrl, createUrl, serviceUrl, servicesUrl } = page.dataset;
  const isNew = !name;
  const part = (id) => document.getElementById(id);
  const REFRESH_EVERY = 5000;
  const NOTICE_KEY = "mechanicaldinosaurs:service-notice"; // for the page that opens after this one

  const TEMPLATE = `[Unit]
Description=
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
`;

  let service = null; // as the daemon last described it
  let saved = isNew ? TEMPLATE : ""; // the text on the machine
  let busy = false;
  let changedElsewhere = false;
  let editing = isNew;

  // --- messages ---

  function showError(message) {
    part("service-error").textContent = message || "";
    part("service-error").hidden = !message;
  }

  function showNotice(text, warnings = []) {
    const box = part("service-notice");
    box.replaceChildren();
    if (text) box.append(element("p", { textContent: text }));
    if (warnings.length) {
      box.append(element("p", { textContent: "systemd noticed something in the file:" }));
      box.append(element("ul", {}, ...warnings.map((warning) => element("li", { textContent: warning }))));
    }
    box.classList.toggle("has-warnings", warnings.length > 0);
    box.hidden = !box.childNodes.length;
  }

  // --- the file ---

  const editor = createUnitEditor(part("unit-editor"), {
    hint: part("unit-hint"),
    onInput: () => renderSavebar(),
    onSave: () => (isNew ? create() : save(false)),
  });
  const isDirty = () => editor.value !== saved;

  function setEditing(value) {
    editing = value;
    renderFileInfo();
    renderSavebar();
    if (editing) editor.focus();
  }

  // The card beside the file: what each of its settings does.
  function renderHelper() {
    const { entries } = UnitFile.parse(editor.value);
    const sections = [...new Set(entries.map((entry) => entry.section))];
    part("helper-settings").replaceChildren(...sections.map((section) => {
      const inSection = entries.filter((entry) => entry.section === section);
      const keys = [...new Set(inSection.map((entry) => entry.key))];
      return element("section", {}, element("h3", { textContent: section }), element("ul", {}, ...keys.map((key) => {
        const description = UnitFile.SETTINGS[section]?.find(([known]) => known === key)?.[1];
        const button = element("button", { type: "button", title: "Show in the file" }, element("strong", { textContent: key }));
        if (description) button.append(element("small", { textContent: description }));
        button.addEventListener("click", () => editor.goTo(inSection.find((entry) => entry.key === key).start + 1));
        return element("li", {}, button);
      })));
    }));
  }

  let leaving = false;
  addEventListener("beforeunload", (event) => { if (isDirty() && !leaving) event.preventDefault(); });
  function leave(target) {
    leaving = true;
    // otherwise the next page's back link leads to this form, or to a service that's gone
    document.head.append(element("meta", { name: "referrer", content: "no-referrer" }));
    location.replace(target);
  }

  function setBusy(value) {
    busy = value;
    part("service-card").setAttribute("aria-busy", String(value));
    if (isNew) part("service-create").disabled = value;
    else renderService();
    renderSavebar();
  }

  // --- a new service ---

  async function create() {
    if (busy) return;
    const field = part("service-name");
    const fullName = `${field.value.trim().replace(/\.service$/, "")}.service`;
    if (!/^[A-Za-z0-9:_][A-Za-z0-9:_.-]*\.service$/.test(fullName)) {
      showError(fullName === ".service" ? "Give the service a name." : "The name can only have letters, digits and the characters : _ . -");
      field.focus();
      return;
    }
    if (!UnitFile.find(editor.value, "Service", "ExecStart").some((entry) => entry.value)) {
      showError("Enter the command to run after ExecStart=.");
      editor.goTo((UnitFile.find(editor.value, "Service", "ExecStart")[0]?.start ?? 0) + 1);
      return;
    }
    setBusy(true);
    let made;
    try {
      made = await request("POST", createUrl, { name: fullName, content: editor.value });
    } catch (error) {
      showError(error.message);
      setBusy(false);
      return;
    }
    // it exists now, so anything that goes wrong from here is shown on its own page
    const target = serviceUrl.replace("__service__", () => encodeURIComponent(fullName));
    const action = `${target}action/`;
    const notice = { text: "The service was created.", warnings: made.warnings, error: "" };
    try {
      if (part("new-boot").checked) made = await request("POST", action, { action: "enable" });
      if (part("new-boot").checked && atBoot(made) !== true) notice.text += " It can't start at boot, because its file has no [Install] section.";
      if (part("new-start").checked) await request("POST", action, { action: "start" });
    } catch (error) {
      notice.error = error.message;
    }
    try { sessionStorage.setItem(NOTICE_KEY, JSON.stringify({ name: fullName, ...notice })); } catch { /* it's only a message */ }
    leave(target);
  }

  if (isNew) {
    editor.value = saved;
    const showPath = () => {
      const typed = part("service-name").value.trim().replace(/\.service$/, "");
      part("service-path").textContent = `/etc/systemd/system/${typed || "…"}.service`;
    };
    part("service-name").addEventListener("input", showPath);
    part("service-create").addEventListener("click", create);
    showPath();
    part("service-name").focus();
  }

  // --- an existing one: what it's doing ---

  const RESULTS = {
    timeout: "it took too long", "oom-kill": "it ran out of memory", "start-limit-hit": "it failed too often in a short time",
    watchdog: "it stopped responding", resources: "systemd couldn't set it up",
  };

  // systemd's own exit codes, for when it couldn't even run the command
  const EXIT_CODES = {
    200: "the working folder doesn't exist or can't be opened", 203: "the program doesn't exist or can't be run",
    216: "the group doesn't exist", 217: "the user doesn't exist",
  };

  function why() {
    if (service.active !== "failed" && service.sub !== "auto-restart") return "";
    if (service.result === "exit-code") return EXIT_CODES[service.exit_code] || `its command failed with exit code ${service.exit_code}`;
    if (service.result === "signal" || service.result === "core-dump") return `it crashed or was killed (signal ${service.exit_code})`;
    return RESULTS[service.result] || (service.result === "success" ? "" : service.result);
  }

  function ago(seconds) {
    const passed = Math.max(0, Date.now() / 1000 - seconds);
    const [unit, size] = [["day", 86400], ["hour", 3600], ["minute", 60]].find(([, length]) => passed >= length) || ["second", 1];
    return new Intl.RelativeTimeFormat("en", { numeric: "always" }).format(-Math.floor(passed / size), unit);
  }

  function summary() {
    const facts = [];
    if (why()) facts.push(`Failed because ${why()}`);
    if (service.since) {
      facts.push(element("time", {
        dateTime: new Date(service.since * 1000).toISOString(), title: new Date(service.since * 1000).toLocaleString(),
        textContent: `${why() ? "" : isUp(service) ? "Started " : "Stopped "}${ago(service.since)}`,
      }));
    }
    if (service.pid) facts.push(`process ${service.pid}`);
    if (service.memory) facts.push(service.memory >= 1e9 ? `${(service.memory / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(service.memory / 1e6))} MB`);
    if (service.restarts) facts.push(`restarted ${service.restarts} time${service.restarts === 1 ? "" : "s"}`);
    return facts.flatMap((fact, index) => (index ? [" · ", fact] : [fact]));
  }

  function bootSwitch() {
    const on = atBoot(service);
    if (on === null) return element("span", { className: "service-boot", textContent: service.enabled === "static" ? "Can't start at boot: no [Install] section" : "" });
    const input = element("input", { type: "checkbox", className: "switch-input", checked: on, disabled: busy || (service.daemon && on), id: "service-boot" });
    input.addEventListener("change", () => act(input.checked ? "enable" : "disable"));
    return element("label", { className: "service-boot" },
      element("span", { className: "switch-container" }, input, element("span", { className: "slider" })), "Start at boot");
  }

  function renderService() {
    const focused = document.activeElement?.id;
    part("service-state").replaceChildren(pill(service));
    part("service-summary").replaceChildren(...(service.description && service.description !== name ? [service.description, element("br")] : []), ...summary());
    const up = isUp(service);
    for (const button of page.querySelectorAll("[data-action]")) {
      const { action } = button.dataset;
      button.hidden = action === "start" ? up || !canStart(service) : action === "restart" ? !up : !up || service.daemon;
      button.disabled = busy;
    }
    const remove = part("service-delete");
    remove.hidden = !(service.origin === "modified" || (service.origin === "custom" && !service.daemon));
    remove.disabled = busy;
    remove.textContent = service.origin === "modified" ? "Undo all changes" : "Delete";
    part("service-actions").querySelector(".service-boot")?.remove();
    part("service-actions").prepend(bootSwitch());
    if (focused === "service-boot") part("service-boot")?.focus();
    part("service-actions").hidden = false;
  }

  // What to know before editing, next to where the file is.
  function renderFileInfo() {
    part("service-path").textContent = service.path || "No file";
    const notes = {
      packaged: "This came with a package. Saving makes a copy that's used instead; you can go back at any time.",
      modified: "This replaces the version that came with a package.",
      generated: service.load === "masked" ? "This service is masked, so it can't be started." : "This was made by systemd or another program, so it can't be changed here.",
    };
    const text = [notes[service.origin], service.daemon && "This is the daemon that the console reaches this machine through. A mistake here can cut the console off."];
    if (service.drop_ins.length) text.push(`Other files also change its settings: ${service.drop_ins.join(", ")}`);
    let note = part("service-origin");
    if (!note) {
      note = element("p", { id: "service-origin", className: "service-origin" });
      part("service-card").querySelector(".service-card-heading").after(note);
    }
    note.textContent = text.filter(Boolean).join(" ");
    note.hidden = !note.textContent;
    editor.readOnly = !editing;
    part("service-edit").hidden = editing || !service.editable;
    part("service-savebar").hidden = !editing;
    part("unit-hint").hidden = !editing;
    part("unit-helper").hidden = editing || !service.content;
    part("unit-layout").classList.toggle("has-helper", !part("unit-helper").hidden);
  }

  function renderSavebar() {
    if (isNew || !service) return;
    const dirty = isDirty();
    part("service-savebar").classList.toggle("is-dirty", dirty);
    part("service-unsaved").textContent = !dirty ? "" : changedElsewhere
      ? "The file was changed on the machine too. Copy what you need, then cancel to see it." : "Unsaved changes";
    part("service-discard").disabled = busy;
    for (const id of ["service-save", "service-save-run"]) part(id).disabled = !dirty || busy;
    part("service-save-run").textContent = isUp(service) ? "Save and restart" : "Save and start";
  }

  // Takes in what the daemon says. Edits that aren't saved are kept.
  function update(details, { replaceText = false } = {}) {
    const first = service === null;
    const dirty = !first && isDirty();
    const newText = first || details.revision !== service.revision;
    if (dirty && !replaceText && newText) {
      // keep the old revision, so that saving can't overwrite what someone else did
      changedElsewhere = true;
      details = { ...details, revision: service.revision, content: service.content };
    } else if (newText || replaceText) {
      changedElsewhere = false;
      saved = details.content;
      editor.value = saved;
    }
    service = details;
    renderService();
    renderFileInfo();
    if (first || (newText && !changedElsewhere) || replaceText) renderHelper();
    renderSavebar();
    part("service-card").hidden = false;
  }

  let loads = 0; // answers from before a change are out of date

  async function load(refresh) {
    const id = ++loads;
    try {
      const details = await request("GET", url + (refresh ? "?refresh=1" : ""));
      if (id === loads && !busy) update(details);
    } catch (error) {
      if (id !== loads || busy) return;
      if (service && error.status === 503) return; // it may be restarting; the next try tells
      showError(error.message);
      part("service-state").replaceChildren();
    }
  }

  // --- changing it ---

  async function change(work) {
    if (busy) return false;
    loads += 1;
    showError("");
    showNotice("");
    setBusy(true);
    try {
      await work();
      return true;
    } catch (error) {
      if (service.daemon && error.status === 503) showNotice("The daemon is restarting.");
      else showError(error.message);
      return false;
    } finally {
      setBusy(false);
      load(true);
      loadLogs();
    }
  }

  const act = (action) => change(async () => update(await request("POST", actionUrl, { action })));

  async function save(run) {
    if (busy || !editing || !isDirty()) return;
    const wasUp = isUp(service);
    await change(async () => {
      const result = await request("PUT", url, { content: editor.value, revision: service.revision });
      editing = false;
      update(result, { replaceText: true });
      editor.showProblems(result.warnings);
      showNotice(!run && wasUp ? "Saved. It runs with the old settings until you restart it." : "Saved.", result.warnings);
      if (run) update(await request("POST", actionUrl, { action: wasUp ? "restart" : "start" }));
    });
  }

  function discard() {
    editor.value = saved;
    showError("");
    setEditing(false);
    if (changedElsewhere) load(true);
  }

  async function remove() {
    const reverts = service.origin === "modified";
    const dialog = part("delete-dialog");
    part("delete-heading").textContent = reverts ? "Go back to the packaged version?" : `Delete ${name}?`;
    part("delete-text").textContent = reverts
      ? "Your version of the file is deleted. If the service is running, it keeps its settings until it's restarted."
      : `This stops the service and deletes ${service.path}. It can't be undone.`;
    part("delete-confirm").textContent = reverts ? "Delete my version" : "Delete";
    dialog.returnValue = "";
    dialog.showModal();
    await new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
    if (dialog.returnValue !== "delete") return;
    await change(async () => {
      await request("DELETE", url);
      if (!reverts) return leave(servicesUrl);
      editing = false;
      update(await request("GET", `${url}?refresh=1`), { replaceText: true });
      showNotice("The packaged version is back.");
    });
  }

  // --- logs ---

  const LINES = [200, 1000, 2000];
  let logLines = LINES[0];
  let shownLogs = "";

  function logLine(text) {
    // "2026-12-27T16:38:44+0000 host program[12]: message"
    const [, time, rest] = /^(\S+) \S+ (.*)$/.exec(text) || [];
    const at = new Date(time?.replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
    if (!time || Number.isNaN(at.getTime())) return element("div", { textContent: text });
    const label = at.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
    return element("div", {}, element("time", { dateTime: at.toISOString(), textContent: label }), ` ${rest}`);
  }

  async function loadLogs(more = false) {
    if (leaving) return;
    const box = part("logs");
    let lines;
    try {
      ({ lines } = await request("GET", `${logsUrl}?refresh=1&lines=${logLines}`));
    } catch (error) {
      if (!shownLogs) box.textContent = `The logs couldn't be loaded. ${error.message}`;
      return;
    } finally {
      part("service-logs").hidden = false;
    }
    part("logs-more").hidden = lines.length < logLines || logLines === LINES.at(-1);
    const joined = lines.join("\n");
    const selecting = box.contains(getSelection().anchorNode) && !getSelection().isCollapsed;
    if (joined === shownLogs && joined && !more) return;
    if (selecting && !more) return;
    const fromEnd = box.scrollHeight - box.scrollTop;
    const atEnd = !shownLogs || fromEnd - box.clientHeight < 30;
    shownLogs = joined;
    if (lines.length) box.replaceChildren(...lines.map(logLine));
    else box.textContent = "Nothing in the logs.";
    if (atEnd && !more) box.scrollTop = box.scrollHeight;
    else if (more) box.scrollTop = box.scrollHeight - fromEnd;
  }

  if (!isNew) {
    part("service-edit").addEventListener("click", () => setEditing(true));
    for (const button of page.querySelectorAll("[data-action]")) button.addEventListener("click", () => act(button.dataset.action));
    part("service-save").addEventListener("click", () => save(false));
    part("service-save-run").addEventListener("click", () => save(true));
    part("service-discard").addEventListener("click", discard);
    part("service-delete").addEventListener("click", remove);
    part("logs-more").addEventListener("click", () => {
      logLines = LINES[LINES.indexOf(logLines) + 1];
      loadLogs(true);
    });
    let notice = null;
    try {
      notice = JSON.parse(sessionStorage.getItem(NOTICE_KEY));
      sessionStorage.removeItem(NOTICE_KEY);
    } catch { /* it's only a message */ }
    load(false).then(() => {
      if (notice?.name !== name) return;
      showNotice(notice.text, notice.warnings);
      if (notice.error) showError(notice.error);
      editor.showProblems(notice.warnings);
    });
    loadLogs();
    const refresh = () => {
      if (document.hidden || busy || leaving) return;
      load(true);
      loadLogs();
    };
    setInterval(refresh, REFRESH_EVERY);
    document.addEventListener("visibilitychange", refresh);
  }
})();
