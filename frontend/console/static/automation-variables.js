// Typed help for automation variables: what a path such as event.status is, what can
// come next, and a suggestion list that follows the caret while one is being typed.
// The types come from console/automation_variables.py.
(function () {
  "use strict";

  const PATH = /^[A-Za-z0-9_./-]+$/;
  const PATH_CHARS = /^[A-Za-z0-9_./-]*/;
  const SCALARS = { text: "text", number: "number", boolean: "true/false", any: "any JSON" };
  // fields that hold only the name of the object they sit on: event.deployment is text,
  // and the deployment's status is event.status
  const NAME_FIELDS = ["deployment", "machine", "vm"];

  function make(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children.filter((c) => c !== null && c !== undefined && c !== ""));
    return node;
  }

  function distance(a, b) {
    let row = Array.from({ length: b.length + 1 }, (_, i) => i);
    for (let i = 1; i <= a.length; i++) {
      const next = [i];
      for (let j = 1; j <= b.length; j++) {
        next[j] = Math.min(next[j - 1] + 1, row[j] + 1, row[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      }
      row = next;
    }
    return row[b.length];
  }

  window.createAutomationVariables = function (options, getTrigger) {
    const schema = options.variables;
    const root = { path: "", type: "root" };

    // --- types ------------------------------------------------------------------

    const isMap = (node) => node.type.startsWith("map:");
    const isLeaf = (node) => node.type in SCALARS;

    function typeLabel(node) {
      if (isLeaf(node)) return SCALARS[node.type];
      if (isMap(node)) return `${node.type.split(":").pop()} list`;
      if (node.type === "Event") {
        const kind = { deployment: "Deployment ", machine: "Machine ", vm: "VM " }[getTrigger().type.split(".")[0]] || "";
        return `${kind}event`.replace(/^e/, "E");
      }
      return node.type;
    }

    function fieldsOf(node) {
      if (node.type === "root") return schema.roots;
      if (node.type === "Event") return schema.events[getTrigger().type] || {};
      return schema.types[node.type] || {};
    }

    function child(node, name, field) {
      return Object.assign({}, field, { name, path: node.path ? `${node.path}.${name}` : name, parent: node });
    }

    // some event fields are only there for some of the trigger's events
    function available(field) {
      const event = getTrigger().event;
      return !field.events || !event || field.events.includes(event);
    }

    function mapNames(node) {
      const [base, namespace] = node.path.split(".");
      let names = [];
      if (base === "deployments") {
        names = namespace === undefined
          ? options.deployments.map((d) => d.namespace)
          : options.deployments.filter((d) => d.namespace === namespace).map((d) => d.name);
      } else if (namespace === undefined) names = options.machines; // vms are by machine first
      // a path is split at its dots, so a name with one cannot be reached
      return [...new Set(names)].filter((n) => PATH.test(n) && !n.includes("."));
    }

    function childrenOf(node) {
      if (isMap(node)) return mapNames(node).map((name) => child(node, name, { type: node.type.slice(4) }));
      return Object.entries(fieldsOf(node)).filter(([, f]) => available(f)).map(([name, f]) => child(node, name, f));
    }

    // {node} for a path that exists, or {error, fix} saying what is wrong with it.
    function lookup(path) {
      if (!path) return { node: root };
      const parts = path.split(".");
      if (parts[parts.length - 1] === "") return { error: "Choose what comes after the dot", unfinished: true };
      let node = root;
      for (let i = 0; i < parts.length; i++) {
        const name = parts[i];
        if (node.type === "any") node = child(node, name, { type: "any", doc: "Whatever the sender put there" });
        else if (isMap(node)) {
          node = child(node, name, {
            type: node.type.slice(4), unlisted: !mapNames(node).includes(name) && !(node.path.startsWith("vms.")),
          });
        } else if (isLeaf(node)) {
          const owner = node.parent;
          const rest = parts.slice(i).join(".");
          if (NAME_FIELDS.includes(node.name)) {
            const direct = lookup(`${owner.path}.${rest}`);
            return {
              error: `${node.path} is only the ${node.name}'s name (text); its details are on ${owner.path}`,
              fix: direct.node ? direct.node.path : direct.fix,
            };
          }
          return { error: `${node.path} is ${SCALARS[node.type]}, so it has no .${rest}` };
        } else {
          const field = fieldsOf(node)[name];
          if (!field && node === root && name === "machines_info") { // the name before version 2
            node = child(node, name, schema.roots.machines);
            continue;
          }
          if (!field) {
            const near = childrenOf(node)
              .map((c) => [distance(name.toLowerCase(), c.name), c])
              .filter(([d, c]) => d <= Math.max(1, Math.floor(c.name.length / 3)))
              .sort((a, b) => a[0] - b[0])[0];
            const fixed = near && [near[1].path, ...parts.slice(i + 1)].join(".");
            return {
              error: node === root ? `There is no variable called ${name}` 
                : node.type === "Event" ? `This trigger's event has no ${name}` : `${node.path} (${typeLabel(node)}) has no ${name}`,
              fix: fixed && lookup(fixed).node ? fixed : undefined,
            };
          }
          const next = child(node, name, field);
          if (!available(field)) return { error: `${next.path} is only there when the event is ${field.events.join(" or ")}` };
          node = next;
        }
      }
      return { node };
    }

    // What to offer for a partly typed path: {items, title, note}.
    function suggest(partial) {
      const dot = partial.lastIndexOf(".");
      const base = dot < 0 ? "" : partial.slice(0, dot);
      const word = partial.slice(dot + 1).toLowerCase();
      let { node } = lookup(base);
      if (!node) return { items: [] };
      let note = "";
      let named = null; // a name whose object's fields are wanted
      if (isLeaf(node) && NAME_FIELDS.includes(node.name)) {
        named = node.name;
        note = `${node.path} is only the ${node.name}'s name (text). Its details are on ${node.parent.path}:`;
        node = node.parent;
      }
      let items = childrenOf(node);
      if (named) {
        const own = schema.types[{ deployment: "Deployment", machine: "Machine", vm: "VM" }[named]];
        items = items.filter((item) => item.name !== named).sort((a, b) => (b.name in own) - (a.name in own));
      }
      if (node === root) {
        // typing "status" finds event.status too
        const event = child(root, "event", schema.roots.event);
        items = items.concat(childrenOf(event));
      }
      const rank = (item) => (item.name.toLowerCase().startsWith(word) ? 0 : item.name.toLowerCase().includes(word) ? 1
        : word.length > 2 && (item.doc || "").toLowerCase().includes(word) ? 2 : 3);
      items = items.map((item) => [rank(item), item]).filter(([r]) => r < 3).sort((a, b) => a[0] - b[0]).map(([, item]) => item);
      if (!items.length && isMap(node) && !word) {
        note = node.path.startsWith("vms.") ? "Type the VM's name, then a dot." : "None are known yet. Type the name, then a dot.";
      }
      if (node.type === "any") note = "This depends on what the sender puts in the body. Type the key's name.";
      return { items, note, title: node === root ? "Variables" : node.path, type: node === root ? "" : typeLabel(node) };
    }

    // --- the line under a field ---------------------------------------------------

    function details(node) {
      const parts = [];
      if (node.doc) parts.push(node.doc);
      if (node.unit) parts.push(`in ${node.unit}`);
      if (node.values && node.values.length > 1) {
        parts.push(`one of ${node.values.map(([v, label]) => (typeof v === "number" ? `${v} (${label})` : v)).join(", ")}`);
      }
      if (node.nullable) parts.push("can be empty");
      if (node.events && !getTrigger().event) parts.push(`only there when the event is ${node.events.join(" or ")}`);
      if (node.note) parts.push(node.note);
      if (node.unlisted) parts.push("the console does not know this name");
      if (node.type === "any") parts.push("add .key to read one value from it");
      return parts.join(" · ");
    }

    const badge = (node) => make("span", "var-type", typeLabel(node));

    function describe(node) {
      return [make("code", "", node.path), badge(node), make("span", "", [details(node), isLeaf(node) ? "" : "add a dot to choose from it"].filter(Boolean).join(" · "))];
    }

    // --- the suggestion list --------------------------------------------------------

    const popup = make("div", "var-popup hidden");
    const popupHead = make("div", "var-popup-head");
    const popupList = make("div", "var-popup-list");
    popupList.id = "variable-popup-list";
    popupList.setAttribute("role", "listbox");
    popupList.setAttribute("aria-label", "Variables");
    popup.append(popupHead, popupList, make("div", "var-popup-foot", "↑ ↓ to move · Enter or Tab to insert · Esc to close"));
    popup.addEventListener("mousedown", (e) => e.preventDefault()); // keep the field focused
    document.body.append(popup);
    let owner = null; // the helper whose field the list is open for

    window.addEventListener("scroll", (e) => { if (owner && !popup.contains(e.target)) owner.place(); }, true);
    window.addEventListener("resize", () => { if (owner) owner.place(); });

    // Where a character of a field is on screen, measured with a hidden copy of the field.
    function caretPoint(input, index) {
      const style = getComputedStyle(input);
      const box = input.getBoundingClientRect();
      const mirror = make("div");
      for (const name of ["fontFamily", "fontSize", "fontWeight", "letterSpacing", "lineHeight", "textTransform", "wordSpacing", "tabSize",
        "paddingTop", "paddingRight", "paddingBottom", "paddingLeft", "borderTopWidth", "borderLeftWidth"]) mirror.style[name] = style[name];
      const multiline = input.tagName === "TEXTAREA";
      Object.assign(mirror.style, {
        position: "fixed", top: "0", left: "0", visibility: "hidden", boxSizing: "border-box", borderStyle: "solid",
        borderRightWidth: "0", borderBottomWidth: "0",
        width: multiline ? `${input.clientWidth + parseFloat(style.borderLeftWidth)}px` : "max-content",
        whiteSpace: multiline ? "pre-wrap" : "pre", overflowWrap: "break-word",
      });
      const mark = make("span", "", "\u200b");
      mirror.append(input.value.slice(0, index), mark);
      document.body.append(mirror);
      const at = mark.getBoundingClientRect();
      mirror.remove();
      const middle = multiline ? 0 : (box.height - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom) - at.height) / 2;
      const top = box.top + at.top - input.scrollTop + middle;
      return {
        left: Math.min(box.left + at.left - input.scrollLeft, box.right),
        top: Math.max(box.top, Math.min(top, box.bottom - at.height)),
        height: at.height,
      };
    }

    // --- attaching to a field ---------------------------------------------------------

    let helpers = [];

    // mode "template": variables are written {{ path }} inside other text.
    // mode "path": the whole field is one path; onpath hears about every change.
    function attach(input, mode, onpath) {
      const info = make("small", "var-info");
      info.setAttribute("aria-live", "polite");
      input.setAttribute("autocomplete", "off");
      input.setAttribute("aria-autocomplete", "list");
      if (mode === "path") {
        input.setAttribute("role", "combobox");
        input.setAttribute("aria-expanded", "false");
        input.setAttribute("spellcheck", "false");
        input.setAttribute("autocapitalize", "off");
      }
      let items = [];
      let active = -1;
      let quiet = false; // an accepted suggestion is being written

      // The variable the caret is in: where its path starts and ends, and what is typed so far.
      function current() {
        const caret = input.selectionStart;
        const value = input.value;
        if (mode === "path") return { start: 0, end: value.length, typed: value.slice(0, caret).trim(), path: value.trim(), closed: true };
        const open = value.lastIndexOf("{{", caret - 2);
        if (caret < 2 || open < 0) return null;
        const inner = value.slice(open + 2, caret);
        const match = /^\s*([A-Za-z0-9_./-]*)$/.exec(inner);
        if (!match) return null;
        const end = caret + PATH_CHARS.exec(value.slice(caret))[0].length;
        return {
          start: open + 2, end, typed: match[1], path: match[1] + value.slice(caret, end),
          closed: /^\s*\}\}/.test(value.slice(end)),
        };
      }

      function write(start, end, text) {
        input.focus();
        input.setSelectionRange(start, end);
        // execCommand keeps the browser's undo history; setRangeText does not
        if (!document.execCommand("insertText", false, text)) {
          input.setRangeText(text, start, end, "end");
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }

      function accept(item) {
        const at = current();
        if (!at) return close();
        const leaf = isLeaf(item);
        quiet = true;
        if (mode === "path") write(at.start, at.end, item.path + (leaf ? "" : "."));
        else {
          write(at.start, at.end, ` ${item.path}${leaf ? (at.closed ? "" : " }}") : "."}`);
          if (leaf && at.closed) {
            const after = input.value.indexOf("}}", input.selectionStart) + 2;
            input.setSelectionRange(after, after);
          }
        }
        quiet = false;
        if (leaf) close(); else open(true);
        renderInfo();
      }

      function place() {
        const at = current();
        if (!at) return close();
        const point = mode === "path" ? input.getBoundingClientRect() : caretPoint(input, at.start);
        const width = popup.offsetWidth;
        const height = popup.offsetHeight;
        const below = point.top + point.height + 6;
        const fits = below + height <= window.innerHeight - 8 || point.top - height - 6 < 8;
        popup.style.left = `${Math.max(8, Math.min(point.left, window.innerWidth - width - 8))}px`;
        popup.style.top = `${fits ? below : point.top - height - 6}px`;
      }

      function setActive(index) {
        active = index;
        [...popupList.children].forEach((row, i) => {
          row.setAttribute("aria-selected", String(i === active));
          if (i === active) row.scrollIntoView({ block: "nearest" });
        });
        if (active >= 0) input.setAttribute("aria-activedescendant", popupList.children[active].id);
        else input.removeAttribute("aria-activedescendant");
        renderInfo();
      }

      // typing chooses the first suggestion; merely focusing the field chooses none, so
      // Tab still moves on to the next one
      function open(typing) {
        const at = current();
        const found = at && suggest(at.typed);
        if (!found || (!found.items.length && !found.note)) return close();
        items = found.items;
        owner = self;
        popupHead.replaceChildren(make("strong", "", found.title || ""), found.type ? make("span", "var-type", found.type) : "",
          found.note ? make("p", "", found.note) : "");
        popupList.replaceChildren(...items.map((item, i) => {
          const row = make("div", "var-option",
            make("span", "var-option-name", at.typed.includes(".") ? item.name : item.path), badge(item), make("small", "", details(item)));
          row.id = `variable-option-${i}`;
          row.setAttribute("role", "option");
          row.addEventListener("click", () => accept(item));
          return row;
        }));
        popupList.scrollTop = 0;
        popup.classList.remove("hidden");
        input.setAttribute("aria-controls", popupList.id);
        if (mode === "path") input.setAttribute("aria-expanded", "true");
        setActive(typing && items.length ? 0 : -1);
        place();
      }

      function close() {
        if (owner !== self) return;
        owner = null;
        popup.classList.add("hidden");
        input.removeAttribute("aria-activedescendant");
        input.removeAttribute("aria-controls");
        if (mode === "path") input.setAttribute("aria-expanded", "false");
      }

      function problem(result, start, end) {
        const nodes = [make("span", "var-problem", `${result.error}.`)];
        if (result.fix) {
          const fix = make("button", "link-button", `Use ${result.fix}`);
          fix.type = "button";
          fix.addEventListener("click", () => {
            quiet = true;
            write(start, end, mode === "path" ? result.fix : ` ${result.fix} `);
            quiet = false;
            close();
            renderInfo();
          });
          nodes.push(fix);
        }
        return nodes;
      }

      function renderInfo() {
        const focused = document.activeElement === input;
        if (owner === self && active >= 0) return info.replaceChildren(...describe(items[active]));
        if (mode === "path") {
          const path = input.value.trim();
          const result = lookup(path);
          if (!path) info.replaceChildren("Choose a variable, or type part of its name.");
          else if (result.node) info.replaceChildren(...describe(result.node));
          else info.replaceChildren(...problem(result, 0, input.value.length));
          return;
        }
        const at = focused ? current() : null;
        if (at && at.path) {
          const { node } = lookup(at.path);
          if (node) return info.replaceChildren(...describe(node));
        }
        const used = new Map();
        const pattern = /\{\{([\s\S]*?)\}\}/g;
        let match;
        while ((match = pattern.exec(input.value))) {
          const path = match[1].trim();
          const start = match.index + 2;
          const result = PATH.test(path) ? lookup(path) : { error: path ? `“${path}” is not a variable, so it is sent as written` : "{{ }} is empty" };
          if (!result.node) return info.replaceChildren(...problem(result, start, start + match[1].length));
          used.set(path, result.node);
        }
        if (!at && input.value.replace(pattern, "").includes("{{")) {
          return info.replaceChildren(make("span", "var-problem", "A {{ is not closed with }}, so it is sent as written."));
        }
        if (used.size) info.replaceChildren(...[...used.values()].map((node) => make("span", "var-used", make("code", "", node.path), badge(node))));
        else info.replaceChildren("Type {{ to insert a variable.");
      }

      function changed() {
        renderInfo();
        if (onpath) onpath(lookup(input.value.trim()).node);
      }

      const self = { input, place, changed };
      helpers.push(self);

      input.addEventListener("input", () => { if (!quiet) open(true); changed(); });
      input.addEventListener("focus", () => { if (mode === "path" && !quiet) open(false); renderInfo(); });
      input.addEventListener("click", () => { if (mode === "path" && owner !== self) open(false); else if (mode === "template") close(); renderInfo(); });
      input.addEventListener("blur", () => { close(); renderInfo(); });
      input.addEventListener("keyup", (e) => {
        if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) { if (owner === self) open(true); renderInfo(); }
      });
      input.addEventListener("keydown", (e) => {
        if (e.isComposing) return;
        if (e.key === " " && e.ctrlKey) { e.preventDefault(); open(true); return; }
        if (owner !== self) {
          if (mode === "path" && e.key === "ArrowDown") { e.preventDefault(); open(true); }
          return;
        }
        if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); renderInfo(); }
        else if (items.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
          e.preventDefault();
          const step = e.key === "ArrowDown" ? 1 : -1;
          setActive(active < 0 ? (step > 0 ? 0 : items.length - 1) : (active + step + items.length) % items.length);
        } else if (active >= 0 && !e.shiftKey && (e.key === "Enter" || e.key === "Tab")) {
          e.preventDefault();
          accept(items[active]);
        }
      });

      function insert() {
        const at = document.activeElement === input ? current() : null;
        input.focus();
        if (!at) {
          quiet = true;
          write(input.selectionStart, input.selectionEnd, "{{ ");
          quiet = false;
        }
        open(true);
      }

      renderInfo();
      return { info, insert };
    }

    // the trigger changed, so event.* may be something else now
    function refresh() {
      helpers = helpers.filter((h) => h.input.isConnected);
      helpers.forEach((h) => h.changed());
    }

    return { lookup, suggest, attach, refresh, typeLabel, isLeaf };
  };
})();
