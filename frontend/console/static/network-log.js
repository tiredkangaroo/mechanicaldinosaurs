(() => {
  const table = document.getElementById("netlog");
  const rows = document.getElementById("netlog-rows");
  const form = document.getElementById("netlog-filters");
  const more = document.getElementById("netlog-more");
  const errorBox = document.getElementById("netlog-error");
  const notices = document.getElementById("netlog-notices");
  const REFRESH_EVERY = 10000;

  let entries = new Map(); // by ID
  let older = null; // where the entries after the last one shown start
  let request = 0; // the latest one; answers to earlier ones are for other filters
  let loading = false;

  // --- filters, which are also in the page's address ---

  const fields = JSON.parse(document.getElementById("netlog-fields").textContent);
  const builder = createFilterBuilder(document.getElementById("netlog-builder"), fields, () => changed());

  function filters() {
    const params = new URLSearchParams();
    const search = form.elements.q.value.trim();
    if (search) params.set("q", search);
    const { conditions, match } = builder.value();
    if (conditions.length) params.set("filters", JSON.stringify(conditions));
    if (conditions.length > 1 && match === "any") params.set("match", match);
    if (form.elements.internal.checked) params.set("internal", "1");
    return params;
  }

  function readAddress() {
    const params = new URLSearchParams(location.search);
    form.elements.q.value = params.get("q") || "";
    form.elements.internal.checked = params.get("internal") === "1";
    let conditions = [];
    try {
      conditions = JSON.parse(params.get("filters") || "[]");
    } catch { /* a link that was cut off */ }
    builder.set(conditions, params.get("match"));
  }

  // --- rows ---

  const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const day = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
  const full = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "long" });

  function bytes(count) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let unit = 0;
    while (count >= 1000 && unit < units.length - 1) {
      count /= 1000;
      unit += 1;
    }
    return `${count >= 10 || unit === 0 ? Math.round(count) : count.toFixed(1)} ${units[unit]}`;
  }

  // Names in the log come from the network, so they are only ever added as text.
  function link(text, url, title) {
    if (!url) return text;
    const a = document.createElement("a");
    a.href = url;
    a.textContent = text;
    if (title) a.title = title;
    return a;
  }

  // detail is text, or a list of text and elements
  function cell(className, text, detail) {
    const td = document.createElement("td");
    td.className = className;
    td.append(text);
    if (detail?.length) {
      const small = document.createElement("small");
      small.append(...[detail].flat());
      td.append(small);
    }
    return td;
  }

  function timeCell(entry) {
    const seen = new Date(entry.time);
    const element = document.createElement("time");
    element.dateTime = entry.time;
    element.title = `${full.format(seen)} to ${full.format(new Date(entry.last_seen))}`;
    element.textContent = time.format(seen);
    const today = seen.toDateString() === new Date().toDateString();
    return cell("netlog-nowrap", element, today ? "" : day.format(seen));
  }

  function sourceCell(entry) {
    const machine = link(entry.machine, entry.machine_url);
    const details = [""]; // after the machine
    if (entry.kind === "pod") details.push("pod");
    if (entry.namespace && entry.namespace !== "default") details.push(entry.namespace);
    if (entry.kind) return cell("netlog-source", link(entry.name || "Unknown pod", entry.source_url), [machine, details.join(" · ")]);
    if (entry.detail) details.push(entry.detail);
    const none = document.createElement("span");
    none.className = "list-row-meta";
    none.textContent = "Unattributed";
    none.title = "Not from a deployment or service";
    return cell("netlog-source", none, [machine, details.join(" · ")]);
  }

  function remoteCell(entry) {
    if (entry.tunnel) {
      const visitor = document.createElement("span");
      visitor.className = entry.ip ? "netlog-remote" : "list-row-meta";
      visitor.textContent = entry.ip || "Unknown visitor";
      return cell("netlog-remote-cell", visitor, `${entry.public_host ? `to ${entry.public_host} ` : ""}through Cloudflare`);
    }
    const address = entry.ip.includes(":") ? `[${entry.ip}]` : entry.ip;
    const remote = entry.host || address;
    // the port belongs to the side that was connected to
    const port = entry.port && entry.direction === "out" ? `:${entry.port}` : "";
    const details = [];
    if (entry.host) details.push(entry.ip);
    if (entry.port && entry.direction === "in") details.push(`to port ${entry.port}`);
    const span = document.createElement("span");
    span.className = "netlog-remote";
    span.textContent = remote + port;
    return cell("netlog-remote-cell", span, details.join(" · "));
  }

  function trafficCell(entry) {
    const count = entry.ongoing ? "ongoing"
      : entry.protocol === "icmp" ? ""
      : entry.tunnel && entry.ip ? `${entry.connections.toLocaleString()} request${entry.connections === 1 ? "" : "s"}`
      : `${entry.connections.toLocaleString()} connection${entry.connections === 1 ? "" : "s"}`;
    return cell("netlog-nowrap", `↑ ${bytes(entry.sent)}  ↓ ${bytes(entry.received)}`, count);
  }

  function directionCell(entry) {
    if (entry.direction === "out") return cell("netlog-nowrap", "→ Out");
    return cell("netlog-nowrap", link("← In", entry.ingress_url, "Show in ingress settings"));
  }

  function render() {
    // the rows are replaced every few seconds, which would lose the keyboard's place
    const focusedRow = rows.contains(document.activeElement) && document.activeElement.closest("tr");
    const focusedLink = focusedRow && [...focusedRow.querySelectorAll("a")].indexOf(document.activeElement);

    const sorted = [...entries.values()].sort((a, b) => Date.parse(b.time) - Date.parse(a.time) || b.id - a.id);
    rows.replaceChildren(...sorted.map((entry) => {
      const row = document.createElement("tr");
      row.dataset.id = entry.id;
      row.append(
        timeCell(entry),
        sourceCell(entry),
        directionCell(entry),
        remoteCell(entry),
        cell("netlog-nowrap", entry.protocol.toUpperCase()),
        trafficCell(entry),
      );
      return row;
    }));
    if (focusedRow) {
      rows.querySelector(`tr[data-id="${focusedRow.dataset.id}"]`)?.querySelectorAll("a")[focusedLink]?.focus({ preventScroll: true });
    }
    if (!sorted.length) {
      const row = document.createElement("tr");
      const params = filters();
      const internal = params.has("internal");
      params.delete("internal");
      const empty = cell("empty-row", params.size ? "Nothing matches these filters."
        : internal ? "Nothing recorded yet." : "No traffic with the internet recorded yet.");
      empty.colSpan = 6;
      row.append(empty);
      rows.append(row);
    }
    more.hidden = !older;
  }

  // --- loading ---

  // mode: "replace" for other filters, "refresh" for what's new, "older" for the next page
  async function load(mode) {
    const id = ++request;
    loading = true;
    table.setAttribute("aria-busy", "true");
    const params = filters();
    if (mode === "older") params.set("before", older);
    try {
      const response = await fetch(`${table.dataset.endpoint}?${params}`, {
        credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-store",
      });
      if (!(response.headers.get("content-type") || "").includes("application/json")) {
        throw new Error(response.redirected ? "Sign in again to continue." : `The log could not be loaded (${response.status}).`);
      }
      const data = await response.json();
      if (id !== request) return;
      if (!response.ok) throw new Error(data.error || `The log could not be loaded (${response.status}).`);

      // after a long time away, what's new may not reach what is already shown
      const gap = mode === "refresh" && data.next && !data.entries.some((entry) => entries.has(entry.id));
      if (mode === "replace" || gap) entries = new Map();
      if (mode !== "refresh" || gap || !entries.size) older = data.next;
      for (const entry of data.entries) entries.set(entry.id, entry);
      errorBox.hidden = true;
      notices.replaceChildren(...data.notices.map((text) => {
        const notice = document.createElement("p");
        notice.textContent = text;
        return notice;
      }));
      render();
    } catch (error) {
      if (id !== request) return;
      errorBox.textContent = error instanceof TypeError ? "The console can't be reached. Trying again…" : error.message;
      errorBox.hidden = false;
      if (mode === "replace") {
        entries = new Map();
        older = null;
        rows.replaceChildren();
        more.hidden = true;
      }
    } finally {
      if (id === request) {
        loading = false;
        table.removeAttribute("aria-busy");
      }
    }
  }

  function changed() {
    const params = filters();
    history.replaceState(null, "", params.size ? `?${params}` : location.pathname);
    load("replace");
  }

  let typing;
  form.addEventListener("input", (event) => {
    if (!event.target.name) return; // in the filter panel, which says itself when a filter changed
    clearTimeout(typing);
    typing = setTimeout(changed, event.target.name === "q" ? 300 : 0);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    clearTimeout(typing);
    changed();
  });
  more.addEventListener("click", () => { if (!loading) load("older"); });
  const refresh = () => {
    const selecting = rows.contains(getSelection().anchorNode) && !getSelection().isCollapsed;
    if (!document.hidden && !loading && !selecting) load("refresh");
  };
  setInterval(refresh, REFRESH_EVERY);
  document.addEventListener("visibilitychange", refresh);

  readAddress();
  load("replace");
})();
