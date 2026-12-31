// The permission picker's shortcuts: everything, only reading, or nothing.
document.querySelectorAll("[data-permission-grid]").forEach((grid) => {
  const presets = grid.querySelector("[data-permission-presets]");
  const matches = {
    all: () => true,
    read: (box) => box.value.endsWith(":read"),
    none: () => false,
  };
  presets.hidden = false;
  presets.addEventListener("click", (event) => {
    const preset = event.target.closest("[data-preset]")?.dataset.preset;
    if (!preset) return;
    grid.querySelectorAll("[name=permissions]").forEach((box) => { box.checked = matches[preset](box); });
  });
});
