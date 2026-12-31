// The Filter button and its panel: conditions of a field, an operator and any number of
// values. createFilterBuilder(root, fields, onChange, options) returns value() and set().
// Options: groups, to allow groups of conditions, and noun, what is being filtered.
//
// A field's type decides its operators: text, number, time, choice, yesno or json. With
// "empty" it can also be filtered by whether it has a value. Logs have fields without a type:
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

  const PICK = [["any", "is any of"], ["none", "is none of"]];
  const CONTAINS = [["contains", "contains any of"], ["excludes", "contains none of"]];
  const MOMENTS = [["after", "is on or after"], ["before", "is before"], ["last", "is in the last"], ["next", "is in the next"]];
  const TYPES = {
    text: [...CONTAINS, ...PICK, ["starts", "starts with"], ["ends", "ends with"]],
    number: [["any", "="], ["none", "≠"], ["lt", "<"], ["lte", "≤"], ["gt", ">"], ["gte", "≥"]],
    time: MOMENTS,
    choice: PICK,
    yesno: [["any", "is"]],
    json: CONTAINS,
  };
  const EMPTY = [["empty", "is empty"], ["filled", "is not empty"]];
  const UNITS = [["h", "hours"], ["d", "days"], ["w", "weeks"], ["m", "months"]];
  const MAX_DEPTH = 3; // the filters themselves, and groups in groups

  const operators = (field) => field.type ? [...TYPES[field.type], ...(field.empty ? EMPTY : [])] : field.time ? [["after", "is on or after"], ["before", "is before"]] : [
    ...(field.partial ? [["contains", "contains any of"], ["excludes", "contains none of"]] : []),
    ["any", "is any of"], ["none", "is none of"],
  ];

  // What the values are entered with. Changing to an operator with another one clears them.
  function controlFor(field, op) {
    if (op === "empty" || op === "filled") return noControl;
    if (op === "last" || op === "next") return spanControl;
    if (field.time || field.type === "time") return timeControl;
    if (field.type === "number") return numberControl;
    if (field.type === "yesno") return yesNoControl;
    return valuesControl;
  }

  const noControl = () => make("span", { className: "filter-none" });

  function numberControl(field, values, onChange) {
    const input = make("input", { type: "number", step: "any", className: "filter-single", value: values[0] ?? "" });
    input.setAttribute("aria-label", `${field.label} value`);
    let waiting;
    input.addEventListener("input", () => {
      clearTimeout(waiting);
      waiting = setTimeout(() => {
        values.splice(0, values.length, ...(input.value === "" ? [] : [input.value]));
        onChange();
      }, 300);
    });
    return input;
  }

  function yesNoControl(field, values, onChange) {
    if (!values.length) values.push(field.options[0].value);
    const control = select(`${field.label} value`, field.options.map(({ value, label }) => [value, label]), values[0], (value) => {
      values.splice(0, values.length, value);
      onChange();
    });
    control.classList.add("filter-single");
    return control;
  }

  // A length of time, kept as "7d".
  function spanControl(field, values, onChange) {
    const saved = /^(\d+)([hdwm])$/.exec(values[0] ?? "") || ["", "7", "d"];
    const amount = make("input", { type: "number", min: 1, max: 9999, value: saved[1] });
    amount.setAttribute("aria-label", "How many");
    const unit = select("Unit", UNITS, saved[2], update);
    function update() {
      const valid = /^[1-9]\d{0,3}$/.test(amount.value);
      values.splice(0, values.length, ...(valid ? [amount.value + unit.value] : []));
      onChange();
    }
    values.splice(0, values.length, saved[1] + saved[2]);
    amount.addEventListener("change", update);
    return make("div", { className: "filter-span" }, amount, unit);
  }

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

  window.createFilterBuilder = (root, fields, onChange, { groups = false, noun = "entries" } = {}) => {
    const button = root.querySelector(".filter-button");
    const panel = root.querySelector(".filter-panel");
    const byName = new Map(fields.map((field) => [field.name, field]));
    // A group is { match, conditions }, and its conditions can be groups too.
    let all = { match: "all", conditions: [] };
    let rows = new Map(); // what is shown for each condition and group

    const isGroup = (entry) => Array.isArray(entry.conditions);
    const flat = (group) => group.conditions.flatMap((entry) => (isGroup(entry) ? flat(entry) : [entry]));
    // without what isn't filled in yet
    const complete = (group) => group.conditions.map((entry) => (isGroup(entry) ? { match: entry.match, conditions: complete(entry) } : entry))
      .filter((entry) => (isGroup(entry) ? entry.conditions.length : entry.values.length || controlFor(byName.get(entry.field), entry.op) === noControl));
    const blank = (field) => ({ field: field.name, op: operators(field)[0][0], values: [] });
    // the next field without a condition
    const next = () => blank(fields.find(({ name }) => !flat(all).some((condition) => condition.field === name)) || fields[0]);

    function renderButton() {
      const names = [...new Set(flat({ conditions: complete(all) }).map((condition) => byName.get(condition.field).label))];
      button.querySelector("span").textContent = names.length ? `Filtered by ${names.join(", ")}` : "Filter";
      button.classList.toggle("is-filtered", names.length > 0);
    }

    function changed() {
      renderButton();
      onChange();
    }

    function focusValue(condition) {
      const inputs = ".filter-values input, .filter-time, .filter-single, .filter-span input";
      const row = rows.get(condition);
      (row.querySelector(inputs) || row.querySelector("select")).focus();
    }

    function joint(group, index) {
      if (index === 0) return make("span", { className: "filter-joint", textContent: "Where" });
      if (index > 1) return make("span", { className: "filter-joint", textContent: group.match === "any" ? "or" : "and" });
      return select("How conditions combine", [["all", "and"], ["any", "or"]], group.match, (value) => {
        group.match = value;
        renderPanel();
        rows.get(group.conditions[1]).querySelector("select").focus();
        changed();
      });
    }

    function removeButton(group, entry, label) {
      const remove = make("button", { type: "button", className: "filter-remove", textContent: "×" });
      remove.setAttribute("aria-label", label);
      remove.addEventListener("click", () => {
        group.conditions.splice(group.conditions.indexOf(entry), 1);
        renderPanel();
        panel.querySelector(":scope > .filter-actions .filter-add").focus();
        changed();
      });
      return remove;
    }

    function conditionRow(group, condition, index) {
      const field = byName.get(condition.field);
      const control = controlFor(field, condition.op);
      return make("div", { className: "filter-row" },
        joint(group, index),
        select("Field", fields.map(({ name, label }) => [name, label]), field.name, (name) => {
          const other = blank(byName.get(name));
          group.conditions[index] = other;
          renderPanel();
          focusValue(other);
          changed();
        }),
        select("Operator", operators(field), condition.op, (op) => {
          condition.op = op;
          if (controlFor(field, op) !== control) {
            condition.values = [];
            renderPanel();
            focusValue(condition);
          }
          changed();
        }),
        control(field, condition.values, changed),
        removeButton(group, condition, `Remove the ${field.label} condition`),
      );
    }

    function groupRow(group, inner, index, depth) {
      const box = make("div", { className: "filter-nested" }, ...entriesOf(inner, depth), actions(inner, depth));
      box.setAttribute("role", "group");
      box.setAttribute("aria-label", "Condition group");
      return make("div", { className: "filter-row filter-group-row" }, joint(group, index), box, removeButton(group, inner, "Remove the group"));
    }

    function entriesOf(group, depth) {
      return group.conditions.map((entry, index) => {
        const row = isGroup(entry) ? groupRow(group, entry, index, depth + 1) : conditionRow(group, entry, index);
        rows.set(entry, row);
        return row;
      });
    }

    function actions(group, depth) {
      const add = make("button", { type: "button", className: "filter-add", textContent: "+ Add condition" });
      add.addEventListener("click", () => {
        const condition = next();
        group.conditions.push(condition);
        renderPanel();
        focusValue(condition);
        changed(); // some have a value from the start
      });
      const box = make("div", { className: "filter-actions" }, add);
      if (groups && depth < MAX_DEPTH) {
        const addGroup = make("button", { type: "button", className: "filter-add-group", textContent: "+ Add group" });
        addGroup.addEventListener("click", () => {
          const condition = next();
          group.conditions.push({ match: "any", conditions: [condition] });
          renderPanel();
          focusValue(condition);
          changed();
        });
        box.append(addGroup);
      }
      return box;
    }

    function renderPanel() {
      rows = new Map();
      const clear = make("button", { type: "button", className: "filter-clear", textContent: "Clear all", hidden: !all.conditions.length });
      clear.addEventListener("click", () => {
        all = { match: "all", conditions: [] };
        renderPanel();
        panel.querySelector(".filter-add").focus();
        changed();
      });
      const bottom = actions(all, 1);
      bottom.append(clear);
      panel.replaceChildren(
        make("p", { textContent: all.conditions.length ? `Show ${noun}` : `No filters yet. Add a condition to show fewer ${noun}.` }),
        ...entriesOf(all, 1), bottom,
      );
    }

    function toggle(open) {
      if (panel.hidden === !open) return;
      panel.hidden = !open;
      button.setAttribute("aria-expanded", String(open));
      if (!open) return;
      if (!all.conditions.length) all.conditions.push(blank(fields[0]));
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

    // from the page's address, so it can be anything
    function read(saved, depth = 1) {
      return (Array.isArray(saved) ? saved : []).flatMap((entry) => {
        if (Array.isArray(entry?.conditions)) {
          const conditions = groups && depth < MAX_DEPTH ? read(entry.conditions, depth + 1) : [];
          return conditions.length ? [{ match: entry.match === "any" ? "any" : "all", conditions }] : [];
        }
        const field = byName.get(entry?.field);
        const values = entry?.values ?? [];
        const valid = field && operators(field).some(([op]) => op === entry.op)
          && Array.isArray(values) && values.every((value) => typeof value === "string" && value);
        return valid ? [{ field: entry.field, op: entry.op, values: [...new Set(values)] }] : [];
      });
    }

    return {
      value: () => ({ conditions: complete(all), match: all.match }),
      set(saved, savedMatch) {
        all = { match: savedMatch === "any" ? "any" : "all", conditions: read(saved) };
        renderButton();
        if (!panel.hidden) renderPanel();
      },
    };
  };
})();
