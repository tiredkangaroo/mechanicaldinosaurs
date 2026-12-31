(() => {
  const { link, cell, timeCell } = logTable;
  const open = new Set(); // IDs of the entries whose details are shown

  // Everything here can come from someone else's request, so it is only ever added as text.
  function details(entry) {
    const list = document.createElement("dl");
    const add = (label, value) => {
      if (value === "" || value === null || value === undefined) return;
      const name = document.createElement("dt");
      const content = document.createElement("dd");
      name.textContent = label;
      content.textContent = typeof value === "object" ? JSON.stringify(value, null, 1) : String(value);
      list.append(name, content);
    };
    add("Entry", entry.id);
    add("Event", entry.action);
    add("Target", [entry.target_type.replaceAll("_", " "), entry.target_id].filter(Boolean).join(": "));
    add("IP address", entry.ip);
    add("Browser or client", entry.user_agent);
    add("HTTP status", entry.status_code);
    for (const [name, value] of Object.entries(entry.metadata || {})) add(name.replaceAll("_", " "), value);
    const row = document.createElement("tr");
    row.className = "audit-details";
    row.id = `audit-details-${entry.id}`;
    const box = cell("", list);
    box.colSpan = 6;
    row.append(box);
    return row;
  }

  function outcomeCell(entry) {
    const pill = document.createElement("span");
    pill.className = `status-pill ${entry.outcome === "success" ? "status-running" : "status-critical"}`;
    pill.textContent = entry.outcome_label;
    return cell("netlog-nowrap", pill);
  }

  function rowsOf(entry, render) {
    const shown = open.has(entry.id);
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "button-secondary audit-toggle";
    toggle.textContent = shown ? "−" : "+";
    toggle.setAttribute("aria-label", "Details");
    toggle.setAttribute("aria-expanded", String(shown));
    if (shown) toggle.setAttribute("aria-controls", `audit-details-${entry.id}`);
    toggle.addEventListener("click", () => {
      if (!open.delete(entry.id)) open.add(entry.id);
      render();
    });
    const row = document.createElement("tr");
    row.append(
      timeCell(entry),
      cell("netlog-source", entry.actor ? link(entry.actor, entry.user_url) : "Nobody signed in",
        entry.api_key && [link(entry.api_key, entry.api_key_url)]),
      cell("audit-event", entry.description, entry.action),
      cell("netlog-nowrap", entry.source),
      outcomeCell(entry),
      cell("netlog-nowrap", toggle),
    );
    return shown ? [row, details(entry)] : [row];
  }

  logTable.create({
    id: "audit", columns: 6, rowsOf,
    emptyText: (params) => (params.size ? "Nothing matches these filters." : "Nothing recorded yet."),
  });
})();
