// A text field for unit files with line numbers, colours and suggestions. The text is in a
// real textarea with transparent letters; the coloured copy is right behind it.
function createUnitEditor(root, { hint, onInput, onSave }) {
  const { element } = Services;
  const textarea = root.querySelector(".unit-text");
  const copy = root.querySelector(".unit-highlight");
  const gutter = root.querySelector(".unit-gutter");
  let problems = new Map(); // line number -> what's wrong with it

  function render() {
    const lines = UnitFile.highlight(textarea.value);
    copy.replaceChildren(...lines.map((tokens, index) => {
      const line = element("div", { className: problems.has(index + 1) ? "unit-line has-problem" : "unit-line" });
      line.append(...tokens.map(({ kind, text }) => element("span", { className: kind && `unit-${kind}`, textContent: text })));
      if (!tokens.length) line.append("\n");
      return line;
    }));
    gutter.replaceChildren(...lines.map((_, index) => element("div", {
      className: problems.has(index + 1) ? "has-problem" : "",
      textContent: index + 1,
      title: problems.get(index + 1) || "",
    })));
  }

  // --- where the cursor is, and what the setting there does ---

  function cursor() {
    const { value, selectionStart: at } = textarea;
    const start = value.lastIndexOf("\n", at - 1) + 1;
    const end = value.indexOf("\n", at) < 0 ? value.length : value.indexOf("\n", at);
    const above = value.slice(0, start);
    return {
      line: value.slice(start, end),
      before: value.slice(start, at),
      after: value.slice(at, end),
      number: above.split("\n").length,
      section: [...above.matchAll(/^\s*\[(.*)\]\s*$/gm)].at(-1)?.[1] || "",
      continued: /\\\s*\n$/.test(above),
    };
  }

  const setting = (section, key) => UnitFile.SETTINGS[section]?.find(([name]) => name === key);

  function showHint() {
    const { line, number, section, continued } = cursor();
    const key = !continued && line.includes("=") ? line.split("=")[0].trim() : "";
    const problem = problems.get(number);
    const known = setting(section, key);
    hint.replaceChildren();
    if (problem) hint.append(element("span", { className: "unit-hint-problem", textContent: problem }));
    else if (known) hint.append(element("code", { textContent: key }), ` ${known[1]}.`);
    else hint.textContent = "Suggestions appear as you type. Ctrl+Space shows them all.";
  }

  // --- suggestions ---

  const popup = element("div", { className: "var-popup unit-popup", hidden: true });
  const options = element("div", { className: "var-popup-list", id: "unit-suggestions" });
  options.setAttribute("role", "listbox");
  options.setAttribute("aria-label", "Suggestions");
  popup.append(options);
  document.body.append(popup);
  textarea.setAttribute("role", "combobox");
  textarea.setAttribute("aria-multiline", "true");
  textarea.setAttribute("aria-autocomplete", "list");
  textarea.setAttribute("aria-controls", options.id);
  textarea.setAttribute("aria-expanded", "false");

  let suggestions = []; // { text, detail, replaces: letters before the cursor, more }
  let selected = 0;

  function matching(entries, typed) {
    const wanted = typed.toLowerCase();
    return entries
      .map((entry) => ({ entry, at: entry[0].toLowerCase().indexOf(wanted) }))
      .filter(({ at }) => at >= 0)
      .sort((a, b) => (a.at > 0) - (b.at > 0))
      .map(({ entry }) => entry);
  }

  function suggest(asked) {
    const { before, after, section, continued } = cursor();
    if (textarea.selectionStart !== textarea.selectionEnd || continued || after.trim() || /^\s*[#;]/.test(before)) return [];
    if (/^\s*\[/.test(before)) {
      const typed = before.trim().slice(1);
      if (typed.includes("]")) return [];
      return matching(Object.keys(UnitFile.SETTINGS).map((name) => [name]), typed)
        .map(([name]) => ({ text: `${name}]`, detail: "", replaces: typed.length }));
    }
    if (!before.includes("=")) {
      const typed = before.trimStart();
      if ((!typed && !asked) || /\s/.test(typed)) return [];
      return matching(UnitFile.SETTINGS[section] || [], typed)
        .map(([name, detail, values]) => ({ text: `${name}=`, detail, replaces: typed.length, more: Boolean(values) }));
    }
    const values = setting(section, before.split("=")[0].trim())?.[2] || [];
    const typed = /[^\s=]*$/.exec(before.slice(before.indexOf("=") + 1))[0];
    return matching(values.map((value) => [value]), typed)
      .filter(([value]) => value !== typed)
      .map(([value]) => ({ text: value, detail: "", replaces: typed.length }));
  }

  function close() {
    suggestions = [];
    popup.hidden = true;
    textarea.setAttribute("aria-expanded", "false");
    textarea.removeAttribute("aria-activedescendant");
  }

  function select(index) {
    selected = (index + suggestions.length) % suggestions.length;
    [...options.children].forEach((option, i) => option.setAttribute("aria-selected", String(i === selected)));
    options.children[selected].scrollIntoView({ block: "nearest" });
    textarea.setAttribute("aria-activedescendant", `unit-suggestion-${selected}`);
  }

  const ruler = document.createElement("canvas").getContext("2d");

  function place() {
    const { before, number } = cursor();
    const style = getComputedStyle(textarea);
    ruler.font = style.font;
    const box = textarea.getBoundingClientRect();
    const start = before.slice(0, before.length - suggestions[0].replaces).replaceAll("\t", " ".repeat(8));
    const left = box.left + parseFloat(style.paddingLeft) + ruler.measureText(start).width;
    const lineHeight = parseFloat(style.lineHeight);
    const top = box.top + parseFloat(style.paddingTop) + (number - 1) * lineHeight;
    popup.style.left = `${Math.max(8, Math.min(left - 13, innerWidth - popup.offsetWidth - 8))}px`;
    const below = top + lineHeight + 4;
    popup.style.top = `${below + popup.offsetHeight > innerHeight - 8 ? Math.max(8, top - popup.offsetHeight - 4) : below}px`;
  }

  function open(asked = false) {
    suggestions = textarea.readOnly ? [] : suggest(asked);
    if (!suggestions.length) return close();
    options.replaceChildren(...suggestions.map(({ text, detail }, index) => {
      const option = element("div", { className: "var-option", id: `unit-suggestion-${index}` },
        element("span", { className: "var-option-name", textContent: text.replace(/[=\]]$/, "") }));
      if (detail) option.append(element("small", { textContent: detail }));
      option.setAttribute("role", "option");
      option.addEventListener("mousedown", (event) => {
        event.preventDefault(); // keeps the cursor in the text
        accept(index);
      });
      return option;
    }));
    popup.hidden = false;
    textarea.setAttribute("aria-expanded", "true");
    select(0);
    place();
  }

  function accept(index) {
    const { text, replaces, more } = suggestions[index];
    close();
    textarea.focus();
    textarea.setSelectionRange(textarea.selectionStart - replaces, textarea.selectionStart);
    // unlike setting the value, this can be undone with the keyboard
    if (!document.execCommand("insertText", false, text)) {
      textarea.setRangeText(text, textarea.selectionStart, textarea.selectionEnd, "end");
      textarea.dispatchEvent(new Event("input"));
    }
    if (more) open();
    else close();
  }

  // --- events ---

  textarea.addEventListener("input", (event) => {
    problems = new Map(); // they're about the file as it was saved
    render();
    showHint();
    onInput(textarea.value);
    if (event.inputType === "insertText" || (event.inputType?.startsWith("delete") && suggestions.length)) open();
    else close();
  });
  textarea.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      close();
      onSave();
    } else if (event.ctrlKey && event.code === "Space") {
      event.preventDefault();
      open(true);
    } else if (suggestions.length && !event.isComposing) {
      const keys = {
        ArrowDown: () => select(selected + 1),
        ArrowUp: () => select(selected - 1),
        Enter: () => accept(selected),
        Tab: () => accept(selected),
        Escape: close,
      };
      if (!keys[event.key] || event.shiftKey) return;
      event.preventDefault();
      keys[event.key]();
    }
  });
  textarea.addEventListener("blur", close);
  textarea.addEventListener("click", close);
  document.addEventListener("selectionchange", () => { if (document.activeElement === textarea) showHint(); });
  addEventListener("scroll", (event) => { if (!popup.contains(event.target)) close(); }, true);
  addEventListener("resize", close);

  render();
  showHint();
  return {
    get value() { return textarea.value; },
    set value(text) {
      if (text === textarea.value) return;
      textarea.value = text;
      problems = new Map();
      render();
      showHint();
    },
    set readOnly(value) {
      textarea.readOnly = value;
      close();
    },
    focus() { textarea.focus(); },
    goTo(line) {
      const at = textarea.value.split("\n").slice(0, line - 1).join("\n").length + (line > 1 ? 1 : 0);
      const end = textarea.value.indexOf("\n", at);
      textarea.focus({ preventScroll: true });
      textarea.setSelectionRange(at, end < 0 ? textarea.value.length : end);
      gutter.children[line - 1].scrollIntoView({ block: "nearest" });
    },
    // problems: what systemd said, some of it as "Line 3: …"
    showProblems(messages) {
      problems = new Map();
      for (const message of messages) {
        const [, line, text] = /^Line (\d+): *(.*)$/.exec(message) || [];
        if (line) problems.set(Number(line), problems.has(Number(line)) ? `${problems.get(Number(line))} ${text}` : text);
      }
      render();
      showHint();
    },
  };
}
