// The permission picker's shortcuts: everything, only reading or nothing, and everything in a row.
document.querySelectorAll("[data-permission-grid]").forEach((grid) => {
  const presets = grid.querySelector("[data-permission-presets]");
  const matches = {
    all: () => true,
    read: (box) => box.value.endsWith(":read"),
    none: () => false,
  };
  const rows = [...grid.querySelectorAll("tbody tr")].map((row) => ({
    boxes: [...row.querySelectorAll("[name=permissions]")],
    button: row.querySelector("[data-row-all]"),
    label: row.querySelector("th").firstChild.textContent.trim(),
  }));
  const isFull = ({ boxes }) => boxes.every((box) => box.checked);

  // a row that is full can be cleared
  function label() {
    for (const row of rows) {
      const text = isFull(row) ? "Clear" : "Select all";
      row.button.textContent = text;
      row.button.setAttribute("aria-label", `${text}: ${row.label}`);
    }
  }

  presets.hidden = false;
  rows.forEach(({ button }) => { button.hidden = false; });
  presets.addEventListener("click", (event) => {
    const preset = event.target.closest("[data-preset]")?.dataset.preset;
    if (!preset) return;
    grid.querySelectorAll("[name=permissions]").forEach((box) => { box.checked = matches[preset](box); });
    label();
  });
  for (const row of rows) {
    row.button.addEventListener("click", () => {
      const checked = !isFull(row);
      row.boxes.forEach((box) => { box.checked = checked; });
      label();
    });
  }
  grid.addEventListener("change", label);
  label();
});
