// Automation builder: renders the trigger, conditions, actions and limits of an
// automation from its JSON definition, and posts the edited definition back as one
// JSON field. The server (console/automation_schema.py) validates everything.
(function () {
  "use strict";

  const definition = JSON.parse(document.getElementById("automation-definition").textContent);
  const options = JSON.parse(document.getElementById("automation-options").textContent);

  const state = {
    name: definition.name || "",
    description: definition.description || "",
    trigger: Object.assign({ type: "deployment.status" }, definition.trigger || {}),
    conditions: {
      match: (definition.conditions && definition.conditions.match) || "all",
      items: ((definition.conditions && definition.conditions.items) || []).map((c) => Object.assign({}, c)),
    },
    actions: (definition.actions || []).map((a) => Object.assign({}, a)),
    cooldown_seconds: definition.cooldown_seconds || 0,
  };

  const variables = window.createAutomationVariables(options, () => state.trigger);

  // --- small DOM helpers ------------------------------------------------------

  let uid = 0;
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (key === "value") node.value = value;
      else if (key === "checked") node.checked = !!value;
      else node.setAttribute(key, value === true ? "" : value);
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function selectOf(items, value, onchange, attrs) {
    const select = el("select", Object.assign({ onchange: (e) => onchange(e.target.value) }, attrs || {}));
    for (const item of items) {
      if (item.group) {
        const group = el("optgroup", { label: item.group });
        for (const o of item.options) group.append(el("option", { value: o.value }, o.label));
        select.append(group);
      } else {
        const [v, label] = Array.isArray(item) ? item : [item.value ?? item, item.label ?? item];
        select.append(el("option", { value: v }, label));
      }
    }
    select.value = value ?? "";
    return select;
  }

  function field(label, control, opts) {
    const id = control.id || `f${++uid}`;
    const isGroup = control.tagName === "DIV";
    if (!control.id && !isGroup) control.id = id;
    if (isGroup) {
      // name the group's inputs after the field so screen readers say what they are
      control.setAttribute("role", "group");
      control.setAttribute("aria-label", label);
    }
    return el(
      "div",
      { class: "form-group" + (opts && opts.wide ? " builder-wide" : "") },
      el(isGroup ? "span" : "label", { for: isGroup ? null : id, class: isGroup ? "builder-label" : null }, label),
      control,
      opts && opts.help ? el("small", {}, opts.help) : null,
    );
  }

  // A text that can hold {{ variables }}, with typed suggestions.
  function templateField(label, control, opts) {
    const group = field(label, control, opts);
    const { info, insert } = variables.attach(control, "template");
    const heading = el("div", { class: "var-label" });
    group.firstChild.replaceWith(heading);
    heading.append(el("label", { for: control.id }, label),
      el("button", { type: "button", class: "link-button", onmousedown: (e) => e.preventDefault(), onclick: insert }, "Insert variable"));
    group.append(info);
    return group;
  }

  // --- value controls ------------------------------------------------------------

  const UNITS = [[1, "seconds"], [60, "minutes"], [3600, "hours"], [86400, "days"]];

  function durationControl(seconds, onchange, min) {
    seconds = Number(seconds) || 0;
    let unit = 1;
    for (const [size] of UNITS) if (seconds && seconds % size === 0) unit = size;
    const number = el("input", { type: "number", min: 0, step: "any", value: seconds ? seconds / unit : 0, "aria-label": "Amount" });
    const units = selectOf(UNITS.map(([v, l]) => [String(v), l]), String(unit), () => update(), { class: "builder-unit", "aria-label": "Unit" });
    function update() {
      const value = Number(number.value) * Number(units.value);
      onchange(Number.isFinite(value) ? value : 0);
    }
    number.addEventListener("input", update);
    if (min) number.min = min;
    return el("div", { class: "builder-inline" }, number, units);
  }

  function deploymentControl(obj, anyLabel) {
    const value = obj.deployment ? `${obj.namespace || "default"}/${obj.deployment}` : obj.namespace ? `${obj.namespace}/` : "";
    return el("input", {
      type: "text", list: "deployment-suggestions", value, placeholder: anyLabel,
      oninput: (e) => {
        const text = e.target.value.trim();
        if (!text) { obj.namespace = ""; obj.deployment = ""; return; }
        const [ns, name] = text.includes("/") ? text.split("/", 2) : ["default", text];
        obj.namespace = ns.trim();
        obj.deployment = (name || "").trim();
      },
    });
  }

  function textControl(obj, key, attrs) {
    return el("input", Object.assign({ type: "text", value: obj[key] ?? "", oninput: (e) => { obj[key] = e.target.value; } }, attrs || {}));
  }

  function numberControl(obj, key, attrs) {
    return el("input", Object.assign({
      type: "number", step: "any", value: obj[key] ?? "",
      oninput: (e) => { obj[key] = e.target.value === "" ? "" : Number(e.target.value); },
    }, attrs || {}));
  }

  function textareaControl(obj, key, attrs) {
    return el("textarea", Object.assign({ rows: 3, oninput: (e) => { obj[key] = e.target.value; } }, attrs || {}), obj[key] ?? "");
  }

  function checksControl(obj, key, choices) {
    const chosen = new Set(obj[key] || []);
    return el("div", { class: "builder-checks" }, choices.map((choice) =>
      el("label", {},
        el("input", {
          type: "checkbox", checked: chosen.has(choice), value: choice,
          onchange: (e) => {
            if (e.target.checked) chosen.add(choice); else chosen.delete(choice);
            obj[key] = choices.filter((c) => chosen.has(c));
          },
        }),
        choice)));
  }

  function checkboxControl(obj, key, label) {
    return el("label", { class: "checkbox-row" },
      el("input", { type: "checkbox", checked: !!obj[key], onchange: (e) => { obj[key] = e.target.checked; } }), label);
  }

  let timezones = ["UTC"];
  try { timezones = Intl.supportedValuesOf("timeZone"); if (!timezones.includes("UTC")) timezones.unshift("UTC"); } catch (e) { /* old browser */ }
  const browserZone = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (e) { return "UTC"; } })();

  function timezoneControl(obj, key) {
    if (!obj[key]) obj[key] = browserZone;
    return selectOf(timezones, obj[key], (v) => { obj[key] = v; });
  }

  function datetimeControl(obj, key) {
    const toLocal = (unix) => {
      const d = new Date(unix * 1000);
      const pad = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    };
    return el("input", {
      type: "datetime-local", value: obj[key] ? toLocal(obj[key]) : "",
      oninput: (e) => { obj[key] = e.target.value ? Math.floor(new Date(e.target.value).getTime() / 1000) : ""; },
    });
  }

  function automationControl(obj, key) {
    const items = [["", "Choose an automation…"]].concat(options.automations.map((a) => [a.id, a.name]));
    return selectOf(items, obj[key] || "", (v) => { obj[key] = v; });
  }

  // --- triggers ---------------------------------------------------------------

  const EVENT_LABELS = {
    "": "Any of these", failing: "Starts failing", healthy: "Recovers",
    restarted: "A pod restarts", oom_killed: "A pod is OOM-killed", crash_loop: "A pod starts crash-looping",
    started: "Starts (the image changed)", completed: "Completes", failed: "Fails (deadline exceeded)",
    created: "Is created", deleted: "Is deleted", offline: "Goes offline", online: "Comes back online",
  };

  function eventControl(t) {
    const choices = options.trigger_events[t.type];
    if (t.event === undefined || !choices.includes(t.event)) t.event = choices[0];
    return selectOf(choices.map((c) => [c, EVENT_LABELS[c] || c]), t.event, (v) => { t.event = v; variables.refresh(); });
  }

  function thresholdFields(t, metrics, unitHelp) {
    if (!t.metric) t.metric = metrics[0].value;
    if (!t.op) t.op = "above";
    if (t.threshold === undefined) t.threshold = 80;
    return [
      field("Metric", selectOf(metrics, t.metric, (v) => { t.metric = v; })),
      field("Is", el("div", { class: "builder-inline" },
        selectOf([["above", "above"], ["below", "below"]], t.op, (v) => { t.op = v; }, { class: "builder-unit" }),
        numberControl(t, "threshold", { "aria-label": "Threshold" })), { help: unitHelp }),
      field("For at least", durationControl(t.for_seconds, (v) => { t.for_seconds = v; }), { help: "0 fires on the first reading. Readings are taken every 20–30 seconds." }),
      el("div", { class: "form-group" }, checkboxControl(t, "repeat", "Keep firing while it stays there"),
        el("small", {}, "Otherwise it fires once per crossing. Pair with a cooldown.")),
    ];
  }

  const TRIGGER_FIELDS = {
    "schedule.once": (t) => [field("Run at", datetimeControl(t, "at"), { help: `Your time zone (${browserZone}).` })],
    "schedule.interval": (t) => {
      if (!t.every) t.every = 300;
      return [field("Every", durationControl(t.every, (v) => { t.every = v; }, 1), { help: "At least 10 seconds." })];
    },
    "schedule.cron": (t) => [
      field("Cron expression", textControl(t, "cron", { placeholder: "0 22 * * 1-5" }), { help: "minute hour day month weekday — 0 22 * * 1-5 is 22:00 on weekdays. @hourly and @daily work too." }),
      field("Time zone", timezoneControl(t, "timezone")),
    ],
    "deployment.status": (t) => [
      field("Deployment", deploymentControl(t, "Any deployment"), { wide: true }),
      field("Changes from", checksControl(t, "from", options.deployment_statuses), { help: "None ticked means any status." }),
      field("To", checksControl(t, "to", options.deployment_statuses), { help: "None ticked means any status." }),
    ],
    "deployment.metric": (t) => [
      field("Deployment", deploymentControl(t, "Any deployment"), { wide: true }),
      ...thresholdFields(t, options.deployment_metrics, "Percentages are of the total over all pods."),
    ],
    "deployment.health": (t) => [
      field("Deployment", deploymentControl(t, "Any deployment with a health check"), { wide: true }),
      field("Its health check", eventControl(t)),
      field("For at least", durationControl(t.for_seconds, (v) => { t.for_seconds = v; })),
    ],
    "deployment.pods": (t) => [field("Deployment", deploymentControl(t, "Any deployment")), field("When", eventControl(t))],
    "deployment.rollout": (t) => [field("Deployment", deploymentControl(t, "Any deployment")), field("A rollout", eventControl(t))],
    "deployment.lifecycle": (t) => [
      field("Namespace", textControl(t, "namespace", { placeholder: "Any namespace" })),
      field("A deployment", eventControl(t)),
    ],
    "machine.connectivity": (t) => [
      field("Machine", textControl(t, "machine", { list: "machine-suggestions", placeholder: "Any machine" })),
      field("When it", eventControl(t)),
      field("For at least", durationControl(t.for_seconds, (v) => { t.for_seconds = v; }), { help: "Ignore blips shorter than this." }),
    ],
    "machine.metric": (t) => [
      field("Machine", textControl(t, "machine", { list: "machine-suggestions", placeholder: "Any machine" }), { wide: true }),
      ...thresholdFields(t, options.machine_metrics),
    ],
    "machine.rebooted": (t) => [field("Machine", textControl(t, "machine", { list: "machine-suggestions", placeholder: "Any machine" }))],
    "vm.status": (t) => [
      field("Machine", textControl(t, "machine", { list: "machine-suggestions", placeholder: "Any machine" })),
      field("VM", textControl(t, "vm", { placeholder: "Any VM" })),
      field("Changes from", checksControl(t, "from", options.vm_statuses), { help: "None ticked means any status." }),
      field("To", checksControl(t, "to", options.vm_statuses), { help: "None ticked means any status." }),
    ],
    webhook: () => [el("p", { class: "builder-note" }, "Once saved, the automation page shows a secret URL. POST to it (JSON or text) to run the automation; the body is {{ event.payload }}.")],
    manual: () => [el("p", { class: "builder-note" }, "It runs only when you press Run now on its page, or from the API.")],
    "automation.finished": (t) => {
      if (t.outcome === undefined) t.outcome = "";
      return [
        field("Automation", automationControl(t, "automation_id")),
        field("Finishes", selectOf([["", "Either way"], ["succeeded", "Successfully"], ["failed", "With a failure"]], t.outcome, (v) => { t.outcome = v; })),
      ];
    },
  };

  const triggerType = document.getElementById("trigger-type");
  const triggerFields = document.getElementById("trigger-fields");

  function renderTrigger() {
    triggerFields.replaceChildren(...TRIGGER_FIELDS[state.trigger.type](state.trigger));
    variables.refresh();
  }

  triggerType.replaceWith(selectOf(options.triggers, state.trigger.type, (value) => {
    const keep = {};
    // keep the target when moving between triggers of the same kind
    for (const key of ["namespace", "deployment", "machine", "vm"]) if (state.trigger[key]) keep[key] = state.trigger[key];
    state.trigger = Object.assign({ type: value }, keep);
    renderTrigger();
    renderActions();
  }, { id: "trigger-type" }));

  // --- conditions -------------------------------------------------------------

  const conditionList = document.getElementById("condition-list");
  const matchRow = document.getElementById("condition-match-row");
  const matchSelect = document.getElementById("condition-match");
  matchSelect.value = state.conditions.match;
  matchSelect.addEventListener("change", () => { state.conditions.match = matchSelect.value; });

  function valueKind(value) {
    return typeof value === "number" ? "number" : typeof value === "boolean" ? "boolean" : "text";
  }

  const NUMBER_OPERATORS = ["equals", "greater than", "less than", "greater than or equal", "less than or equal"];
  const OPERATORS_FOR = {
    text: ["equals", "contains", "starts with", "ends with", "regex match"],
    number: NUMBER_OPERATORS,
    boolean: ["equals"],
  };

  // The control for a condition's value. type is what the variable is known to be, or
  // null when it isn't known (a webhook's payload), where the type is chosen by hand.
  function valueControl(c, type) {
    if (!type) {
      let kind = valueKind(c.value);
      const input = el("input", { type: "text", value: c.value ?? "", "aria-label": "Value" });
      const setValue = () => {
        const raw = input.value;
        c.value = kind === "number" ? (raw === "" ? "" : Number(raw)) : kind === "boolean" ? raw.trim().toLowerCase() === "true" : raw;
      };
      input.addEventListener("input", setValue);
      return el("div", { class: "builder-inline" }, input,
        selectOf([["text", "text"], ["number", "number"], ["boolean", "true/false"]], kind, (v) => { kind = v; setValue(); }, { class: "builder-unit", "aria-label": "Type" }));
    }
    if (type.type === "boolean") {
      c.value = typeof c.value === "boolean" ? c.value : String(c.value).trim().toLowerCase() !== "false";
      return selectOf([["true", "true"], ["false", "false"]], String(c.value), (v) => { c.value = v === "true"; });
    }
    const isNumber = type.type === "number";
    if (isNumber && typeof c.value !== "number") {
      const number = typeof c.value === "string" && c.value.trim() ? Number(c.value) : NaN;
      c.value = Number.isFinite(number) ? number : "";
    }
    if (type.values && (isNumber || c.op === "equals")) {
      const choices = type.values.map(([v, label]) => [String(v), label]);
      const value = String(c.value ?? "");
      if (value && !choices.some(([v]) => v === value)) choices.push([value, `${value} (not a value it takes)`]);
      return selectOf([["", "Choose…"], ...choices], value, (v) => { c.value = isNumber && v !== "" ? Number(v) : v; }, { required: true });
    }
    if (isNumber) {
      const input = numberControl(c, "value", { required: true });
      return type.unit ? el("div", { class: "builder-inline" }, input, el("span", { class: "help-text" }, type.unit)) : input;
    }
    const list = { deployments: "deployment-name-suggestions", namespaces: "namespace-suggestions", machines: "machine-suggestions" }[type.suggest];
    return textControl(c, "value", { list });
  }

  function conditionCard(c, index) {
    const remove = el("button", { type: "button", class: "icon-button", "aria-label": "Remove condition", onclick: () => { state.conditions.items.splice(index, 1); renderConditions(); } }, "×");
    const negate = checkboxControl(c, "not", "Not (the opposite)");
    if (c.type === "time_window") {
      const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
      const chosen = new Set(c.weekdays || []);
      const dayChecks = el("div", { class: "builder-checks" }, days.map((day, i) => el("label", {},
        el("input", { type: "checkbox", checked: chosen.has(i + 1), onchange: (e) => { if (e.target.checked) chosen.add(i + 1); else chosen.delete(i + 1); c.weekdays = [...chosen].sort(); } }),
        day)));
      return el("div", { class: "builder-card" },
        el("div", { class: "builder-card-heading" }, el("strong", {}, "Time window"), remove),
        el("div", { class: "builder-fields" },
          field("From", el("input", { type: "time", value: c.from || "", oninput: (e) => { c.from = e.target.value; } })),
          field("To", el("input", { type: "time", value: c.to || "", oninput: (e) => { c.to = e.target.value; } }), { help: "Earlier than From wraps past midnight." }),
          field("Days", dayChecks, { help: "None ticked means every day." }),
          field("Time zone", timezoneControl(c, "timezone")),
          negate));
    }
    const variableInput = textControl(c, "variable", { placeholder: "event.ready_replicas" });
    const comparison = el("div", { class: "builder-fields builder-wide" });
    let shown = null;
    // show the operators and the kind of value that suit the variable's type
    function renderComparison(node) {
      const type = node && variables.isLeaf(node) && node.type !== "any" ? node : null;
      const key = JSON.stringify(type && [type.type, type.values, type.suggest, type.unit]);
      if (key === shown) return;
      const allowed = type ? options.operators.filter((op) => OPERATORS_FOR[type.type].includes(op)) : options.operators;
      if (!c.op) c.op = "equals";
      // keep a saved operator, but not one left over from another variable
      if (!allowed.includes(c.op)) { if (shown === null) allowed.push(c.op); else c.op = "equals"; }
      shown = key;
      const valueSlot = el("div", {});
      const renderValue = () => valueSlot.replaceChildren(field("Value", valueControl(c, type)));
      comparison.replaceChildren(
        field("Is", selectOf(allowed, c.op, (v) => { c.op = v; renderValue(); })), valueSlot);
      renderValue();
    }
    const { info } = variables.attach(variableInput, "path", renderComparison);
    renderComparison(variables.lookup(c.variable || "").node);
    const variableField = field("Value of", variableInput, { wide: true });
    variableField.append(info);
    return el("div", { class: "builder-card" },
      el("div", { class: "builder-card-heading" }, el("strong", {}, "Compare a value"), remove),
      el("div", { class: "builder-fields" }, variableField, comparison, negate));
  }

  function renderConditions() {
    conditionList.replaceChildren(...state.conditions.items.map(conditionCard));
    matchRow.classList.toggle("hidden", state.conditions.items.length < 2);
  }

  document.getElementById("add-compare").addEventListener("click", () => {
    state.conditions.items.push({ type: "compare", variable: "", op: "equals", value: "", not: false });
    renderConditions();
    conditionList.lastElementChild.querySelector("input").focus(); // opens the list of variables
  });
  document.getElementById("add-time-window").addEventListener("click", () => {
    state.conditions.items.push({ type: "time_window", from: "09:00", to: "18:00", weekdays: [1, 2, 3, 4, 5], timezone: browserZone, not: false });
    renderConditions();
  });

  // --- actions -------------------------------------------------------------------

  function targetHelp() {
    return state.trigger.type.startsWith("deployment.") ? "Leave empty for the deployment that fired the trigger." : null;
  }

  function resourcesControl(a) {
    if (!Array.isArray(a.resources) || !a.resources.length) a.resources = [{ resource: "memory", kind: "limits", mode: "multiply", value: "1.5", max: "2Gi" }];
    const wrap = el("div", { class: "builder-list" });
    function render() {
      wrap.replaceChildren(...a.resources.map((r, i) => el("div", { class: "builder-resource-row" },
        field("Resource", selectOf([["cpu", "CPU"], ["memory", "Memory"]], r.resource, (v) => { r.resource = v; })),
        field("Which", selectOf([["requests", "Request"], ["limits", "Limit"]], r.kind, (v) => { r.kind = v; })),
        field("How", selectOf([["set", "Set to"], ["multiply", "Multiply by"]], r.mode, (v) => { r.mode = v; render(); })),
        field(r.mode === "multiply" ? "Factor" : "Value", textControl(r, "value", { placeholder: r.mode === "multiply" ? "1.5" : r.resource === "cpu" ? "500m" : "512Mi" })),
        field("At most", textControl(r, "max", { placeholder: r.mode === "multiply" ? (r.resource === "cpu" ? "2" : "2Gi") : "—", disabled: r.mode !== "multiply" })),
        el("button", { type: "button", class: "icon-button", "aria-label": "Remove", onclick: () => { a.resources.splice(i, 1); if (!a.resources.length) a.resources.push({ resource: "cpu", kind: "limits", mode: "set", value: "" }); render(); } }, "×"))));
      if (a.resources.length < 4) {
        wrap.append(el("div", {}, el("button", { type: "button", class: "button-secondary", onclick: () => { a.resources.push({ resource: "cpu", kind: "limits", mode: "set", value: "" }); render(); } }, "+ Another change")));
      }
    }
    render();
    return wrap;
  }

  const ACTION_FIELDS = {
    email: (a) => [
      field("To", textControl(a, "to", { type: "email", placeholder: "someone@example.com" })),
      templateField("Subject", textControl(a, "subject")),
      templateField("Body", textareaControl(a, "body"), { wide: true }),
    ],
    slack: (a) => [
      field("Conversation ID", textControl(a, "conversation_id", { placeholder: "C1234567890" })),
      templateField("Message", textareaControl(a, "message"), { wide: true }),
    ],
    webhook: (a) => {
      if (!a.method) a.method = "POST";
      return [
        field("URL", textControl(a, "url", { type: "url", placeholder: "https://example.com/hook" })),
        field("Method", selectOf(["POST", "PUT", "PATCH", "GET", "DELETE"], a.method, (v) => { a.method = v; })),
        templateField("Body", textareaControl(a, "body", { placeholder: "Empty sends JSON with the automation, the event and the time." }), { wide: true }),
      ];
    },
    "deployment.scale": (a) => {
      if (!a.mode) a.mode = "increase";
      if (a.amount === undefined) a.amount = 1;
      if (a.min === undefined) a.min = 1;
      if (a.max === undefined) a.max = 10;
      return [
        field("Deployment", deploymentControl(a, "The deployment that fired the trigger"), { wide: true, help: targetHelp() }),
        field("How", selectOf([["increase", "Add replicas"], ["decrease", "Remove replicas"], ["set", "Set replicas to"]], a.mode, (v) => { a.mode = v; })),
        field("How many", numberControl(a, "amount", { min: 0, step: 1 })),
        field("Never fewer than", numberControl(a, "min", { min: 0, step: 1 }), { help: "0 lets it stop the deployment." }),
        field("Never more than", numberControl(a, "max", { min: 1, step: 1 })),
      ];
    },
    "deployment.resources": (a) => [
      field("Deployment", deploymentControl(a, "The deployment that fired the trigger"), { wide: true, help: targetHelp() }),
      field("Changes", resourcesControl(a), { wide: true, help: "Applies to the first container, which restarts its pods. Quantities like 500m, 1, 256Mi, 2Gi." }),
    ],
    "deployment.set_env": (a) => [
      field("Deployment", deploymentControl(a, "The deployment that fired the trigger"), { wide: true, help: targetHelp() }),
      field("Variable", textControl(a, "name", { placeholder: "LOG_LEVEL" })),
      field("Value", textControl(a, "value"), { help: "Changing it restarts the pods." }),
    ],
    "vm.power": (a) => {
      if (!a.operation) a.operation = "restart";
      const blank = state.trigger.type === "vm.status" ? "The one that fired the trigger" : "";
      return [
        field("Machine", textControl(a, "machine", { list: "machine-suggestions", placeholder: blank })),
        field("VM", textControl(a, "vm", { placeholder: blank })),
        field("Do", selectOf([["start", "Start"], ["stop", "Stop"], ["restart", "Restart"]], a.operation, (v) => { a.operation = v; })),
        el("div", { class: "form-group" }, checkboxControl(a, "force", "Force (don't wait for a clean shutdown)")),
      ];
    },
    wait: (a) => {
      if (!a.seconds) a.seconds = 60;
      return [field("Wait for", durationControl(a.seconds, (v) => { a.seconds = v; }, 1), { help: "At most an hour. Disabling the automation stops the wait." })];
    },
    "automation.toggle": (a) => {
      if (!a.operation) a.operation = "disable";
      return [
        field("Automation", automationControl(a, "automation_id")),
        field("Do", selectOf([["enable", "Enable it"], ["disable", "Disable it"]], a.operation, (v) => { a.operation = v; })),
      ];
    },
  };
  for (const type of ["deployment.restart", "deployment.stop", "deployment.start", "deployment.rollback"]) {
    ACTION_FIELDS[type] = (a) => [field("Deployment", deploymentControl(a, "The deployment that fired the trigger"), { wide: true, help: targetHelp() })];
  }

  const actionList = document.getElementById("action-list");

  function actionCard(a, index) {
    const move = (delta) => {
      const [item] = state.actions.splice(index, 1);
      state.actions.splice(index + delta, 0, item);
      renderActions();
    };
    return el("div", { class: "builder-card" },
      el("div", { class: "builder-card-heading" },
        el("span", { class: "builder-step" }, index + 1),
        selectOf(options.actions, a.type, (v) => { state.actions[index] = { type: v }; renderActions(); }, { "aria-label": `Action ${index + 1}` }),
        el("button", { type: "button", class: "icon-button", "aria-label": "Move up", disabled: index === 0, onclick: () => move(-1) }, "↑"),
        el("button", { type: "button", class: "icon-button", "aria-label": "Move down", disabled: index === state.actions.length - 1, onclick: () => move(1) }, "↓"),
        el("button", { type: "button", class: "icon-button", "aria-label": "Remove action", onclick: () => { state.actions.splice(index, 1); renderActions(); } }, "×")),
      el("div", { class: "builder-fields" }, ...(ACTION_FIELDS[a.type] || (() => []))(a)));
  }

  function renderActions() {
    actionList.replaceChildren(...state.actions.map(actionCard));
    if (!state.actions.length) actionList.append(el("p", { class: "help-text" }, "Add at least one action."));
  }

  const newActionType = document.getElementById("new-action-type");
  newActionType.replaceWith(selectOf(options.actions, "slack", () => {}, { id: "new-action-type", "aria-label": "Action to add" }));
  document.getElementById("add-action").addEventListener("click", () => {
    state.actions.push({ type: document.getElementById("new-action-type").value });
    renderActions();
  });

  // --- limits, submit --------------------------------------------------

  document.getElementById("deployment-suggestions").replaceChildren(
    ...options.deployments.map((d) => el("option", { value: `${d.namespace}/${d.name}` })));
  const fillNames = (id, names) => document.getElementById(id).replaceChildren(...[...new Set(names)].map((name) => el("option", { value: name })));
  fillNames("deployment-name-suggestions", options.deployments.map((d) => d.name));
  fillNames("namespace-suggestions", options.deployments.map((d) => d.namespace));
  document.getElementById("machine-suggestions").replaceChildren(...options.machines.map((m) => el("option", { value: m })));

  document.getElementById("limit-fields").replaceChildren(
    field("Cooldown", durationControl(state.cooldown_seconds, (v) => { state.cooldown_seconds = v; }),
      { help: "After a triggered run, ignore the trigger for this long. Use it with actions that change things (scaling, restarts)." }));

  const nameInput = document.getElementById("automation-name");
  const descriptionInput = document.getElementById("automation-description");
  nameInput.value = state.name;
  descriptionInput.value = state.description;

  document.getElementById("automation-form").addEventListener("submit", () => {
    state.name = nameInput.value;
    state.description = descriptionInput.value;
    document.getElementById("automation-definition-input").value = JSON.stringify(state);
  });

  renderTrigger();
  renderConditions();
  renderActions();
})();
