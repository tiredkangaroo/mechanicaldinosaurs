// On the page of a launched VM: how far it is, and its files.
(() => {
  const panel = document.getElementById("vm-launch");
  const part = (name) => panel.querySelector(`[data-${name}]`);
  const opened = Date.now();

  function describe({ state, system_name: system, error, files }) {
    const done = files.filter((file) => file.state !== "waiting").length;
    const failed = files.filter((file) => file.state === "failed").length;
    if (state === "failed") return `Setting up the VM failed: ${error}`;
    if (state === "starting") {
      return Date.now() - opened < 5 * 60 * 1000
        ? `${system} is starting. It logs in by itself.`
        : `${system} hasn't said that it has started. If the machine has a firewall, VMs must be able to reach it on port 6338.`;
    }
    if (state === "downloading") return `Downloading ${Math.min(done + 1, files.length)} of ${files.length} files…`;
    if (!files.length) return `${system} is ready.`;
    if (failed === files.length) return `${system} is ready, but nothing could be downloaded.`;
    if (failed) return `${system} is ready, but ${failed} of ${files.length} files could not be downloaded. The rest are in the Downloads folder.`;
    return `${system} is ready. ${files.length === 1 ? "The file is" : "The files are"} in the Downloads folder.`;
  }

  function show(launch) {
    part("text").textContent = describe(launch);
    part("text").classList.toggle("is-error", launch.state === "failed");
    part("files").replaceChildren(
      ...launch.files.map((file) => {
        const item = document.createElement("li");
        const name = document.createElement("strong");
        name.textContent = file.name || file.url.split("?")[0];
        const status = document.createElement("span");
        status.textContent = { done: "downloaded", failed: `failed: ${file.error}`, waiting: "waiting" }[file.state];
        status.classList.toggle("is-error", file.state === "failed");
        item.append(name, " ", status);
        return item;
      }),
    );
    panel.hidden = false;
  }

  async function poll() {
    try {
      const response = await fetch(panel.dataset.launchUrl, { headers: { Accept: "application/json" } });
      if (response.status === 404 || response.status === 401) return;
      if (response.ok) {
        const launch = await response.json();
        show(launch);
        if (launch.state === "ready" || launch.state === "failed") return;
      }
    } catch {
      // try again
    }
    setTimeout(poll, 2000);
  }
  poll();
})();
