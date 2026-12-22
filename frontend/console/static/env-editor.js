// Environment variable editor for the deploy and deployment-detail forms.
// Lets people edit variables one row at a time or paste a .env file, then
// serializes them as a JSON list of {name, value} objects into the hidden
// `env_vars` input, so values may contain commas, "=", quotes or newlines.
// If the hidden input already holds such a list, it seeds the rows.
(function () {
  const KEY_PATTERN = /^[-._a-zA-Z][-._a-zA-Z0-9]*$/;

  // Parse .env text into [{ key, value }]. Supports comments, blank lines,
  // `export KEY=...`, single/double quotes and trailing ` # comments`.
  function parseDotenv(text) {
    const vars = [];
    const errors = [];
    text.replace(/\r\n?/g, "\n").split("\n").forEach((raw, index) => {
      let line = raw.trim();
      if (!line || line.startsWith("#")) return;
      if (line.startsWith("export ")) line = line.slice(7).trim();
      const eq = line.indexOf("=");
      if (eq <= 0) {
        errors.push(`Line ${index + 1}: expected KEY=value`);
        return;
      }
      const key = line.slice(0, eq).trim();
      let value = line.slice(eq + 1).trim();
      const quote = value[0];
      if ((quote === '"' || quote === "'") && value.lastIndexOf(quote) > 0) {
        value = value.slice(1, value.lastIndexOf(quote));
        if (quote === '"') {
          // One pass, so an escaped backslash followed by "n" stays literal.
          value = value.replace(/\\(["\\nr])/g, (_, c) => (c === "n" ? "\n" : c === "r" ? "\r" : c));
        }
      } else {
        const hash = value.search(/\s#/);
        if (hash !== -1) value = value.slice(0, hash).trim();
      }
      vars.push({ key, value });
    });
    return { vars, errors };
  }

  function toDotenv(vars) {
    return vars
      .map(({ key, value }) =>
        /[\s#"'\\]/.test(value)
          ? `${key}="${value.replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n").replace(/\r/g, "\\r")}"`
          : `${key}=${value}`
      )
      .join("\n");
  }

  function initialVars(text) {
    if (!text) return [];
    try {
      const list = JSON.parse(text);
      if (!Array.isArray(list)) return [];
      return list
        .filter((item) => item && typeof item.name === "string")
        .map((item) => ({ key: item.name, value: item.value == null ? "" : String(item.value) }));
    } catch {
      return [];
    }
  }

  function init(root) {
    const hidden = root.querySelector("[data-env-output]");
    const rowsEl = root.querySelector("[data-env-rows]");
    const emptyEl = root.querySelector("[data-env-empty]");
    const pasteEl = root.querySelector("[data-env-paste]");
    const errorEl = root.querySelector("[data-env-error]");
    const tabs = root.querySelectorAll("[data-env-mode]");
    // The hidden input may belong to a form elsewhere on the page via form="…".
    const form = hidden.form || root.closest("form");
    let mode = "rows";

    function addRow(key = "", value = "", focus = false) {
      const row = document.createElement("div");
      row.className = "env-row";
      row.innerHTML =
        '<input type="text" class="env-key" placeholder="KEY" autocomplete="off" spellcheck="false" aria-label="Variable name" />' +
        '<input type="text" class="env-value" placeholder="value" autocomplete="off" spellcheck="false" aria-label="Variable value" />' +
        '<button type="button" class="icon-button env-remove" aria-label="Remove variable" title="Remove">×</button>';
      row.querySelector(".env-key").value = key;
      row.querySelector(".env-value").value = value;
      rowsEl.appendChild(row);
      updateEmpty();
      if (focus) row.querySelector(".env-key").focus();
      return row;
    }

    function readRows() {
      return [...rowsEl.querySelectorAll(".env-row")]
        .map((row) => ({
          key: row.querySelector(".env-key").value.trim(),
          value: row.querySelector(".env-value").value,
        }))
        .filter(({ key, value }) => key || value);
    }

    function setRows(vars) {
      rowsEl.replaceChildren();
      vars.forEach(({ key, value }) => addRow(key, value));
      updateEmpty();
    }

    function updateEmpty() {
      emptyEl.classList.toggle("hidden", rowsEl.children.length > 0);
    }

    function currentVars() {
      return mode === "paste" ? parseDotenv(pasteEl.value) : { vars: readRows(), errors: [] };
    }

    function showError(messages) {
      errorEl.replaceChildren(...messages.map((m) => Object.assign(document.createElement("div"), { textContent: m })));
      errorEl.classList.toggle("hidden", messages.length === 0);
    }

    // Single-line inputs drop line breaks, so multi-line values can only be
    // edited in the .env view (where they're written as "\n" in quotes).
    const hasMultiline = (vars) => vars.some(({ value }) => /[\r\n]/.test(value));

    function setMode(next, vars = null) {
      if (next === mode) return;
      if (next === "paste") {
        pasteEl.value = toDotenv(vars || readRows());
      } else {
        const { vars, errors } = parseDotenv(pasteEl.value);
        if (errors.length) {
          showError(errors);
          return;
        }
        if (hasMultiline(vars)) {
          showError(["Multi-line values can only be edited in the .env view."]);
          return;
        }
        setRows(vars);
      }
      showError([]);
      mode = next;
      tabs.forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.envMode === mode)));
      root.querySelector("[data-env-panel='rows']").classList.toggle("hidden", mode !== "rows");
      root.querySelector("[data-env-panel='paste']").classList.toggle("hidden", mode !== "paste");
    }

    function validate(vars, errors) {
      const problems = [...errors];
      const seen = new Map();
      vars.forEach(({ key, value }) => {
        if (!key) problems.push(`A variable with value "${value}" is missing a name.`);
        else if (!KEY_PATTERN.test(key)) problems.push(`"${key}" isn't a valid name (letters, digits, "_", "-" and "." only, not starting with a digit).`);
        seen.set(key, (seen.get(key) || 0) + 1);
      });
      seen.forEach((count, key) => {
        if (key && count > 1) problems.push(`"${key}" is set ${count} times.`);
      });
      return problems;
    }

    tabs.forEach((tab) => tab.addEventListener("click", () => setMode(tab.dataset.envMode)));
    root.querySelector("[data-env-add]").addEventListener("click", () => addRow("", "", true));

    rowsEl.addEventListener("click", (event) => {
      const remove = event.target.closest(".env-remove");
      if (!remove) return;
      remove.closest(".env-row").remove();
      updateEmpty();
    });

    // Enter in a value field adds the next row; pasting a whole .env into a
    // row expands it into rows.
    rowsEl.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || !event.target.matches(".env-key, .env-value")) return;
      event.preventDefault();
      const row = event.target.closest(".env-row");
      if (event.target.matches(".env-key")) row.querySelector(".env-value").focus();
      else if (row === rowsEl.lastElementChild) addRow("", "", true);
      else row.nextElementSibling.querySelector(".env-key").focus();
    });

    rowsEl.addEventListener("paste", (event) => {
      if (!event.target.matches(".env-key")) return;
      const text = event.clipboardData.getData("text");
      if (!text.includes("=")) return;
      const { vars } = parseDotenv(text);
      if (!vars.length) return;
      event.preventDefault();
      const row = event.target.closest(".env-row");
      const [first, ...rest] = vars;
      row.querySelector(".env-key").value = first.key;
      row.querySelector(".env-value").value = first.value;
      let anchor = row;
      rest.forEach(({ key, value }) => {
        const added = addRow(key, value);
        anchor.after(added);
        anchor = added;
      });
    });

    form.addEventListener("submit", (event) => {
      const { vars, errors } = currentVars();
      const problems = validate(vars, errors);
      if (problems.length) {
        event.preventDefault();
        showError(problems);
        errorEl.scrollIntoView({ block: "center", behavior: "smooth" });
        return;
      }
      showError([]);
      hidden.value = JSON.stringify(vars.map(({ key, value }) => ({ name: key, value })));
    });

    const initial = initialVars(hidden.value);
    if (hasMultiline(initial)) setMode("paste", initial);
    else setRows(initial);
  }

  document.querySelectorAll("[data-env-editor]").forEach(init);
})();
