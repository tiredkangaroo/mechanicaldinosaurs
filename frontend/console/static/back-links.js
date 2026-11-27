(() => {
  const link = document.querySelector(".back-link");
  if (!link || !document.referrer) return;

  try {
    const previous = new URL(document.referrer);
    const current = new URL(window.location.href);
    if (
      previous.origin !== current.origin ||
      (previous.pathname === current.pathname && previous.search === current.search)
    ) {
      return;
    }

    link.href = previous.href;
    link.textContent = "← Back";
    link.setAttribute("aria-label", "Go back to the previous page");
  } catch {
    // Keep the page's safe fallback link if the referrer cannot be parsed.
  }
})();
