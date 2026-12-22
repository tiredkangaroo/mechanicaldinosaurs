// Quick launch: pick a system and files, then wait for the VM and go to its display.
(() => {
  const page = document.getElementById("launch");
  const part = (name) => page.querySelector(`[data-${name}]`);
  const form = part("form");
  const fields = form.elements;
  const csrfToken = page.querySelector("[name=csrfmiddlewaretoken]").value;
  const GIB = 1024;
  const MAX_FILES = 20; // URLs included
  const PART_SIZE = 8 * 1024 * 1024; // each part is a short request of its own
  const ATTEMPTS = 4;

  let machines = []; // the ones that can launch something
  let chosen = []; // files from this computer
  let uploading = false;

  async function request(method, url, json, { body, signal } = {}) {
    const headers = { "X-CSRFToken": csrfToken, Accept: "application/json" };
    if (json) headers["Content-Type"] = "application/json";
    const response = await fetch(url, { method, headers, signal, body: json ? JSON.stringify(json) : body });
    if (response.status === 204) return null;
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      const error = new Error(data?.error || `The console answered with status ${response.status}.`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  const vmUrl = (template, machine, name) =>
    template.replace("MACHINE", encodeURIComponent(machine)).replace("NAME", encodeURIComponent(name));

  function showError(message) {
    part("error").textContent = message || "";
    part("error").hidden = !message;
  }

  function formatSize(bytes) {
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (bytes >= 1024 && unit < units.length - 1) {
      bytes /= 1024;
      unit += 1;
    }
    return `${unit && bytes < 10 ? bytes.toFixed(1) : Math.round(bytes)} ${units[unit]}`;
  }

  // --- files from this computer --------------------------------------------------

  function showChosen() {
    part("chosen").replaceChildren(
      ...chosen.map((file) => {
        const item = document.createElement("li");
        const name = Object.assign(document.createElement("strong"), { textContent: file.name });
        const remove = Object.assign(document.createElement("button"), { type: "button", className: "link-button", textContent: "Remove" });
        remove.setAttribute("aria-label", `Remove ${file.name}`);
        remove.addEventListener("click", () => {
          chosen = chosen.filter((other) => other !== file);
          showChosen();
          part("choose").focus();
        });
        item.append(name, formatSize(file.size), remove);
        return item;
      }),
    );
    part("chosen").hidden = !chosen.length;
    part("choose").textContent = chosen.length ? "Add more files" : "Choose files";
  }

  function addFiles(files) {
    const same = (a, b) => a.name === b.name && a.size === b.size && a.lastModified === b.lastModified;
    for (const file of files) if (!chosen.some((other) => same(file, other))) chosen.push(file);
    showChosen();
  }

  part("choose").addEventListener("click", () => part("file-input").click());
  part("file-input").addEventListener("change", ({ target }) => {
    addFiles([...target.files]);
    target.value = "";
  });

  // files can be dropped anywhere on the form; elsewhere the browser would open them
  const hasFiles = (event) => event.dataTransfer?.types.includes("Files");
  document.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    const allowed = !form.hidden && form.contains(event.target);
    if (!allowed) event.dataTransfer.dropEffect = "none";
    part("drop").classList.toggle("is-dropping", allowed);
  });
  document.addEventListener("dragleave", (event) => {
    if (!event.relatedTarget) part("drop").classList.remove("is-dropping");
  });
  document.addEventListener("drop", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    part("drop").classList.remove("is-dropping");
    if (form.hidden || !form.contains(event.target)) return;
    const items = [...event.dataTransfer.items].filter((item) => item.kind === "file");
    const files = items.filter((item) => !item.webkitGetAsEntry?.()?.isDirectory).map((item) => item.getAsFile()).filter(Boolean);
    showError(files.length < items.length ? "Folders can't be added. Put them in a zip file first." : "");
    addFiles(files);
  });

  // Sends the chosen files, which the VM waits for. indexes are their places in the launch's files.
  async function upload(files, indexes, url, signal) {
    const total = files.reduce((sum, file) => sum + file.size, 0);
    let finished = 0;
    for (const [position, file] of files.entries()) {
      let offset = 0;
      do {
        part("upload-text").textContent =
          `Uploading ${file.name}${files.length > 1 ? ` (${position + 1} of ${files.length})` : ""} · ${formatSize(finished + offset)} of ${formatSize(total)}`;
        part("upload-bar").value = total ? (finished + offset) / total : 1;
        const body = file.slice(offset, offset + PART_SIZE);
        const query = new URLSearchParams({ file: indexes[position], offset });
        for (let attempt = 1; ; attempt += 1) {
          try {
            await request("PUT", `${url}?${query}`, null, { body, signal });
            break;
          } catch (error) {
            // 507 is a full disk; other server errors and lost connections may pass
            const final = signal.aborted || (error.status && (error.status < 500 || error.status === 507));
            if (final || attempt === ATTEMPTS) {
              error.message = `${file.name} could not be uploaded: ${error.message}`;
              throw error;
            }
            await new Promise((resolve) => setTimeout(resolve, 1000 * attempt));
          }
        }
        offset += body.size;
      } while (offset < file.size);
      finished += file.size;
    }
  }

  window.addEventListener("beforeunload", (event) => {
    if (uploading) event.preventDefault();
  });

  // --- the form ----------------------------------------------------------------

  function options(select, choices, selected) {
    select.replaceChildren(...choices.map(({ value, label }) => new Option(label, value, false, value === selected)));
  }

  const systemOf = (machine) => machine.systems.find((system) => system.id === fields.os.value);
  const variantOf = (system) =>
    system.variants.find((variant) => system.family === "windows" || variant.desktop === fields.desktop.checked);
  const isReady = (machine) => variantOf(systemOf(machine)).ready;

  function updateSystems() {
    const systems = new Map();
    machines
      .filter((machine) => machine.arch === fields.arch.value)
      .forEach((machine) => machine.systems.forEach((system) => systems.set(system.id, system)));
    const choices = [...systems.values()].map(({ id, name }) => ({ value: id, label: name }));
    options(fields.os, choices, fields.os.value);
    updateSystem();
  }

  function updateSystem() {
    const able = machines.filter((machine) => machine.arch === fields.arch.value && systemOf(machine));
    const chosen = able.find((machine) => machine.machine === fields.machine.value && fields.machine.dataset.chosen);
    const best = chosen || able.find(isReady) || able[0];
    options(fields.machine, able.map(({ machine }) => ({ value: machine, label: machine })), best.machine);
    updateSize();
  }

  function updateSize() {
    const machine = machines.find((candidate) => candidate.machine === fields.machine.value);
    const system = systemOf(machine);
    const variant = variantOf(system);
    const windows = system.family === "windows";
    part("desktop-row").hidden = windows;
    part("license-row").hidden = !windows;
    fields.accept_windows_license.required = windows;

    const set = (field, value, min, max) => {
      field.min = min;
      if (max) field.max = max;
      if (!field.dataset.chosen || field.value < min) field.value = value;
    };
    set(fields.vcpus, variant.vcpus, 1, machine.max_vcpus);
    set(fields.memory_gib, variant.memory_mib / GIB, variant.min_memory_mib / GIB);
    set(fields.disk_gib, variant.disk_gib, variant.min_disk_gib);

    const notes = [];
    if (variant.ready) notes.push("Ready to go: the VM will be running in about a minute.");
    else if (windows) {
      notes.push(`The first time, ${machine.machine} has to download Windows (5 to 8 GB) and install it, which takes about an hour. After that it takes a few minutes.`);
    } else if (variant.desktop) {
      notes.push(`The first time, ${machine.machine} has to install the desktop, which takes about 10 minutes. After that it takes about a minute.`);
    } else notes.push(`The first time, ${machine.machine} has to download it (under 1 GB). After that it takes about a minute.`);
    if (windows) notes.push("Evaluation versions stop working properly after 90 days (Windows 11) or 180 days (Windows Server), counted from when they were installed.");
    else if (fields.arch.value === "arm64") notes.push("Windows can only be launched on x86-64 machines.");
    part("note").textContent = notes.join(" ");
  }

  fields.arch.addEventListener("change", updateSystems);
  fields.os.addEventListener("change", updateSystem);
  fields.desktop.addEventListener("change", updateSystem);
  fields.machine.addEventListener("change", () => {
    fields.machine.dataset.chosen = "yes";
    updateSize();
  });
  for (const name of ["vcpus", "memory_gib", "disk_gib"]) {
    fields[name].addEventListener("input", () => (fields[name].dataset.chosen = "yes"));
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const urls = fields.urls.value.split("\n").map((line) => line.trim()).filter(Boolean);
    if (urls.length + chosen.length > MAX_FILES) {
      showError(`A VM can be launched with at most ${MAX_FILES} files, URLs included.`);
      part("error").scrollIntoView({ block: "center" });
      return;
    }
    const files = chosen;
    const submit = form.querySelector("[type=submit]");
    submit.disabled = true;
    showError("");
    try {
      const launch = await request("POST", page.dataset.launchUrl, {
        os: fields.os.value,
        arch: fields.arch.value,
        machine: fields.machine.value,
        name: fields.name.value.trim(),
        desktop: !part("desktop-row").hidden && fields.desktop.checked,
        accept_windows_license: !part("license-row").hidden && fields.accept_windows_license.checked,
        urls,
        files: files.map(({ name, size }) => ({ name, size })),
        vcpus: fields.vcpus.valueAsNumber,
        memory_mib: Math.round(fields.memory_gib.valueAsNumber * GIB),
        disk_gib: fields.disk_gib.valueAsNumber,
      });
      follow(launch.machine, launch.name, files, launch);
    } catch (error) {
      showError(error.message);
      part("error").scrollIntoView({ block: "center" });
    } finally {
      submit.disabled = false;
    }
  });

  // --- waiting for a launch ------------------------------------------------------

  let following = null;

  function showUploading(active) {
    uploading = active;
    part("upload-text").hidden = part("upload-bar").hidden = !active;
    part("progress-note").textContent = active
      ? "Keep this page open until your files are uploaded. The VM starts once they have all arrived."
      : "You can leave this page: the launch goes on, and is listed here until its VM is running.";
  }

  async function sendFiles(current, files, launch) {
    const statusUrl = vmUrl(page.dataset.statusUrl, current.machine, current.name);
    const indexes = launch.files.flatMap((file, index) => (file.url ? [] : [index]));
    showUploading(true);
    try {
      await upload(files, indexes, vmUrl(page.dataset.uploadUrl, current.machine, current.name), current.uploads.signal);
      if (following === current) showUploading(false);
    } catch (error) {
      if (following !== current) return;
      // if the launch failed for another reason, that is what to show
      const now = await request("GET", statusUrl).catch(() => null);
      if (following !== current || now?.state === "failed") return;
      await request("DELETE", statusUrl).catch(() => {});
      if (following !== current) return;
      await start();
      showError(error.message);
    }
  }

  async function follow(machine, name, files = [], launched = null) {
    const current = (following = { machine, name, uploads: new AbortController() });
    showUploading(false);
    history.replaceState(null, "", `?${new URLSearchParams({ machine, vm: name })}`);
    form.hidden = true;
    part("waiting").hidden = true;
    part("progress").hidden = false;
    part("progress-title").textContent = `Launching ${name}`;
    part("progress-step").textContent = "Starting…";
    part("progress-step").hidden = part("progress-bar").hidden = false;
    const statusUrl = vmUrl(page.dataset.statusUrl, machine, name);
    if (files.length) sendFiles(current, files, launched);
    while (following === current) {
      try {
        const launch = await request("GET", statusUrl);
        if (following !== current) return;
        showError("");
        if (launch.state === "failed" && !launch.has_vm) {
          showError(`${name} could not be launched: ${launch.error}`);
          await request("DELETE", statusUrl).catch(() => {});
          return start();
        }
        if (launch.has_vm) {
          uploading = false;
          location.replace(`${vmUrl(page.dataset.vmUrl, machine, name)}?display=open`);
          return;
        }
        part("progress-step").textContent = `${launch.step || "Starting"}…`;
        // the upload has a bar of its own
        part("progress-step").hidden = part("progress-bar").hidden = uploading && launch.step?.startsWith("Waiting for the files");
        const amount = /: ([\d.]+) of ([\d.]+) GB/.exec(launch.step || "");
        if (amount) part("progress-bar").value = amount[1] / amount[2];
        else part("progress-bar").removeAttribute("value");
        part("watch").hidden = !launch.installing_in;
        if (launch.installing_in) part("watch").href = `${vmUrl(page.dataset.vmUrl, machine, launch.installing_in)}?display=open`;
      } catch (error) {
        if (following !== current) return;
        if (error.status === 404) {
          showError(`${name} isn't being launched anymore.`);
          return start();
        }
        showError(`${error.message} Trying again.`);
      }
      await new Promise((resolve) => setTimeout(resolve, 1500));
    }
  }

  part("cancel").addEventListener("click", async () => {
    const { machine, name } = following;
    try {
      await request("DELETE", vmUrl(page.dataset.statusUrl, machine, name));
    } catch (error) {
      if (error.status !== 404) return showError(error.message); // e.g. its VM has just been made
    }
    start();
  });

  // --- starting ------------------------------------------------------------------

  function showWaiting(all) {
    const items = all.flatMap(({ machine, launches = [] }) =>
      launches.map((launch) => {
        const item = document.createElement("li");
        const open = Object.assign(document.createElement("button"), {
          type: "button", className: "link-button", textContent: `${launch.name} on ${machine}`,
        });
        open.addEventListener("click", () => follow(machine, launch.name));
        item.append(open, ` ${launch.error || launch.step || "Starting"}`);
        return item;
      }),
    );
    part("waiting-list").replaceChildren(...items);
    part("waiting").hidden = items.length === 0;
  }

  async function start() {
    following?.uploads.abort();
    following = null;
    showUploading(false);
    history.replaceState(null, "", location.pathname);
    part("progress").hidden = true;
    part("loading").hidden = false;
    try {
      const { machines: all, browser_display: display } = await request("GET", page.dataset.optionsUrl);
      if (following) return;
      machines = all.filter((machine) => machine.systems?.length);
      showWaiting(all);
      if (!machines.length) {
        const reasons = all.map(({ machine, error }) => `${machine}: ${error}`).join(" ");
        showError(all.length ? `None of your machines can launch VMs. ${reasons}` : "Add a machine first: VMs run on your machines.");
        return;
      }
      for (const option of fields.arch.options) {
        option.disabled = !machines.some((machine) => machine.arch === option.value);
        option.textContent = option.textContent.replace(/ — no machine$/, "") + (option.disabled ? " — no machine" : "");
      }
      if (fields.arch.selectedOptions[0]?.disabled ?? true) fields.arch.value = machines[0].arch;
      updateSystems();
      form.hidden = false;
      if (!display) showError("The proxy isn't set up in the console, so you won't see the VM's display in the browser.");
    } catch (error) {
      showError(error.message);
    } finally {
      part("loading").hidden = true;
    }
  }

  const asked = new URLSearchParams(location.search);
  if (asked.get("machine") && asked.get("vm")) {
    part("loading").hidden = true;
    follow(asked.get("machine"), asked.get("vm"));
  } else start();
})();
