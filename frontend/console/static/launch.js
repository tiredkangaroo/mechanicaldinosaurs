// The launch page: pick a system, then wait for the VM and go to its display.
(() => {
  const page = document.getElementById("launch");
  const part = (name) => page.querySelector(`[data-${name}]`);
  const form = part("form");
  const fields = form.elements;
  const csrfToken = page.querySelector("[name=csrfmiddlewaretoken]").value;
  const GIB = 1024;

  let machines = []; // the ones that can launch something

  async function request(method, url, json) {
    const headers = { "X-CSRFToken": csrfToken, Accept: "application/json" };
    if (json) headers["Content-Type"] = "application/json";
    const response = await fetch(url, { method, headers, body: json && JSON.stringify(json) });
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
        urls: fields.urls.value.split("\n").map((line) => line.trim()).filter(Boolean),
        vcpus: fields.vcpus.valueAsNumber,
        memory_mib: Math.round(fields.memory_gib.valueAsNumber * GIB),
        disk_gib: fields.disk_gib.valueAsNumber,
      });
      follow(launch.machine, launch.name);
    } catch (error) {
      showError(error.message);
      part("error").scrollIntoView({ block: "center" });
    } finally {
      submit.disabled = false;
    }
  });

  // --- waiting for a launch ------------------------------------------------------

  let following = null;

  async function follow(machine, name) {
    const current = (following = { machine, name });
    history.replaceState(null, "", `?${new URLSearchParams({ machine, vm: name })}`);
    form.hidden = true;
    part("waiting").hidden = true;
    part("progress").hidden = false;
    part("progress-title").textContent = `Launching ${name}`;
    part("progress-step").textContent = "Starting…";
    const statusUrl = vmUrl(page.dataset.statusUrl, machine, name);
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
          location.replace(`${vmUrl(page.dataset.vmUrl, machine, name)}?display=open`);
          return;
        }
        part("progress-step").textContent = `${launch.step || "Starting"}…`;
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
    following = null;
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
