// A log: a table with filters, which loads what's new every few seconds and older pages on
// request. Used by network-log.js and audit-log.js.
//
// The page's elements are named after id: #id is the table's box with the data-endpoint,
// and there are #id-rows, -filters, -builder, -fields, -more, -error and -notices.
window.logTable = (() => {
  const REFRESH_EVERY = 10000;
  const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const day = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
  const full = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "long" });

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
    element.title = entry.last_seen ? `${full.format(seen)} to ${full.format(new Date(entry.last_seen))}` : full.format(seen);
    element.textContent = time.format(seen);
    const today = seen.toDateString() === new Date().toDateString();
    return cell("netlog-nowrap", element, today ? "" : day.format(seen));
  }

  // switches: names of checkboxes in the filters' form
  // rowsOf(entry): its table rows, of which the first is given the entry's ID
  // emptyText(params): what to say when there is nothing
  function create({ id, columns, switches = [], rowsOf, emptyText }) {
    const table = document.getElementById(id);
    const rows = document.getElementById(`${id}-rows`);
    const form = document.getElementById(`${id}-filters`);
    const more = document.getElementById(`${id}-more`);
    const errorBox = document.getElementById(`${id}-error`);
    const notices = document.getElementById(`${id}-notices`);

    let entries = new Map(); // by ID
    let older = null; // where the entries after the last one shown start
    let request = 0; // the latest one; answers to earlier ones are for other filters
    let loading = false;

    // --- filters, which are also in the page's address ---

    const fields = JSON.parse(document.getElementById(`${id}-fields`).textContent);
    const builder = createFilterBuilder(document.getElementById(`${id}-builder`), fields, () => changed());

    function filters() {
      const params = new URLSearchParams();
      const search = form.elements.q.value.trim();
      if (search) params.set("q", search);
      const { conditions, match } = builder.value();
      if (conditions.length) params.set("filters", JSON.stringify(conditions));
      if (conditions.length > 1 && match === "any") params.set("match", match);
      for (const name of switches) if (form.elements[name].checked) params.set(name, "1");
      return params;
    }

    function readAddress() {
      const params = new URLSearchParams(location.search);
      form.elements.q.value = params.get("q") || "";
      for (const name of switches) form.elements[name].checked = params.get(name) === "1";
      let conditions = [];
      try {
        conditions = JSON.parse(params.get("filters") || "[]");
      } catch { /* a link that was cut off */ }
      builder.set(conditions, params.get("match"));
    }

    // --- rows ---

    function render() {
      // the rows are replaced every few seconds, which would lose the keyboard's place
      const focusedRow = rows.contains(document.activeElement) && document.activeElement.closest("tr");
      const focusedLink = focusedRow && [...focusedRow.querySelectorAll("a, button")].indexOf(document.activeElement);

      const sorted = [...entries.values()].sort((a, b) => Date.parse(b.time) - Date.parse(a.time) || b.id - a.id);
      rows.replaceChildren(...sorted.flatMap((entry) => {
        const made = rowsOf(entry, render);
        made[0].dataset.id = entry.id;
        return made;
      }));
      if (focusedRow) {
        rows.querySelector(`tr[data-id="${focusedRow.dataset.id}"]`)?.querySelectorAll("a, button")[focusedLink]?.focus({ preventScroll: true });
      }
      if (!sorted.length) {
        const row = document.createElement("tr");
        const empty = cell("empty-row", emptyText(filters()));
        empty.colSpan = columns;
        row.append(empty);
        rows.append(row);
      }
      more.hidden = !older;
    }

    // --- loading ---

    // mode: "replace" for other filters, "refresh" for what's new, "older" for the next page
    async function load(mode) {
      const current = ++request;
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
        if (current !== request) return;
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
        if (current !== request) return;
        errorBox.textContent = error instanceof TypeError ? "The console can't be reached. Trying again…" : error.message;
        errorBox.hidden = false;
        if (mode === "replace") {
          entries = new Map();
          older = null;
          rows.replaceChildren();
          more.hidden = true;
        }
      } finally {
        if (current === request) {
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
  }

  return { create, link, cell, timeCell };
})();
