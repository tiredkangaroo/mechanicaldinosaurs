// The new deployment form: looks up the image to fill in defaults and to warn if the
// cluster can't run it, and keeps the lists of ports and public addresses.
(() => {
  const form = document.getElementById("deploy-form");
  const $ = (selector, root = form) => root.querySelector(selector);
  const $$ = (selector, root = form) => [...root.querySelectorAll(selector)];
  const nameInput = $("#name");
  const imageInput = $("#image");
  const commandInput = $("#start-command");
  const argsInput = $("#start-args");
  const submitButton = $("#deploy-submit");
  const errorBox = $("#deploy-error");
  const portList = $("[data-port-list]");
  const addressList = $("[data-address-list]");
  const WEB = new Set(["http", "https"]);

  // Sections the user changed; the image's defaults no longer replace those.
  const edited = new Set();
  let image = null; // the last answer about the image
  let lookup = null; // the promise of a lookup that isn't finished
  let warned = false; // whether they already chose to deploy an image that won't run

  function setStatus(element, text, state = "") {
    element.hidden = !text;
    element.textContent = text;
    element.dataset.state = state;
  }

  function debounce(wait, run) {
    let timer;
    return (...values) => {
      clearTimeout(timer);
      timer = setTimeout(() => run(...values), wait);
    };
  }

  async function getJSON(url, params = {}) {
    const response = await fetch(`${url}?${new URLSearchParams(params)}`, {
      headers: { Accept: "application/json" }, credentials: "same-origin", cache: "no-store",
    });
    if (!(response.headers.get("content-type") || "").includes("application/json")) {
      throw new Error("The console didn't answer. Reload the page and try again.");
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
    return data;
  }

  const slug = () => nameInput.value.trim().toLowerCase();
  const field = (row, name) => $(`[data-field="${name}"]`, row);
  const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

  // --- ports inside the cluster ---

  const portRows = () => $$("[data-port-row]", portList);

  let nextId = 0;
  function addRow(template, list) {
    const row = document.getElementById(template).content.firstElementChild.cloneNode(true);
    $$("label", row).forEach((label) => {
      const control = $("input, select", label.parentElement);
      control.id = `${template}-${++nextId}`;
      label.htmlFor = control.id;
    });
    list.append(row);
    return row;
  }

  function addPort(port = "") {
    const row = addRow("port-row", portList);
    field(row, "port").value = port;
    refresh();
    return row;
  }

  const internalPorts = () => portRows().map((row) => {
    const port = field(row, "port").value;
    return [port, field(row, "service_port").value || port];
  }).filter(([port]) => port);

  const firstPort = () => internalPorts()[0]?.[0] || image?.ports?.[0] || "";

  // --- public addresses ---

  let routeOptions = null;
  let routesRequested = false;
  const addressRows = () => $$("[data-address-row]", addressList);

  async function loadRoutes() {
    if (routesRequested || !form.dataset.routesUrl) return; // no URL: they may not create addresses
    routesRequested = true;
    const status = $("[data-routes-status]");
    setStatus(status, "Loading your domains…");
    try {
      const options = await getJSON(form.dataset.routesUrl);
      if (!options.configured) {
        setStatus(status, "Cloudflare isn't set up yet. Add an API token under Settings → Cloudflare first.");
      } else if (!options.tunnels.length) {
        setStatus(status, "None of your machines has a Cloudflare tunnel linked to it. Link one on the machine's page first.");
      } else if (!options.zones.length) {
        setStatus(status, "There are no domains in your Cloudflare account.");
      } else {
        routeOptions = options;
        setStatus(status, "");
        $("[data-add-address]").disabled = false;
      }
    } catch (error) {
      routesRequested = false; // try again the next time the tab is opened
      setStatus(status, `Your domains couldn't be loaded: ${error.message}`, "error");
    }
  }

  function addAddress() {
    const row = addRow("address-row", addressList);
    const previous = addressRows().at(-2);
    field(row, "zone_id").append(...routeOptions.zones.map((zone) => new Option(zone.name, zone.id)));
    field(row, "tunnel").append(...routeOptions.tunnels.map((tunnel, index) =>
      new Option(`${tunnel.name} (${tunnel.machine_name})`, index)));
    $("[data-tunnel-field]", row).hidden = routeOptions.tunnels.length < 2;
    if (previous) {
      field(row, "zone_id").value = field(previous, "zone_id").value;
      field(row, "tunnel").value = field(previous, "tunnel").value;
    } else {
      field(row, "subdomain").value = slug();
      row.dataset.follows = ""; // the deployment's name, until it's changed
    }
    field(row, "port").value = firstPort();
    row.check = debounce(500, () => checkAddress(row));
    refresh();
    row.check();
    field(row, "subdomain").focus();
  }

  function readAddress(row) {
    const value = (name) => field(row, name).value.trim();
    const tunnel = routeOptions.tunnels[value("tunnel")];
    return {
      subdomain: value("subdomain").toLowerCase(), zone_id: value("zone_id"), protocol: value("protocol"),
      path: WEB.has(value("protocol")) ? value("path") : "", port: value("port"),
      tunnel_id: tunnel?.id || "", machine_name: tunnel?.machine_name || "",
    };
  }

  const hostname = (row) => `${field(row, "subdomain").value.trim().toLowerCase()}.${field(row, "zone_id").selectedOptions[0]?.text || ""}`;

  async function checkAddress(row) {
    const status = $("[data-address-status]", row);
    const address = readAddress(row);
    const check = row.latest = {};
    if (!address.subdomain || !field(row, "subdomain").checkValidity()) return setStatus(status, "");
    const key = (other) => `${hostname(other)}${readAddress(other).path}`;
    if (addressRows().some((other) => other !== row && key(other) === key(row))) {
      return setStatus(status, `${key(row)} is already in this list.`, "error");
    }
    setStatus(status, "Checking the address…");
    try {
      const { port, ...params } = address;
      const answer = await getJSON(form.dataset.addressUrl, params);
      if (row.latest !== check) return; // changed in the meantime
      if (!answer.available) return setStatus(status, answer.error, "error");
      const access = WEB.has(address.protocol) ? ""
        : ` Connect with: cloudflared access tcp --hostname ${answer.hostname} --url localhost:${port || "PORT"}`;
      setStatus(status, `${answer.hostname}${address.path} is available.${access}`, "ok");
    } catch (error) {
      if (row.latest === check) setStatus(status, `The address couldn't be checked: ${error.message}`);
    }
  }

  function showTab(name, focus = false) {
    $$("[data-network-tab]").forEach((tab) => {
      const selected = tab.dataset.networkTab === name;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      document.getElementById(tab.getAttribute("aria-controls")).hidden = !selected;
      if (selected && focus) tab.focus();
    });
    if (name === "public") loadRoutes();
  }

  // --- start command ---

  // Kubernetes ignores the image's arguments once there is a command, and takes an empty
  // list for "not set", so what is sent isn't always just the field that was changed.
  function startCommand() {
    const command = commandInput.value.trim();
    const args = argsInput.value.trim();
    const own = { command: image?.command_text || "", args: image?.args_text || "" };
    const commandChanged = command !== own.command;
    const argsChanged = args !== own.args;
    return {
      changed: commandChanged || argsChanged,
      command: commandChanged || (argsChanged && !args) ? command : "",
      args: commandChanged || argsChanged ? args : "",
    };
  }

  // --- image ---

  function fillDefaults() {
    if (!edited.has("ports")) {
      portList.replaceChildren();
      (image?.ports || []).forEach((port) => addPort(port));
    }
    if (!edited.has("command")) {
      commandInput.value = image?.command_text || "";
      argsInput.value = image?.args_text || "";
    }
    if (!edited.has("health")) {
      const check = image?.health_check;
      $("#health_check_type").value = check ? "command" : "none";
      $("#health_check_command").value = check?.command_text || "";
      const times = { interval_seconds: 10, timeout_seconds: 5, retries: 3, start_period_seconds: 0 };
      for (const [name, value] of Object.entries(times)) $(`#health_check_${name}`).value = check?.[name] ?? value;
    }
    addressRows().forEach((row) => { if (!field(row, "port").value) field(row, "port").value = firstPort(); });
    refresh();
  }

  function showImage() {
    const status = $("#image-status");
    if (!image) return setStatus(status, "");
    if (!image.found) {
      setStatus(status, `This image couldn't be looked up, so nothing was filled in or checked. ${image.error}`);
      if (image.denied && form.dataset.registriesUrl) {
        const link = document.createElement("a");
        link.href = form.dataset.registriesUrl;
        link.target = "_blank"; // what was entered here stays
        link.textContent = "Manage registry logins";
        status.append(" ", link);
      }
      return;
    }
    const { status: result, message } = image.compatibility;
    if (result === "incompatible") return setStatus(status, message, "blocked");
    if (result === "partial") return setStatus(status, message, "warning");
    return setStatus(status, "");
  }

  let lookedUp = "";
  function lookUpImage() {
    const name = imageInput.value.trim();
    if (name === lookedUp) return;
    lookedUp = name;
    image = null;
    warned = false;
    submitButton.textContent = "Deploy";
    if (!name) {
      lookup = null;
      showImage();
      fillDefaults();
      return;
    }
    setStatus($("#image-status"), "Looking up the image…");
    const current = lookup = getJSON(form.dataset.imageUrl, { image: name })
      .catch((error) => ({ found: false, error: error.message }))
      .then((answer) => {
        if (lookup !== current) return; // another image was entered meanwhile
        image = answer;
        lookup = null;
        showImage();
        fillDefaults();
      });
  }

  // --- what the closed sections say ---

  function refresh() {
    const addresses = addressRows();
    const service = `${slug() || "name"}-service:`;
    portRows().forEach((row) => {
      $("[data-service-name]", row).textContent = service;
      field(row, "service_port").placeholder = field(row, "port").value;
    });
    addresses.forEach((row) => {
      $("[data-path-field]", row).hidden = !WEB.has(field(row, "protocol").value);
    });
    const summary = (name, text) => { $(`[data-summary="${name}"]`).textContent = text; };
    summary("networking", addresses.length > 1 ? `${addresses.length} public addresses` : addresses.map(hostname).join(""));

    const resources = ["cpuResourceRequest", "cpuResourceLimit", "memoryResourceRequest", "memoryResourceLimit"];
    summary("scaling", plural(Number($("#replicas").value) || 1, "replica")
      + (resources.some((id) => $(`#${id}`).value.trim()) ? " · CPU and memory set" : ""));

    const pasted = $("[data-env-mode='paste']").getAttribute("aria-selected") === "true";
    const variables = pasted
      ? $("[data-env-paste]").value.split("\n").filter((line) => /^[^#]+=/.test(line.trim())).length
      : $$(".env-key").filter((input) => input.value.trim()).length;
    summary("variables", variables ? plural(variables, "variable") : "None");

    const start = startCommand();
    summary("command", start.changed ? `${commandInput.value} ${argsInput.value}`.trim() || "Image default" : "Image default");
    $("[data-reset-command]").hidden = !start.changed || !image?.found;

    const type = $("#health_check_type").value;
    const port = $("#health_check_port").value;
    summary("health", {
      none: $("#health_check_url").value ? "URL only" : "Off",
      http: `HTTP ${$("#health_check_path").value || "/"}${port && ` on port ${port}`}`,
      tcp: `TCP${port && ` port ${port}`}`,
      command: edited.has("health") || !image?.health_check ? "Command" : "Command from the image",
    }[type]);

    summary("storage", $("#use_persistent_storage").checked
      ? [$("#storage_size").value, $("#storage_mount_path").value].filter(Boolean).join(" at ") || "On" : "None");
  }

  // --- events ---

  $$("[data-network-tab]").forEach((tab) => {
    tab.addEventListener("click", () => showTab(tab.dataset.networkTab));
    tab.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      showTab(tab.dataset.networkTab === "internal" ? "public" : "internal", true);
    });
  });
  $("[data-add-port]").addEventListener("click", () => {
    edited.add("ports");
    field(addPort(), "port").focus();
  });
  $("[data-add-address]").addEventListener("click", addAddress);
  $("[data-reset-command]").addEventListener("click", () => {
    edited.delete("command");
    fillDefaults();
  });
  form.addEventListener("click", (event) => {
    const row = event.target.closest("[data-remove]")?.closest("[data-port-row], [data-address-row]");
    if (row) {
      if (row.matches("[data-port-row]")) edited.add("ports");
      row.latest = null;
      row.remove();
      addressRows().forEach((other) => other.check()); // it may have been a duplicate
    }
    if (event.target.closest("button")) window.setTimeout(refresh); // after the variables editor
  });

  const lookUpSoon = debounce(700, lookUpImage);
  form.addEventListener("input", (event) => {
    const { target } = event;
    if (target === imageInput) lookUpSoon();
    if (target.closest("[data-port-row]")) edited.add("ports");
    if (target === commandInput || target === argsInput) edited.add("command");
    if (target.closest(".health-check-fields")) {
      edited.add("health");
      if (target.id === "health_check_type" && !$("#health_check_port").value) $("#health_check_port").value = firstPort();
    }
    if (target.id === "use_persistent_storage") {
      $("#storage_size").required = $("#storage_mount_path").required = target.checked;
    }
    if (target === nameInput) {
      addressRows().filter((row) => "follows" in row.dataset).forEach((row) => {
        field(row, "subdomain").value = slug();
        row.check();
      });
    }
    const address = target.closest("[data-address-row]");
    if (address && target.dataset.field !== "port") {
      if (target.dataset.field === "subdomain") delete address.dataset.follows;
      address.check();
    }
    refresh();
  });
  imageInput.addEventListener("change", lookUpImage);

  // --- deploying ---

  function reveal(element) {
    const section = element.closest("details");
    if (section) section.open = true;
    const panel = element.closest("[role='tabpanel']");
    if (panel?.hidden) showTab(panel.id.replace("panel-", ""));
  }

  function showError(message) {
    errorBox.hidden = !message;
    errorBox.textContent = message;
    if (message) errorBox.scrollIntoView({ block: "nearest" });
  }

  form.noValidate = true; // the browser can't point at a field in a closed section
  let sending = false;
  form.addEventListener("submit", async (event) => {
    if (event.defaultPrevented) { // by the variables editor, which shows what's wrong
      reveal($("[data-env-error]"));
      $("[data-env-error]").scrollIntoView({ block: "center" });
      return;
    }
    event.preventDefault();
    if (sending) return;
    showError("");
    const invalid = [...form.elements].find((control) => control.willValidate && !control.checkValidity());
    if (invalid) {
      reveal(invalid);
      invalid.reportValidity();
      return;
    }

    sending = submitButton.disabled = true;
    try {
      lookUpImage();
      while (lookup) {
        submitButton.textContent = "Checking the image…";
        await lookup;
      }
      if (image?.compatibility?.status === "incompatible" && !warned) {
        warned = true;
        submitButton.textContent = "Deploy anyway";
        showError(image.compatibility.message);
        return;
      }
      submitButton.textContent = "Deploying…";
      const data = new FormData(form);
      const start = startCommand();
      data.set("command", start.command);
      data.set("args", start.args);
      data.set("ports", internalPorts().map((ports) => ports.join(":")).join(","));
      data.set("public_routes", JSON.stringify(addressRows().map(readAddress)));
      const response = await fetch(form.getAttribute("action") || window.location.href, {
        method: "POST", body: data, headers: { Accept: "application/json" }, credentials: "same-origin",
      });
      const answer = await response.json().catch(() => ({}));
      if (!response.ok || !answer.url) {
        throw new Error(answer.error || "The console didn't answer. Check the overview before you try again.");
      }
      window.location.assign(answer.url);
      return;
    } catch (error) {
      showError(error.message);
      submitButton.textContent = warned ? "Deploy anyway" : "Deploy";
    } finally {
      sending = submitButton.disabled = false;
    }
  });

  refresh();
  if (imageInput.value) lookUpImage(); // kept by the browser when going back
})();
