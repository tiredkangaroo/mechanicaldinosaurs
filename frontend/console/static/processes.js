// The processes on a machine's page.
(() => {
  const { element, request } = Services;
  const card = document.getElementById("processes");
  const filters = document.getElementById("processes-filters");
  const table = document.getElementById("processes-table");
  const body = document.getElementById("processes-rows");
  const pages = document.getElementById("processes-pages");
  const errorBox = document.getElementById("processes-error");
  const PER_PAGE = 10;
  const REFRESH_EVERY = 5000;

  let data = null;
  let sort = "cpu";
  let page = 0;
  let loading = false;

  const disk = (process) => (process.disk_read === null ? null : process.disk_read + process.disk_write);
  const VALUE = { cpu: (process) => process.cpu_percent, memory: (process) => process.memory, disk };

  function bytes(value) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return `${value.toFixed(unit && value < 100 ? 1 : 0)} ${units[unit]}`;
  }
  const percent = (value) => `${value.toFixed(1)}%`;

  function found() {
    const words = filters.q.value.toLowerCase().split(/\s+/).filter(Boolean);
    const value = VALUE[sort];
    return data.processes
      .filter((process) => {
        const text = `${process.name} ${process.command} ${process.user} ${process.pid}`.toLowerCase();
        return words.every((word) => text.includes(word));
      })
      // many use no CPU or disk at all; memory puts those in a useful order that stays the same
      .sort((a, b) => (value(b) ?? -1) - (value(a) ?? -1) || b.memory - a.memory || a.pid - b.pid);
  }

  function cell(column, text, detail) {
    const node = element("td", { className: "process-number" }, text);
    node.dataset.column = column;
    if (detail) node.append(element("small", { textContent: detail }));
    return node;
  }

  function row(process) {
    const command = process.command || "Kernel thread or no command line";
    const io = disk(process);
    return element("tr", {},
      element("td", { className: "process-name" },
        element("span", {}, element("strong", { textContent: process.name || "Unknown" }), ` ${process.pid}`),
        element("small", { textContent: command, title: command })),
      element("td", { className: "process-user", textContent: process.user }),
      cell("cpu", percent(process.cpu_percent)),
      cell("memory", bytes(process.memory), data.memory_capacity ? percent(100 * process.memory / data.memory_capacity) : ""),
      cell("disk", io === null ? "—" : `${bytes(io)}/s`,
        io ? `${bytes(process.disk_read)} read, ${bytes(process.disk_write)} written` : ""));
  }

  function render() {
    const processes = found();
    const last = Math.max(0, Math.ceil(processes.length / PER_PAGE) - 1);
    page = Math.min(page, last);
    const start = page * PER_PAGE;
    const shown = processes.slice(start, start + PER_PAGE);

    body.replaceChildren(...shown.map(row));
    if (!shown.length) {
      body.append(element("tr", {}, element("td", { colSpan: 5, className: "empty-row", textContent: "No processes match." })));
    }
    for (const button of filters.querySelectorAll("[data-sort]")) {
      button.setAttribute("aria-pressed", String(button.dataset.sort === sort));
    }
    for (const heading of table.querySelectorAll("th[data-column]")) {
      if (heading.dataset.column === sort) heading.setAttribute("aria-sort", "descending");
      else heading.removeAttribute("aria-sort");
    }
    const total = data.processes.length;
    document.getElementById("processes-count").textContent =
      processes.length === total ? `${total} running` : `${processes.length} of ${total}`;
    pages.hidden = last === 0;
    const position = `${start + 1}–${start + shown.length} of ${processes.length}`;
    const label = document.getElementById("processes-page");
    if (label.textContent !== position) label.textContent = position; // it's read aloud when it changes
    pages.querySelector('[data-step="-1"]').disabled = page === 0;
    pages.querySelector('[data-step="1"]').disabled = page === last;
  }

  async function load(refresh) {
    if (loading) return;
    loading = true;
    try {
      data = await request("GET", card.dataset.url + (refresh ? "?refresh=1" : ""));
      errorBox.hidden = true;
      render();
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    } finally {
      loading = false;
      body.removeAttribute("aria-busy");
      table.hidden = filters.hidden = data === null;
    }
  }

  filters.addEventListener("input", () => { page = 0; if (data) render(); });
  filters.addEventListener("submit", (event) => event.preventDefault());
  filters.addEventListener("click", (event) => {
    const button = event.target.closest("[data-sort]");
    if (!button) return;
    sort = button.dataset.sort;
    page = 0;
    if (data) render();
  });
  pages.addEventListener("click", (event) => {
    const button = event.target.closest("[data-step]");
    if (!button) return;
    page += Number(button.dataset.step);
    render();
  });
  const refresh = () => { if (!document.hidden) load(true); };
  setInterval(refresh, REFRESH_EVERY);
  document.addEventListener("visibilitychange", refresh);
  load(false);
})();
