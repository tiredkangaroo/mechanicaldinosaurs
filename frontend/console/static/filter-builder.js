// The Filter button and its panel: conditions of a field, an operator and any number of
// values. createFilterBuilder(root, fields, onChange) returns value() and set().
//
// A field with options lets you pick from them; the others take what you type, separated by
// spaces or commas (only commas with "phrases"). A "time" field takes one moment. Options
// can come from the network, so they are only ever added as text.
(() => {
  let ids = 0;

  function make(tag, properties = {}, ...children) {
    const element = Object.assign(document.createElement(tag), properties);
    element.append(...children);
    return element;
  }

  function select(label, options, value, onChange) {
    const element = make("select", {}, ...options.map(([key, text]) => new Option(text, key)));
    element.setAttribute("aria-label", label);
    element.value = value;
    element.addEventListener("change", () => onChange(element.value));
    return element;
  }

  const operators = (field) => field.time ? [["after", "is on or after"], ["before", "is before"]] : [
    ...(field.partial ? [["contains", "contains any of"], ["excludes", "contains none of"]] : []),
    ["any", "is any of"], ["none", "is none of"],
  ];

  // One moment, entered in the browser's time zone and kept as UTC.
  function timeControl(field, values, onChange) {
    const input = make("input", { type: "datetime-local", className: "filter-time" });
    input.setAttribute("aria-label", field.label);
    const saved = new Date(values[0] ?? "");
    if (!Number.isNaN(saved.getTime())) {
      input.value = new Date(saved.getTime() - saved.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    input.addEventListener("change", () => {
      const time = new Date(input.value);
      values.splice(0, values.length, ...(Number.isNaN(time.getTime()) ? [] : [time.toISOString()]));
      onChange();
    });
    return input;
  }

  // The chosen values as chips, and an input that searches the options or adds what's typed.
  function valuesControl(field, values, onChange) {
    const listId = `filter-options-${++ids}`;
    const box = make("div", { className: "filter-values" });
    const input = make("input", { type: "text", autocomplete: "off", spellcheck: false });
    input.setAttribute("aria-label", `${field.label} values`);
    const list = make("ul", { className: "filter-options", id: listId, hidden: true });
    let shown = [];
    let active = 0;

    const labelOf = (value) => field.options
      ? field.options.find((option) => option.value === value)?.label ?? value.split("/").pop()
      : value;

    function renderChips() {
      box.querySelectorAll(".filter-chip").forEach((chip) => chip.remove());
      input.before(...values.map((value) => {
        const remove = make("button", { type: "button", textContent: "×" });
        remove.setAttribute("aria-label", `Remove ${labelOf(value)}`);
        remove.addEventListener("click", () => { toggle(value); input.focus(); });
        return make("span", { className: "filter-chip", title: labelOf(value) }, make("span", { textContent: labelOf(value) }), remove);
      }));
      input.placeholder = values.length ? "" : field.options ? "Select…" : field.placeholder || "";
    }

    function toggle(value) {
      const at = values.indexOf(value);
      if (at >= 0) values.splice(at, 1);
      else values.push(value);
      renderChips();
      if (!list.hidden) renderList();
      onChange();
    }

    function addTyped() {
      const typed = input.value.split(field.phrases ? "," : /[\s,]+/).map((value) => value.trim()).filter((value) => value && !values.includes(value));
      input.value = "";
      if (!typed.length) return;
      values.push(...new Set(typed));
      renderChips();
      onChange();
    }

    function renderList() {
      const search = input.value.trim().toLowerCase();
      shown = field.options.filter((option) => `${option.label} ${option.group}`.toLowerCase().includes(search));
      active = Math.max(0, Math.min(active, shown.length - 1));
      const items = [];
      shown.forEach((option, index) => {
        if (option.group && option.group !== shown[index - 1]?.group) {
          items.push(make("li", { className: "filter-group", role: "presentation", textContent: option.group }));
        }
        const item = make("li", { id: `${listId}-${index}`, role: "option", className: index === active ? "is-active" : "" },
          make("span", { textContent: option.label }));
        item.setAttribute("aria-selected", values.includes(option.value));
        item.addEventListener("click", () => { active = index; toggle(option.value); });
        items.push(item);
      });
      if (!shown.length) items.push(make("li", { className: "filter-group", textContent: "Nothing found" }));
      const top = list.scrollTop;
      list.replaceChildren(...items);
      list.scrollTop = top;
      input.setAttribute("aria-activedescendant", shown.length ? `${listId}-${active}` : "");
    }

    function open() {
      if (!list.hidden) return;
      list.hidden = false;
      active = 0;
      input.setAttribute("aria-expanded", "true");
      renderList();
    }

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
    }

    input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "Backspace" && !input.value && values.length) toggle(values.at(-1));
      if (event.key === "Enter") event.preventDefault();
      if (!field.options) {
        if (event.key === "Enter" || event.key === ",") {
          event.preventDefault();
          addTyped();
        }
        return;
      }
      if (event.key === "Escape" && !list.hidden) {
        event.stopPropagation(); // only closes the list
        close();
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (list.hidden) { open(); return; }
        if (!shown.length) return;
        active = (active + (event.key === "ArrowDown" ? 1 : -1) + shown.length) % shown.length;
        renderList();
        list.querySelector(".is-active").scrollIntoView({ block: "nearest" });
      } else if (event.key === "Enter") {
        if (list.hidden) open();
        else if (shown.length) {
          const { value } = shown[active];
          if (input.value) { // the search is done
            input.value = "";
            active = field.options.findIndex((option) => option.value === value);
          }
          toggle(value);
        }
      }
    });
    if (field.options) {
      input.setAttribute("role", "combobox");
      input.setAttribute("aria-expanded", "false");
      input.setAttribute("aria-controls", listId);
      input.setAttribute("aria-autocomplete", "list");
      list.setAttribute("role", "listbox");
      list.setAttribute("aria-multiselectable", "true");
      list.setAttribute("aria-label", field.label);
      input.addEventListener("focus", open);
      input.addEventListener("click", open);
      input.addEventListener("input", () => { open(); active = 0; renderList(); });
      input.addEventListener("blur", () => { input.value = ""; close(); });
    } else {
      input.addEventListener("blur", addTyped);
    }
    // keeps the focus in the input, so the list stays open while picking
    box.addEventListener("mousedown", (event) => {
      if (event.target === input) return;
      event.preventDefault();
      if (event.target === box) input.focus();
    });
    box.append(input, list);
    renderChips();
    return box;
  }

  window.createFilterBuilder = (root, fields, onChange) => {
    const button = root.querySelector(".filter-button");
    const panel = root.querySelector(".filter-panel");
    const byName = new Map(fields.map((field) => [field.name, field]));
    let conditions = [];
    let match = "all";

    const complete = () => conditions.filter((condition) => condition.values.length);
    const blank = (field) => ({ field: field.name, op: operators(field)[0][0], values: [] });

    function renderButton() {
      const names = [...new Set(complete().map((condition) => byName.get(condition.field).label))];
      button.querySelector("span").textContent = names.length ? `Filtered by ${names.join(", ")}` : "Filter";
      button.classList.toggle("is-filtered", names.length > 0);
    }

    function changed() {
      renderButton();
      onChange();
    }

    function joint(index) {
      if (index === 0) return make("span", { className: "filter-joint", textContent: "Where" });
      if (index > 1) return make("span", { className: "filter-joint", textContent: match === "any" ? "or" : "and" });
      return select("How conditions combine", [["all", "and"], ["any", "or"]], match, (value) => {
        match = value;
        renderPanel();
        panel.querySelectorAll(".filter-row")[1].querySelector("select").focus();
        changed();
      });
    }

    function row(condition, index) {
      const field = byName.get(condition.field);
      const remove = make("button", { type: "button", className: "filter-remove", textContent: "×" });
      remove.setAttribute("aria-label", `Remove the ${field.label} condition`);
      remove.addEventListener("click", () => {
        conditions.splice(index, 1);
        renderPanel();
        panel.querySelector(".filter-add").focus();
        changed();
      });
      return make("div", { className: "filter-row" },
        joint(index),
        select("Field", fields.map(({ name, label }) => [name, label]), field.name, (name) => {
          conditions[index] = blank(byName.get(name));
          renderPanel();
          panel.querySelectorAll(".filter-row")[index].querySelector(".filter-values input, .filter-time").focus();
          changed();
        }),
        select("Operator", operators(field), condition.op, (op) => {
          condition.op = op;
          changed();
        }),
        (field.time ? timeControl : valuesControl)(field, condition.values, changed),
        remove,
      );
    }

    function renderPanel() {
      const add = make("button", { type: "button", className: "filter-add", textContent: "+ Add condition" });
      add.addEventListener("click", () => {
        // the next field without a condition
        conditions.push(blank(fields.find(({ name }) => !conditions.some((condition) => condition.field === name)) || fields[0]));
        renderPanel();
        [...panel.querySelectorAll(".filter-values input, .filter-time")].at(-1).focus();
      });
      const clear = make("button", { type: "button", className: "filter-clear", textContent: "Clear all", hidden: !conditions.length });
      clear.addEventListener("click", () => {
        conditions = [];
        renderPanel();
        panel.querySelector(".filter-add").focus();
        changed();
      });
      panel.replaceChildren(
        make("p", { textContent: conditions.length ? "Show entries" : "No filters yet. Add a condition to narrow the log down." }),
        ...conditions.map(row),
        make("div", { className: "filter-actions" }, add, clear),
      );
    }

    function toggle(open) {
      if (panel.hidden === !open) return;
      panel.hidden = !open;
      button.setAttribute("aria-expanded", String(open));
      if (!open) return;
      if (!conditions.length) conditions.push(blank(fields[0]));
      renderPanel();
    }

    button.addEventListener("click", () => toggle(panel.hidden));
    root.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || panel.hidden) return;
      toggle(false);
      button.focus();
    });
    // pointerdown, as a click may have replaced what was clicked by the time it gets here
    document.addEventListener("pointerdown", (event) => { if (!root.contains(event.target)) toggle(false); });

    return {
      value: () => ({ conditions: complete(), match }),
      set(saved, savedMatch) { // from the page's address, so it can be anything
        conditions = (Array.isArray(saved) ? saved : []).filter((condition) => {
          const field = byName.get(condition?.field);
          return field && operators(field).some(([op]) => op === condition.op)
            && Array.isArray(condition.values) && condition.values.every((value) => typeof value === "string" && value);
        }).map(({ field, op, values }) => ({ field, op, values: [...new Set(values)] }));
        match = savedMatch === "any" ? "any" : "all";
        renderButton();
        if (!panel.hidden) renderPanel();
      },
    };
  };
})();
