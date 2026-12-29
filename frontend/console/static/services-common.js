// What the list of services and the page of one have in common.
const Services = (() => {
  const csrfToken = () => document.querySelector("[name=csrfmiddlewaretoken]").value;

  function element(tag, properties = {}, ...children) {
    const node = Object.assign(document.createElement(tag), properties);
    node.append(...children);
    return node;
  }

  async function request(method, url, json) {
    const headers = { "X-CSRFToken": csrfToken(), Accept: "application/json" };
    if (json) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch(url, { method, headers, body: json && JSON.stringify(json), cache: "no-store" });
    } catch {
      throw new Error("The console can't be reached.");
    }
    if (response.status === 204) return null;
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
      const error = new Error(data?.error || `The console answered with status ${response.status}.`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  // What to call the state a service is in, and the class of its label.
  function state(service) {
    if (service.load === "masked") return { label: "Masked", kind: "stopped" };
    if (service.load !== "loaded") return { label: "Broken file", kind: "critical" };
    switch (service.active) {
      case "active": return { label: service.sub === "exited" ? "Done" : "Running", kind: "running" };
      case "reloading": return { label: "Reloading", kind: "running" };
      case "failed": return { label: "Failed", kind: "critical" };
      case "activating": return { label: service.sub === "auto-restart" ? "Restarting" : "Starting", kind: "changing" };
      case "deactivating": return { label: "Stopping", kind: "changing" };
      default: return { label: "Stopped", kind: "stopped" };
    }
  }

  // Those that need attention come first.
  const RANK = { critical: 0, changing: 1, running: 2, stopped: 3 };
  const byState = (a, b) => RANK[state(a).kind] - RANK[state(b).kind] || a.name.localeCompare(b.name);

  const isOwn = (service) => service.origin === "custom" || service.origin === "modified";
  const isUp = (service) => ["active", "reloading", "activating"].includes(service.active);
  const canStart = (service) => service.load === "loaded";

  // Whether it starts at boot; null if that can't be turned on or off.
  function atBoot(service) {
    if (service.enabled.startsWith("enabled")) return true;
    return service.enabled === "disabled" ? false : null;
  }

  function pill(service) {
    const { label, kind } = state(service);
    return element("span", { className: `status-pill status-${kind}`, textContent: label });
  }

  return { element, request, state, isOwn, isUp, canStart, atBoot, pill, byState };
})();
