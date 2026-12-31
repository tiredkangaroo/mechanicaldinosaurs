// Resource usage charts: recorded history (console/usage_history.py), plus live readings on
// pages that have them. Used by the deployment and machine pages.
window.UsageCharts = (() => {
  const RANGE_MS = { "1h": 3600e3, "24h": 24 * 3600e3, "7d": 7 * 24 * 3600e3, "30d": 30 * 24 * 3600e3 };
  const REFRESH_MS = 60e3;
  const LIVE_LIMIT = 240; // an hour of readings, one every 15 seconds
  const PADDING = { top: 18, right: 9, bottom: 24, left: 56 };
  const KIB = 1024;
  const BYTE_UNITS = [["TiB", KIB ** 4], ["GiB", KIB ** 3], ["MiB", KIB ** 2]];
  const REFERENCE_STYLE = { request: ["#8f8f8f", [4, 4]], limit: ["#d0453b", [3, 3]] };

  const RATE_UNITS = [["GiB/s", KIB ** 3], ["MiB/s", KIB ** 2], ["KiB/s", KIB], ["B/s", 1]];
  // The first series is a solid line in the text color, the second a dashed blue one.
  const SERIES_STYLE = [["--app-accent-strong", "#18181b", []], ["--md-blue", "#3d6fa8", [5, 4]]];

  const rateUnit = (bytes) => RATE_UNITS.find(([, size]) => bytes >= size) || RATE_UNITS[RATE_UNITS.length - 1];
  const byteUnit = (bytes) => BYTE_UNITS.find(([, size]) => bytes >= size) || BYTE_UNITS[BYTE_UNITS.length - 1];

  function format(unit, value) {
    const number = Number(value || 0);
    if (unit === "bytes") {
      const [name, size] = byteUnit(number);
      const amount = number / size;
      return `${amount.toFixed(name !== "MiB" ? 2 : amount >= 100 ? 0 : 1)} ${name}`;
    }
    if (unit === "bytes_per_second") {
      const [name, size] = rateUnit(number);
      return `${(number / size).toFixed(name === "B/s" ? 0 : 1)} ${name}`;
    }
    if (unit === "percent") return `${number.toFixed(1)}%`;
    if (unit === "celsius") return `${number.toFixed(1)}°C`;
    return `${number.toLocaleString([], { maximumFractionDigits: 1 })} mCPU`;
  }

  // The top of the axis, and how to write its labels. Four steps from 0 are always round.
  function axisFor(unit, highest) {
    if (unit === "percent") return { max: 100, title: "%", label: (value) => String(value) };
    const [title, size] = unit === "bytes" ? byteUnit(highest)
      : unit === "bytes_per_second" ? rateUnit(highest) : [unit === "celsius" ? "°C" : "mCPU", 1];
    const raw = Math.max(highest / size, unit === "bytes" ? 0.01 : 1);
    const magnitude = 10 ** Math.floor(Math.log10(raw));
    const factor = [1, 2, 4, 8, 10].find((candidate) => raw / magnitude <= candidate + 1e-9);
    return {
      max: factor * magnitude * size,
      title,
      label: (value) => (value / size).toLocaleString([], { maximumFractionDigits: 3 }),
    };
  }

  const timeText = (time, options) => new Date(time).toLocaleString([], options);

  function axisTime(range, time) {
    const clock = { hour: "numeric", minute: "2-digit" };
    const date = { month: "short", day: "numeric" };
    if (range === "1h") return timeText(time, clock);
    if (range === "24h") return timeText(time, { ...date, ...clock });
    return timeText(time, date);
  }

  class Chart {
    constructor(options, id) {
      this.options = { references: [], ...options };
      // all lines of the chart; `series` alone is one without a name
      this.lines = options.lines || [{ key: options.series }];
      this.canvas = document.getElementById(options.canvas);
      this.view = { points: [], range: "1h", step: 60, history: false };
      this.hovered = null;

      const frame = document.createElement("div");
      frame.className = "usage-chart-frame";
      this.canvas.replaceWith(frame);
      this.tooltip = document.createElement("div");
      this.tooltip.className = "usage-tooltip";
      this.tooltip.hidden = true;
      this.tooltip.id = `usage-tooltip-${id}`;
      this.tooltip.setAttribute("role", "status");
      frame.append(this.canvas, this.tooltip);

      this.canvas.tabIndex = 0;
      this.canvas.setAttribute("role", "img");
      this.canvas.addEventListener("pointermove", (event) => {
        this.hover(this.nearest(event.clientX - this.canvas.getBoundingClientRect().left));
      });
      this.canvas.addEventListener("pointerleave", () => this.hover(null));
      this.canvas.addEventListener("blur", () => this.hover(null));
      this.canvas.addEventListener("keydown", (event) => this.key(event));
    }

    value(point, { key } = this.lines[0]) { return point[key]; }

    show(view) {
      const time = this.hovered?.time;
      this.view = { ...view, points: view.points.filter((point) => this.value(point) != null) };
      this.hovered = this.view.points.find((point) => point.time === time) || null;
      this.describe();
      this.draw();
      this.showTooltip();
    }

    describe() {
      const { points, range } = this.view;
      const { label, unit } = this.options;
      if (!points.length) {
        this.canvas.setAttribute("aria-label", `${label}, last ${range}: nothing recorded`);
        return;
      }
      const values = this.lines.map((line) => {
        const highest = Math.max(...points.map((point) => point[`${line.key}_max`] ?? this.value(point, line)));
        return `${line.name ? `${line.name} ` : ""}now ${format(unit, this.value(points[points.length - 1], line))}, ` +
          `peak ${format(unit, highest)}`;
      });
      this.canvas.setAttribute("aria-label",
        `${label}, last ${range}: ${values.join("; ")}. Use the arrow keys to read values.`);
    }

    nearest(x) {
      let best = null;
      for (const point of this.view.points) {
        if (!best || Math.abs(this.x(point.time) - x) < Math.abs(this.x(best.time) - x)) best = point;
      }
      return best;
    }

    key(event) {
      const { points } = this.view;
      if (event.key === "Escape") return this.hover(null);
      const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!move || !points.length) return;
      event.preventDefault();
      const from = this.hovered ? points.indexOf(this.hovered) + move : points.length - 1;
      this.hover(points[Math.min(points.length - 1, Math.max(0, from))]);
    }

    hover(point) {
      if (point === this.hovered) return;
      this.hovered = point;
      this.draw();
      this.showTooltip();
    }

    showTooltip() {
      const point = this.hovered;
      this.tooltip.hidden = !point;
      if (!point) return;
      const { unit } = this.options;
      const row = (name, value) => {
        const element = document.createElement("div");
        const strong = document.createElement("strong");
        strong.textContent = value;
        element.append(strong, ` ${name}`);
        return element;
      };
      const when = document.createElement("div");
      when.textContent = timeText(point.time, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
      this.tooltip.replaceChildren(when, ...this.lines.flatMap((line) => {
        const peak = point[`${line.key}_max`];
        const value = format(unit, this.value(point, line));
        // a point of one minute has nothing to average, so its peak is the same
        if (line.name) return [row(peak > this.value(point, line) ? `${line.name}, peak ${format(unit, peak)}` : line.name, value)];
        return [row(peak == null ? "now" : "average", value), ...(peak == null ? [] : [row("peak", format(unit, peak))])];
      }));
      const x = this.x(point.time);
      const width = this.tooltip.offsetWidth;
      this.tooltip.style.left = `${x + 12 + width > this.canvas.clientWidth ? Math.max(0, x - 12 - width) : x + 12}px`;
    }

    domain() {
      const until = Date.now();
      const { points, range, history } = this.view;
      // with only live readings (no automation engine), fill the chart with them
      const since = !history && points.length ? points[0].time : until - RANGE_MS[range];
      return [since, Math.max(until, since + 1)];
    }

    x(time) {
      const [since, until] = this.drawnDomain || this.domain();
      const width = this.canvas.clientWidth - PADDING.left - PADDING.right;
      return PADDING.left + Math.min(1, Math.max(0, (time - since) / (until - since))) * width;
    }

    draw() {
      const { canvas } = this;
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (!width) return;
      const { points, range, step } = this.view;
      const { unit, references } = this.options;
      const ratio = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      const context = canvas.getContext("2d");
      context.scale(ratio, ratio);
      this.drawnDomain = this.domain();

      const styles = getComputedStyle(document.documentElement);
      const color = (name, fallback) => styles.getPropertyValue(name).trim() || fallback;
      const muted = color("--app-muted", "#737373");
      const surface = color("--app-surface", "#fff");
      const right = width - PADDING.right;
      const bottom = height - PADDING.bottom;
      const latest = points[points.length - 1];
      const axis = axisFor(unit, Math.max(
        0, ...points.flatMap((point) => this.lines.map((line) => this.value(point, line) || 0)), ...references.map(({ key }) => latest?.[key] || 0),
      ));
      const y = (value) => bottom - Math.min(1, value / axis.max) * (bottom - PADDING.top);
      const stroke = (style, lineWidth, dash, path) => {
        context.beginPath();
        context.strokeStyle = style;
        context.lineWidth = lineWidth;
        context.setLineDash(dash);
        path();
        context.stroke();
        context.setLineDash([]);
      };

      context.font = "10px system-ui, sans-serif";
      context.fillStyle = muted;
      context.textAlign = "right";
      context.textBaseline = "middle";
      for (let line = 0; line <= 4; line += 1) {
        const value = (axis.max / 4) * line;
        stroke(color("--app-line", "#e5e5e5"), 1, [], () => {
          context.moveTo(PADDING.left, y(value));
          context.lineTo(right, y(value));
        });
        context.fillText(axis.label(value), PADDING.left - 7, y(value));
      }
      context.textBaseline = "alphabetic";
      context.textAlign = "left";
      context.fillText(axis.title, PADDING.left, 11);

      if (!points.length) {
        context.textAlign = "center";
        context.fillText("Nothing recorded yet", (PADDING.left + right) / 2, (PADDING.top + bottom) / 2);
        return;
      }

      // Runs of points without a gap: nothing is drawn over a time that wasn't recorded.
      const longest = Math.max(step, 60) * 2.5e3;
      const runs = [];
      for (const point of points) {
        const run = runs[runs.length - 1];
        if (run && point.time - run[run.length - 1].time <= longest) run.push(point);
        else runs.push([point]);
      }
      context.lineJoin = context.lineCap = "round";
      const trace = (key) => {
        for (const run of runs) {
          run.forEach((point, index) => {
            const at = [this.x(point.time), y(point[key] || 0)];
            if (index) context.lineTo(...at); else context.moveTo(...at);
          });
        }
      };
      for (const { key, kind } of references) {
        if (!latest[key]) continue;
        const [style, dash] = REFERENCE_STYLE[kind];
        context.lineCap = "butt";
        stroke(style, 1, dash, () => {
          context.moveTo(PADDING.left, y(latest[key]));
          context.lineTo(right, y(latest[key]));
        });
        context.lineCap = "round";
      }
      const lines = this.lines.map((line, index) => {
        const [name, fallback, dash] = SERIES_STYLE[index];
        return { ...line, color: color(name, fallback), dash };
      });
      for (const line of lines) {
        context.lineCap = line.dash.length ? "butt" : "round";
        stroke(line.color, 2, line.dash, () => trace(line.key));
      }

      const dot = (point) => {
        for (const line of lines) {
          const at = [this.x(point.time), y(this.value(point, line) || 0)];
          context.beginPath();
          context.arc(...at, 4, 0, Math.PI * 2);
          context.fillStyle = line.color;
          context.fill();
          stroke(surface, 2, [], () => context.arc(...at, 5, 0, Math.PI * 2));
        }
      };
      for (const run of runs) if (run.length === 1) dot(run[0]); // a line needs two points
      dot(latest);
      if (this.hovered) {
        const x = this.x(this.hovered.time);
        stroke(muted, 1, [], () => {
          context.moveTo(x, PADDING.top);
          context.lineTo(x, bottom);
        });
        dot(this.hovered);
      }

      const [since, until] = this.drawnDomain;
      context.fillStyle = muted;
      context.textAlign = "left";
      context.fillText(axisTime(range, since), PADDING.left, height - 5);
      context.textAlign = "right";
      context.fillText(axisTime(range, until), right, height - 5);
    }
  }

  // Draws the charts in section, which has the range buttons and data-history-url.
  // onHistory is called with every answer from the server.
  function mount(section, definitions, { onHistory } = {}) {
    const charts = definitions.map((options, index) => new Chart(options, index));
    const status = section.querySelector("[data-usage-status]");
    const buttons = [...section.querySelectorAll("[data-usage-range]")];
    let range = "1h"; // the one picked
    let shownRange = range; // the one history is for
    let step = 60;
    let history = [];
    let live = [];
    let request = 0;

    function render() {
      const last = history[history.length - 1];
      // the last recorded point covers `step` seconds, so only newer readings add to it
      const newer = last ? live.filter((point) => point.time >= last.time + step * 1000) : live;
      const view = { points: [...history, ...newer], range: shownRange, step, history: history.length > 0 };
      charts.forEach((chart) => chart.show(view));
    }

    async function load() {
      const current = ++request;
      // only for another range: the regular refresh shouldn't be noticeable
      section.classList.toggle("usage-loading", range !== shownRange);
      try {
        const response = await fetch(`${section.dataset.historyUrl}?range=${range}`, {
          headers: { Accept: "application/json" }, credentials: "same-origin", cache: "no-store",
        });
        const data = await response.json();
        if (current !== request) return; // another range was picked meanwhile
        if (!response.ok) throw new Error(data.error || "the console could not read it");
        shownRange = range;
        step = data.resolution_seconds;
        history = data.points.map((point) => ({ ...point, time: Date.parse(point.time) }));
        status.textContent = data.latest || data.points.length ? ""
          : "No history yet. The automation engine records usage every minute while it's running.";
        onHistory?.(data);
      } catch (error) {
        if (current !== request) return;
        status.textContent = `Could not load usage history: ${error.message}`;
        if (shownRange !== range) { // don't show another range's points under this one
          shownRange = range;
          history = [];
        }
      }
      section.classList.remove("usage-loading");
      render();
    }

    buttons.forEach((button) => button.addEventListener("click", () => {
      range = button.dataset.usageRange;
      buttons.forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
      load();
    }));
    const redraw = () => charts.forEach((chart) => chart.draw());
    window.addEventListener("resize", redraw);
    new MutationObserver(redraw).observe(document.documentElement, { attributeFilter: ["data-color-mode", "data-theme", "style"] });
    window.setInterval(() => { if (!document.hidden) load(); }, REFRESH_MS);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
    load();

    return {
      addLive(reading) {
        const time = Date.parse(reading.time);
        if (Number.isNaN(time) || live.some((point) => point.time === time)) return;
        live = [...live, { ...reading, time }].sort((a, b) => a.time - b.time).slice(-LIVE_LIMIT);
        render();
      },
    };
  }

  return { mount, format };
})();
