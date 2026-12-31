// The registry logins in the settings: fills in known registries, and tests a login
// without leaving the page (so the password doesn't have to be entered again).
document.addEventListener("DOMContentLoaded", () => {
  const HINTS = {
    "ghcr.io": "Use your GitHub username and a personal access token (classic) with read:packages. If your organization uses SSO, authorize the token for it.",
    "docker.io": "Use your Docker ID and a personal access token that can read.",
    "registry.gitlab.com": "Use a deploy token or personal access token with read_registry.",
    "": "Enter its address as in image names. Registries whose passwords expire within hours, like Amazon ECR, need a new one each time.",
  };

  document.querySelectorAll("[data-registry-form]").forEach((form) => {
    const registry = form.elements.registry;
    const path = form.querySelector("[data-registry-path]");
    const showPath = () => {
      const hub = /^(https:\/\/)?((index|registry-1)\.)?docker\.io\/?$/i.test(registry.value.trim());
      path.classList.toggle("hidden", hub);
      if (hub) form.elements.path.value = "";
    };

    const preset = form.querySelector("[data-registry-preset]");
    if (preset) {
      const select = preset.querySelector("select");
      const choose = () => {
        preset.querySelector("small").textContent = HINTS[select.value];
        registry.closest("label").classList.toggle("hidden", select.value !== "");
        showPath();
      };
      // after an error, the form still has what was entered
      if (registry.value) select.value = registry.value in HINTS ? registry.value : "";
      else registry.value = select.value;
      select.addEventListener("change", () => {
        registry.value = select.value;
        choose();
      });
      preset.classList.remove("hidden");
      choose();
    }
    registry.addEventListener("input", showPath);
    showPath();

    const test = form.querySelector("[data-registry-test]");
    const button = test.querySelector("button");
    const status = test.querySelector("[role=status]");
    test.classList.remove("hidden");
    const show = (text, kind) => {
      status.textContent = text;
      status.className = kind;
      status.hidden = false;
    };
    button.addEventListener("click", async () => {
      // a saved login can be tested without entering its password
      if (form.dataset.registryId ? !registry.reportValidity() : !form.reportValidity()) return;
      const body = { image: test.querySelector("[data-test-image]").value };
      for (const name of ["registry", "path", "username", "password"]) body[name] = form.elements[name].value;
      if (form.dataset.registryId) body.registry_id = Number(form.dataset.registryId);
      button.disabled = true;
      show("Testing…", "list-row-meta");
      try {
        const response = await fetch(test.dataset.registryTest, {
          method: "POST",
          headers: {
            "Content-Type": "application/json", Accept: "application/json",
            "X-CSRFToken": form.elements.csrfmiddlewaretoken.value,
          },
          body: JSON.stringify(body),
        });
        const answer = await response.json();
        show(answer.message || answer.error, response.ok ? "notice-success" : "error-flash");
      } catch {
        show("The console couldn't be reached. Try again.", "error-flash");
      } finally {
        button.disabled = false;
      }
    });
  });
});
