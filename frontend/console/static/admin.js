// Small things on the admin pages.
(() => {
  // times in the browser's time zone
  const local = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
  function localTimes(root) {
    root.querySelectorAll("time[data-local]").forEach((time) => {
      delete time.dataset.local;
      time.title = time.textContent;
      time.textContent = local.format(new Date(time.dateTime));
    });
  }
  localTimes(document);

  // superusers have every permission, so there is nothing to pick
  const superuser = document.querySelector("[data-superuser]");
  if (superuser) {
    const picker = document.querySelector("[data-unless-superuser]");
    const update = () => { picker.hidden = superuser.checked; };
    superuser.addEventListener("change", update);
    update();
  }

  document.querySelectorAll("[data-audit-user]").forEach((link) => {
    const filters = [{ field: "actor", op: "any", values: [link.dataset.auditUser] }];
    link.href += `?${new URLSearchParams({ filters: JSON.stringify(filters) })}`;
  });

  // picking the records of a table to delete
  function selection(records) {
    const all = records.querySelector("[data-select-all]");
    if (!all) return;
    const boxes = [...records.querySelectorAll("[name=pk]")];
    const button = records.querySelector("[data-delete-selected]");
    const update = () => {
      const count = boxes.filter((box) => box.checked).length;
      button.disabled = !count;
      button.textContent = `${button.dataset.deleteSelected || "Delete"} ${count ? `${count} ` : ""}selected`;
      all.checked = count > 0 && count === boxes.length;
      all.indeterminate = count > 0 && count < boxes.length;
    };
    all.addEventListener("change", () => {
      boxes.forEach((box) => { box.checked = all.checked; });
      update();
    });
    boxes.forEach((box) => box.addEventListener("change", update));
    update();
  }

  document.querySelectorAll("[data-selection]").forEach(selection);

  window.adminPage = { localTimes, selection };
})();
