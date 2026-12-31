// The VM page's shared folder: set it up, and manage the files in it.
(() => {
  const CHUNK_SIZE = 8 * 1024 * 1024; // each part is a short request of its own
  const ATTEMPTS = 4;

  const panel = document.getElementById("vm-shared-folder");
  const { folderUrl, filesUrl, contentUrl } = panel.dataset;
  const readOnly = "readOnly" in panel.dataset;
  const csrfToken = document.querySelector("[name=csrfmiddlewaretoken]").value;
  const part = (name) => panel.querySelector(`[data-${name}]`);
  const dialog = document.getElementById("shared-folder-dialog");

  let currentPath = "";
  let entries = [];
  let folder = null;
  let displayConnected = false;
  let uploading = false;

  // --- helpers ---------------------------------------------------------------

  function element(tag, properties = {}, ...children) {
    const node = Object.assign(document.createElement(tag), properties);
    node.append(...children);
    return node;
  }

  class RequestError extends Error {
    constructor(message, status) {
      super(message);
      this.status = status;
    }
  }

  async function request(method, url, { json, body, query } = {}) {
    const target = query ? `${url}?${new URLSearchParams(query)}` : url;
    const headers = { "X-CSRFToken": csrfToken, Accept: "application/json" };
    if (json) headers["Content-Type"] = "application/json";
    const response = await fetch(target, { method, headers, body: json ? JSON.stringify(json) : body });
    if (response.status === 204) return null;
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
      throw new RequestError(data?.error || `The console answered with status ${response.status}.`, response.status);
    }
    return data;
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

  const join = (...parts) => parts.filter(Boolean).join("/");

  function showError(message) {
    part("error").textContent = message || "";
    part("error").hidden = !message;
  }

  // Runs an action, shows its error if it fails, and refreshes the list either way.
  async function change(action) {
    showError("");
    let problem = "";
    try {
      await action();
    } catch (error) {
      problem = error.message;
    }
    await refresh();
    if (problem) showError(problem);
  }

  // Asks for a value (when given a label) or a confirmation; resolves to null if cancelled.
  function ask({ title, intro = "", label, value = "", type = "text", action, dangerous = false }) {
    const form = dialog.querySelector("form");
    const input = form.elements.value;
    dialog.querySelector("h2").textContent = title;
    dialog.querySelector("[data-intro]").textContent = intro;
    dialog.querySelector("[data-field]").hidden = !label;
    dialog.querySelector("[data-label]").textContent = label || "";
    input.type = type;
    input.min = type === "number" ? 1 : "";
    input.max = type === "number" ? 2048 : "";
    input.required = Boolean(label);
    input.disabled = !label;
    input.value = value;
    const submit = dialog.querySelector("[data-submit]");
    submit.textContent = action;
    submit.classList.toggle("button-dangerous", dangerous);
    dialog.returnValue = "";
    dialog.showModal();
    if (label) input.select();
    return new Promise((resolve) => {
      dialog.addEventListener(
        "close",
        () => resolve(dialog.returnValue === "ok" ? (label ? input.value.trim() : true) : null),
        { once: true },
      );
    });
  }
  dialog.querySelector("form").addEventListener("submit", (event) => {
    event.preventDefault();
    dialog.close("ok");
  });
  dialog.querySelector("[data-cancel]").addEventListener("click", () => dialog.close(""));

  // --- showing the folder ------------------------------------------------------

  function renderFolder() {
    part("loading").hidden = true;
    part("setup").hidden = folder.enabled || readOnly;
    part("none").hidden = folder.enabled || !readOnly;
    part("manager").hidden = !folder.enabled;
    part("settings").hidden = !folder.enabled || readOnly;
    if (!folder.enabled) return;

    part("usage").textContent = `${formatSize(folder.used_bytes)} of ${formatSize(folder.max_bytes)} used`;
    part("meter").value = folder.used_bytes / folder.max_bytes;

    // only for people who can change the folder, as its address lets anyone do that
    const { mount } = folder;
    part("connect").hidden = !mount;
    if (!mount) return;
    part("mount-error").hidden = !mount.error;
    part("mount-error").textContent = mount.error ? `VMs can't reach shared folders right now: ${mount.error}` : "";
    part("commands").hidden = Boolean(mount.error);
    panel.querySelectorAll("[data-command]").forEach((row) => {
      row.querySelector("code").textContent = mount[row.dataset.command] || "";
    });
  }

  function renderPath() {
    const crumbs = part("path");
    crumbs.replaceChildren();
    const names = currentPath ? currentPath.split("/") : [];
    ["Shared folder", ...names].forEach((name, index) => {
      if (index) crumbs.append(element("span", { textContent: "/" }));
      if (index === names.length) {
        const here = element("strong", { textContent: name });
        here.setAttribute("aria-current", "location");
        crumbs.append(here);
        return;
      }
      const link = element("button", { type: "button", className: "link-button", textContent: name });
      link.addEventListener("click", () => openDirectory(names.slice(0, index).join("/")));
      crumbs.append(link);
    });
  }

  function renderFiles() {
    renderPath();
    part("empty").hidden = entries.length > 0;
    part("table").hidden = entries.length === 0;
    part("rows").replaceChildren(...entries.map(renderRow));
  }

  function renderRow(entry) {
    const path = join(currentPath, entry.name);
    const isDirectory = entry.type === "directory";
    const actions = element("div", { className: "file-actions" });
    let name;
    if (isDirectory) {
      name = element("button", { type: "button", className: "link-button", textContent: `${entry.name}/` });
      name.addEventListener("click", () => openDirectory(path));
    } else {
      const href = `${contentUrl}?${new URLSearchParams({ path })}`;
      name = element("a", { href, download: entry.name, textContent: entry.name });
    }

    const rename = element("button", { type: "button", className: "link-button", textContent: "Rename" });
    rename.setAttribute("aria-label", `Rename ${entry.name}`);
    rename.addEventListener("click", async () => {
      const newPath = await ask({
        title: `Rename or move ${entry.name}`,
        intro: "Use slashes to move it into another folder.",
        label: "New path in the shared folder",
        value: path,
        action: "Save",
      });
      if (newPath && newPath !== path) change(() => request("PATCH", filesUrl, { json: { path, new_path: newPath } }));
    });
    const remove = element("button", { type: "button", className: "link-button is-danger", textContent: "Delete" });
    remove.setAttribute("aria-label", `Delete ${entry.name}`);
    remove.addEventListener("click", async () => {
      const confirmed = await ask({
        title: `Delete ${entry.name}?`,
        intro: isDirectory
          ? "Everything in this folder is deleted too, also for the VM. This can't be undone."
          : "It is deleted for the VM too. This can't be undone.",
        action: "Delete",
        dangerous: true,
      });
      if (confirmed) change(() => request("DELETE", filesUrl, { json: { path } }));
    });
    if (!readOnly) actions.append(rename, remove);

    return element(
      "tr",
      {},
      element("td", { className: "file-name" }, name),
      element("td", { textContent: isDirectory ? "" : formatSize(entry.size) }),
      element("td", { textContent: new Date(entry.modified_at).toLocaleString() }),
      element("td", {}, actions),
    );
  }

  async function refresh() {
    try {
      folder = await request("GET", folderUrl);
      if (folder.enabled) entries = (await request("GET", filesUrl, { query: { path: currentPath } })).files;
    } catch (error) {
      if (error.status === 404 && currentPath) {
        // the VM or someone else removed the folder being shown
        currentPath = "";
        return refresh();
      }
      part("loading").hidden = true;
      showError(error.message);
      return;
    }
    renderFolder();
    if (folder.enabled) renderFiles();
  }

  function openDirectory(path) {
    currentPath = path;
    showError("");
    return refresh();
  }

  // --- uploading -------------------------------------------------------------------

  function newUploadId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  async function uploadFile(file, path, onProgress) {
    const uploadId = newUploadId();
    let offset = 0;
    do {
      const chunk = file.slice(offset, offset + CHUNK_SIZE);
      const query = { path, upload_id: uploadId, offset, total: file.size };
      for (let attempt = 1; ; attempt += 1) {
        try {
          await request("PUT", contentUrl, { query, body: chunk });
          break;
        } catch (error) {
          // 507 is a full folder; other server errors and lost connections may pass
          const final = error.status && (error.status < 500 || error.status === 507);
          if (final || attempt === ATTEMPTS) throw error;
          await new Promise((resolve) => setTimeout(resolve, 1000 * attempt));
        }
      }
      offset += chunk.size;
      onProgress(offset);
    } while (offset < file.size);
  }

  // items: [{file, path}] with paths relative to the open folder
  async function upload(items) {
    if (!items.length || uploading) return;
    const directory = currentPath;
    const existing = new Set(entries.map((entry) => entry.name));
    const replaced = [...new Set(items.map((item) => item.path.split("/")[0]))].filter((name) => existing.has(name));
    if (replaced.length) {
      const confirmed = await ask({
        title: replaced.length === 1 ? `Replace ${replaced[0]}?` : `Replace ${replaced.length} items?`,
        intro: "Files with the same name are replaced. Other files in the same folders stay.",
        action: "Replace",
        dangerous: true,
      });
      if (!confirmed) return;
    }

    uploading = true;
    showError("");
    part("progress").hidden = false;
    const total = items.reduce((sum, item) => sum + item.file.size, 0);
    let finished = 0;
    const problems = [];
    for (const [index, { file, path }] of items.entries()) {
      const label = items.length > 1 ? `${path} (${index + 1} of ${items.length})` : path;
      const show = (sent) => {
        part("progress-text").textContent = `Uploading ${label} · ${formatSize(finished + sent)} of ${formatSize(total)}`;
        part("progress-bar").value = total ? (finished + sent) / total : 1;
      };
      show(0);
      try {
        await uploadFile(file, join(directory, path), show);
      } catch (error) {
        problems.push(`${path}: ${error.message}`);
        if (error.status === 507 || error.status === 401) break; // the rest would fail too
      }
      finished += file.size;
    }
    uploading = false;
    part("progress").hidden = true;
    await refresh();
    if (problems.length) showError(`Not uploaded: ${problems.join("; ")}`);
  }

  function pickFiles(input) {
    const items = Array.from(input.files, (file) => ({ file, path: file.webkitRelativePath || file.name }));
    input.value = "";
    upload(items);
  }

  // Dropped folders are only available through the entries API.
  async function readDropped(entry, prefix) {
    const path = join(prefix, entry.name);
    if (entry.isFile) return [{ file: await new Promise((resolve, reject) => entry.file(resolve, reject)), path }];
    const reader = entry.createReader();
    const items = [];
    for (;;) {
      const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!batch.length) return items;
      for (const child of batch) items.push(...(await readDropped(child, path)));
    }
  }

  const dropZone = part("manager");
  const hasFiles = (event) => !readOnly && event.dataTransfer?.types.includes("Files");
  dropZone.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dropZone.classList.add("is-dropping");
  });
  dropZone.addEventListener("dragleave", (event) => {
    if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove("is-dropping");
  });
  dropZone.addEventListener("drop", async (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dropZone.classList.remove("is-dropping");
    const dropped = Array.from(event.dataTransfer.items, (item) => item.webkitGetAsEntry()).filter(Boolean);
    try {
      upload((await Promise.all(dropped.map((entry) => readDropped(entry, "")))).flat());
    } catch (error) {
      showError(`Could not read the dropped files: ${error.message}`);
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (uploading) event.preventDefault();
  });

  // --- buttons ---------------------------------------------------------------------

  part("setup").addEventListener("submit", (event) => {
    event.preventDefault();
    change(() => request("PUT", folderUrl, { json: { max_gib: event.target.elements.max_gib.valueAsNumber } }));
  });
  part("upload-files").addEventListener("click", () => part("file-input").click());
  part("upload-folder").addEventListener("click", () => part("folder-input").click());
  part("file-input").addEventListener("change", (event) => pickFiles(event.target));
  part("folder-input").addEventListener("change", (event) => pickFiles(event.target));
  part("refresh").addEventListener("click", () => openDirectory(currentPath));
  part("new-folder").addEventListener("click", async () => {
    const name = await ask({ title: "New folder", label: "Name", action: "Create" });
    if (name) change(() => request("POST", filesUrl, { json: { path: join(currentPath, name), type: "directory" } }));
  });
  part("resize").addEventListener("click", async () => {
    const size = await ask({
      title: "Change the size limit",
      intro: "Nothing is deleted if the folder already holds more; new files are refused until it fits.",
      label: "Size limit (GiB)",
      type: "number",
      value: Math.round(folder.max_bytes / 1024 ** 3),
      action: "Save",
    });
    if (size) change(() => request("PUT", folderUrl, { json: { max_gib: Number(size) } }));
  });
  part("delete-folder").addEventListener("click", async () => {
    const confirmed = await ask({
      title: "Delete the shared folder?",
      intro: "Every file in it is deleted, and the VM loses access to it. This can't be undone.",
      action: "Delete everything",
      dangerous: true,
    });
    if (!confirmed) return;
    currentPath = "";
    change(() => request("DELETE", folderUrl));
  });

  panel.querySelectorAll("[data-command]").forEach((row) => {
    const text = () => row.querySelector("code").textContent;
    row.querySelector("[data-copy]").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(text());
        button.textContent = "Copied";
      } catch {
        getSelection().selectAllChildren(row.querySelector("code"));
        button.textContent = "Selected";
      }
      setTimeout(() => (button.textContent = "Copy"), 1500);
    });
    row.querySelector("[data-type]")?.addEventListener("click", () => {
      document.dispatchEvent(new CustomEvent("vm-type-text", { detail: { text: text() } }));
    });
  });
  document.addEventListener("vm-display-state", (event) => {
    displayConnected = event.detail.connected;
    panel.querySelectorAll("[data-type]").forEach((button) => (button.hidden = !displayConnected));
  });

  refresh();
})();
