(() => {
  const { link, cell, timeCell } = logTable;

  function bytes(count) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let unit = 0;
    while (count >= 1000 && unit < units.length - 1) {
      count /= 1000;
      unit += 1;
    }
    return `${count >= 10 || unit === 0 ? Math.round(count) : count.toFixed(1)} ${units[unit]}`;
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

  function rowsOf(entry) {
    const row = document.createElement("tr");
    row.append(
      timeCell(entry),
      sourceCell(entry),
      directionCell(entry),
      remoteCell(entry),
      cell("netlog-nowrap", entry.protocol.toUpperCase()),
      trafficCell(entry),
    );
    return [row];
  }

  function emptyText(params) {
    const internal = params.has("internal");
    params.delete("internal");
    if (params.size) return "Nothing matches these filters.";
    return internal ? "Nothing recorded yet." : "No traffic with the internet recorded yet.";
  }

  logTable.create({ id: "netlog", columns: 6, switches: ["internal"], rowsOf, emptyText });
})();
