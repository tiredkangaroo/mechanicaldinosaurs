(() => {
  const page = document.querySelector("[data-async-page]");
  if (!page) return;

  const endpoint = page.dataset.endpoint;
  const cacheEnabled = page.dataset.cache !== "off";
  const cacheKey = `mechanicaldinosaurs:page:v1:${page.dataset.cacheKey || ""}`;
  const targets = [...page.querySelectorAll("[data-fragment]")];
  const maxCacheAge = 7 * 24 * 60 * 60 * 1000;
  let hasCachedData = false;
  let loading = false;

  function currentCsrfToken() {
    return page.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";
  }

  function renderFragments(fragments, useCurrentCsrf = false) {
    for (const target of targets) {
      const html = fragments[target.dataset.fragment];
      if (typeof html !== "string") continue;

      const template = document.createElement("template");
      template.innerHTML = html;
      if (useCurrentCsrf) {
        const token = currentCsrfToken();
        if (token) {
          template.content.querySelectorAll('input[name="csrfmiddlewaretoken"]')
            .forEach((input) => { input.value = token; });
        }
      }
      target.replaceChildren(template.content.cloneNode(true));
      target.removeAttribute("aria-busy");
    }
    page.removeAttribute("aria-busy");
  }

  function readCache() {
    try {
      const cached = JSON.parse(localStorage.getItem(cacheKey));
      if (!cached || cached.version !== 1 || !cached.fragments ||
          typeof cached.savedAt !== "number" ||
          Date.now() - cached.savedAt > maxCacheAge) return null;
      return cached.fragments;
    } catch {
      return null;
    }
  }

  function writeCache(fragments) {
    try {
      localStorage.setItem(cacheKey, JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        fragments,
      }));
    } catch {
      // Storage may be disabled or full; network rendering still works.
    }
  }

  function showLoadError(message) {
    let notice = page.querySelector("[data-async-error]");
    if (!notice) {
      notice = document.createElement("div");
      notice.className = "error-flash async-page-error";
      notice.dataset.asyncError = "";
      notice.setAttribute("role", "alert");
      page.prepend(notice);
    }
    notice.replaceChildren(document.createTextNode(message + " "));
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "button-secondary";
    retry.textContent = "Try again";
    retry.addEventListener("click", refresh);
    notice.append(retry);
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    page.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(endpoint, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`Request failed (${response.status}).`);
      const contentType = response.headers.get("content-type") || "";
      if (!contentType.includes("application/json")) {
        throw new Error("The data request did not return JSON.");
      }
      const fragments = await response.json();
      renderFragments(fragments);
      if (cacheEnabled) writeCache(fragments);
      hasCachedData = true;
      page.querySelector("[data-async-error]")?.remove();
      page.dispatchEvent(new Event("async-page:loaded"));
    } catch {
      if (!hasCachedData) {
        const message = "Some page data could not be loaded.";
        for (const target of targets) {
          target.replaceChildren();
          target.removeAttribute("aria-busy");
        }
        showLoadError(message);
      } else {
        showLoadError("Showing saved data; the latest update could not be loaded.");
      }
    } finally {
      page.removeAttribute("aria-busy");
      loading = false;
    }
  }

  page.addEventListener("async-page:refresh", refresh);

  const cachedFragments = cacheEnabled ? readCache() : null;
  if (cachedFragments) {
    renderFragments(cachedFragments, true);
    hasCachedData = true;
  }
  refresh();
})();
