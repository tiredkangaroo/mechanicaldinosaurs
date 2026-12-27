// The services of a machine.
(() => {
  const { element, request, state, isUp, canStart, atBoot, pill } = Services;
  const page = document.getElementById("services");
  const list = document.getElementById("service-list");
  const filters = document.getElementById("services-filters");
  const errorBox = document.getElementById("services-error");
  const REFRESH_EVERY = 10000;

  let services = null;
  let scope = "own";
  let loading = false;
  const busy = new Set(); // names of services that are being started or stopped

  const isOwn = (service) => service.origin === "custom" || service.origin === "modified";
  const urlFor = (template, name) => template.replace("__service__", () => encodeURIComponent(name));

  function showError(message) {
    errorBox.textContent = message || "";
    errorBox.hidden = !message;
  }

  // --- rows ---

  const RANK = { critical: 0, changing: 1, running: 2, stopped: 3 };

  function shown() {
    const words = filters.q.value.toLowerCase().split(/\s+/).filter(Boolean);
    return services
      .filter((service) => scope === "all" || isOwn(service))
      .filter((service) => !filters.state.value || state(service).kind === filters.state.value)
      .filter((service) => words.every((word) => `${service.name} ${service.description}`.toLowerCase().includes(word)))
      .sort((a, b) => RANK[state(a).kind] - RANK[state(b).kind] || a.name.localeCompare(b.name));
  }

  function actionButton(service, action, label) {
    const button = element("button", { type: "button", className: "button-secondary", textContent: label });
    button.dataset.key = `${action} ${service.name}`;
    button.setAttribute("aria-label", `${label} ${service.name}`);
    button.disabled = busy.has(service.name);
    button.addEventListener("click", () => act(service, action));
    return button;
  }

  function row(service) {
    const link = element("a", { href: urlFor(page.dataset.serviceUrl, service.name), textContent: service.name.replace(/\.service$/, "") });
    link.dataset.key = `open ${service.name}`;
    const boot = atBoot(service);
    const actions = element("div", { className: "service-row-actions" });
    if (isUp(service)) {
      actions.append(actionButton(service, "restart", "Restart"));
      if (!service.daemon) actions.append(actionButton(service, "stop", "Stop"));
    } else if (canStart(service)) {
      actions.append(actionButton(service, "start", "Start"));
    }
    return element("div", { className: "service-row" },
      pill(service),
      element("div", { className: "service-row-name" }, link, element("small", { textContent: service.description })),
      element("span", { className: "service-row-boot", textContent: boot === null ? "" : boot ? "Starts at boot" : "Not at boot" }),
      actions);
  }

  function render() {
    const rows = shown();
    for (const count of filters.querySelectorAll("[data-count]")) {
      count.textContent = services.filter((service) => count.dataset.count === "all" || isOwn(service)).length;
    }
    for (const button of filters.querySelectorAll("[data-scope]")) {
      button.setAttribute("aria-pressed", String(button.dataset.scope === scope));
    }
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    list.replaceChildren(...rows.map(row));
    if (!rows.length) {
      const filtered = filters.q.value.trim() || filters.state.value;
      list.append(element("p", {
        className: "empty-row",
        textContent: filtered ? "No services match." : "No services were added to this machine yet.",
      }));
    }
    if (focused) [...list.querySelectorAll("[data-key]")].find((node) => node.dataset.key === focused)?.focus();
  }

  // --- loading and changing ---

  async function load(refresh) {
    if (loading) return;
    loading = true;
    try {
      const data = await request("GET", page.dataset.listUrl + (refresh ? "?refresh=1" : ""));
      const first = services === null;
      services = data.services;
      if (first && !services.some(isOwn)) scope = "all";
      if (errorBox.dataset.from !== "action") showError("");
      render();
    } catch (error) {
      errorBox.dataset.from = "load";
      showError(error.message);
      if (services === null) list.replaceChildren();
    } finally {
      loading = false;
      list.removeAttribute("aria-busy");
      list.hidden = services === null;
    }
  }

  async function act(service, action) {
    busy.add(service.name);
    errorBox.dataset.from = "";
    showError("");
    render();
    try {
      const updated = await request("POST", urlFor(page.dataset.actionUrl, service.name), { action });
      services = services.map((other) => (other.name === updated.name ? updated : other));
    } catch (error) {
      errorBox.dataset.from = "action";
      showError(`${service.name}: ${error.message}`);
      load(true);
    } finally {
      busy.delete(service.name);
      render();
    }
  }

  filters.addEventListener("input", () => { if (services) render(); });
  filters.addEventListener("submit", (event) => event.preventDefault());
  filters.addEventListener("click", (event) => {
    const button = event.target.closest("[data-scope]");
    if (!button || !services) return;
    scope = button.dataset.scope;
    render();
  });
  const refresh = () => { if (!document.hidden && !busy.size) load(true); };
  setInterval(refresh, REFRESH_EVERY);
  document.addEventListener("visibilitychange", refresh);
  load(false);
})();
