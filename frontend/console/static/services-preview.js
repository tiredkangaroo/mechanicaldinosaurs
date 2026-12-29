// The services on a machine's page: those that failed and those that were added here,
// then others that run until there are enough.
(() => {
  const { element, request, state, isOwn, atBoot, pill, byState } = Services;
  const card = document.getElementById("services-preview");
  const rows = document.getElementById("services-rows");
  const summary = document.getElementById("services-summary");
  const errorBox = document.getElementById("services-error");
  const SHOWN = 6;
  const REFRESH_EVERY = 10000;
  let loading = false;
  let loaded = false;

  const kind = (service) => state(service).kind;
  const failed = (service) => kind(service) === "critical";

  function preview(services) {
    const group = (service) => (failed(service) ? 0 : isOwn(service) ? 1 : 2);
    return services
      .filter((service) => group(service) < 2 || kind(service) !== "stopped")
      .sort((a, b) => group(a) - group(b) || byState(a, b))
      .slice(0, SHOWN);
  }

  function row(service) {
    const href = card.dataset.serviceUrl.replace("__service__", () => encodeURIComponent(service.name));
    const link = element("a", { href, textContent: service.name.replace(/\.service$/, "") });
    const boot = atBoot(service);
    return element("div", { className: "service-row" },
      pill(service),
      element("div", { className: "service-row-name" }, link, element("small", { textContent: service.description })),
      element("span", { className: "service-row-boot", textContent: boot === null ? "" : boot ? "Starts at boot" : "Not at boot" }));
  }

  function render(services) {
    const count = (test) => services.filter(test).length;
    const parts = [`${count((service) => kind(service) === "running")} running`];
    if (count(failed)) parts.push(`${count(failed)} failed`);
    parts.push(`${services.length} in total`);
    summary.textContent = parts.join(" · ");

    const focused = rows.contains(document.activeElement) ? document.activeElement.href : null;
    const shown = preview(services);
    rows.replaceChildren(...shown.map(row));
    if (!shown.length) rows.append(element("p", { className: "list-row-meta", textContent: "No services are running." }));
    if (focused) [...rows.querySelectorAll("a")].find((link) => link.href === focused)?.focus();
  }

  async function load(refresh) {
    if (loading) return;
    loading = true;
    try {
      render((await request("GET", card.dataset.url + (refresh ? "?refresh=1" : ""))).services);
      loaded = true;
      errorBox.hidden = true;
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      if (!loaded) rows.replaceChildren();
    } finally {
      loading = false;
      rows.removeAttribute("aria-busy");
    }
  }

  const refresh = () => { if (!document.hidden) load(true); };
  setInterval(refresh, REFRESH_EVERY);
  document.addEventListener("visibilitychange", refresh);
  load(false);
})();
