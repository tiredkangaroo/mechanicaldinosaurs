(() => {
  "use strict";

  const STORAGE_KEY = "mechanical-dinosaurs.theme-settings.v1";
  const palettes = {
    cloud: {
      name: "Soft cloud",
      background: "#f4f6f8",
      surface: "#ffffff",
      ink: "#26333c",
      accent: "#648e87",
    },
    dusk: {
      name: "Warm dusk",
      background: "#f5f0eb",
      surface: "#fffaf5",
      ink: "#3c312d",
      accent: "#b47b61",
    },
    grove: {
      name: "Quiet grove",
      background: "#eef3ef",
      surface: "#fbfdfb",
      ink: "#293a32",
      accent: "#668b70",
    },
    midnight: {
      name: "Midnight",
      background: "#151d20",
      surface: "#202a2e",
      ink: "#e7eeee",
      accent: "#8ab7aa",
    },
  };

  const isPalette = (value) =>
    value &&
    typeof value.name === "string" &&
    ["background", "surface", "ink", "accent"].every(
      (key) => typeof value[key] === "string" && /^#[0-9a-f]{6}$/i.test(value[key]),
    );

  const loadSettings = () => {
    try {
      const stored = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
      return {
        active: typeof stored.active === "string" ? stored.active : "cloud",
        custom: Array.isArray(stored.custom)
          ? stored.custom.filter((theme) => isPalette(theme) && typeof theme.id === "string")
          : [],
      };
    } catch {
      return { active: "cloud", custom: [] };
    }
  };

  const settings = loadSettings();
  const allPalettes = () => [
    ...Object.entries(palettes).map(([id, palette]) => ({ ...palette, id, builtIn: true })),
    ...settings.custom.map((palette) => ({ ...palette, builtIn: false })),
  ];
  const getPalette = (id) => allPalettes().find((palette) => palette.id === id) || palettes.cloud;

  const applyPalette = (palette) => {
    const root = document.documentElement;
    root.dataset.theme = palette.id || "custom";
    root.style.setProperty("--app-bg", palette.background);
    root.style.setProperty("--app-surface", palette.surface);
    root.style.setProperty("--app-ink", palette.ink);
    root.style.setProperty("--app-accent", palette.accent);
    root.style.setProperty("--app-muted", `color-mix(in srgb, ${palette.ink} 58%, ${palette.background})`);
    root.style.setProperty("--app-line", `color-mix(in srgb, ${palette.ink} 11%, ${palette.surface})`);
    root.style.setProperty("--app-accent-strong", `color-mix(in srgb, ${palette.accent} 82%, ${palette.ink})`);
    root.style.setProperty("--app-accent-soft", `color-mix(in srgb, ${palette.accent} 13%, ${palette.surface})`);
    root.style.setProperty("--app-danger-soft", `color-mix(in srgb, #b35f56 10%, ${palette.surface})`);
    const [r, g, b] = [1, 3, 5].map((offset) => parseInt(palette.background.slice(offset, offset + 2), 16) / 255);
    const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    root.style.colorScheme = luminance < 0.4 ? "dark" : "light";
  };

  const persist = () => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
    } catch {
      // The selected theme still applies for this page if storage is unavailable.
    }
  };

  applyPalette(getPalette(settings.active));

  const initializeControls = () => {
    const sectionLinks = [...document.querySelectorAll("[data-section-link]")];
    const sections = sectionLinks
      .map((link) => document.getElementById(link.hash.slice(1)))
      .filter(Boolean);
    if (sectionLinks.length && sections.length) {
      const setActiveSection = (id) => {
        sectionLinks.forEach((link) => {
          const active = link.hash === `#${id}`;
          link.classList.toggle("is-current", active);
          if (active) link.setAttribute("aria-current", "location");
          else link.removeAttribute("aria-current");
        });
      };
      sectionLinks.forEach((link) =>
        link.addEventListener("click", () => setActiveSection(link.hash.slice(1))),
      );
      const syncActiveSection = () => {
        if (window.scrollY > 0 && window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 3) {
          setActiveSection(sections[sections.length - 1].id);
          return;
        }
        const passed = sections.filter((section) => section.getBoundingClientRect().top <= 150);
        setActiveSection((passed.at(-1) || sections[0]).id);
      };
      window.addEventListener("scroll", syncActiveSection, { passive: true });
      window.addEventListener("hashchange", syncActiveSection);
      syncActiveSection();
    }

    const dialog = document.getElementById("theme-dialog");
    const select = document.getElementById("theme-select");
    if (!dialog || !select) return;

    const colors = [...dialog.querySelectorAll("[data-theme-color]")];
    const nameInput = document.getElementById("theme-name");
    const feedback = document.getElementById("theme-feedback");
    const deleteButton = document.getElementById("delete-theme");

    const refreshSelect = () => {
      select.replaceChildren();
      const builtInGroup = document.createElement("optgroup");
      builtInGroup.label = "Included themes";
      allPalettes()
        .filter((palette) => palette.builtIn)
        .forEach((palette) => addOption(builtInGroup, palette));
      select.append(builtInGroup);
      if (settings.custom.length) {
        const customGroup = document.createElement("optgroup");
        customGroup.label = "Your themes";
        allPalettes()
          .filter((palette) => !palette.builtIn)
          .forEach((palette) => addOption(customGroup, palette));
        select.append(customGroup);
      }
      select.value = settings.active;
      updateEditor();
    };

    const addOption = (group, palette) => {
      const option = document.createElement("option");
      option.value = palette.id;
      option.textContent = palette.name;
      group.append(option);
    };

    const updateEditor = () => {
      const palette = getPalette(select.value);
      colors.forEach((input) => {
        input.value = palette[input.dataset.themeColor];
      });
      deleteButton.hidden = !!palette.builtIn;
      feedback.textContent = "";
    };

    const readEditor = () => {
      const palette = { name: "Preview" };
      colors.forEach((input) => {
        palette[input.dataset.themeColor] = input.value;
      });
      return palette;
    };

    document.querySelectorAll("[data-open-themes]").forEach((button) =>
      button.addEventListener("click", () => {
        refreshSelect();
        if (typeof dialog.showModal === "function") dialog.showModal();
        else dialog.setAttribute("open", "");
      }),
    );
    document.querySelectorAll("[data-close-themes]").forEach((button) =>
      button.addEventListener("click", () => dialog.close()),
    );
    select.addEventListener("change", () => {
      settings.active = select.value;
      applyPalette(getPalette(settings.active));
      persist();
      updateEditor();
    });
    colors.forEach((input) =>
      input.addEventListener("input", () => {
        applyPalette(readEditor());
        feedback.textContent = "Previewing changes. Save them as a theme to keep this palette.";
      }),
    );
    document.getElementById("save-theme").addEventListener("click", () => {
      const name = nameInput.value.trim();
      if (!name) {
        feedback.textContent = "Enter a name for this theme first.";
        nameInput.focus();
        return;
      }
      const palette = { ...readEditor(), name, id: `custom-${Date.now().toString(36)}` };
      settings.custom.push(palette);
      settings.active = palette.id;
      persist();
      refreshSelect();
      nameInput.value = "";
      applyPalette(palette);
      feedback.textContent = `"${name}" saved on this device.`;
    });
    deleteButton.addEventListener("click", () => {
      const palette = getPalette(select.value);
      if (palette.builtIn) return;
      settings.custom = settings.custom.filter((theme) => theme.id !== palette.id);
      settings.active = "cloud";
      persist();
      applyPalette(getPalette(settings.active));
      refreshSelect();
      feedback.textContent = "Custom theme deleted.";
    });
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });

    refreshSelect();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeControls, { once: true });
  } else {
    initializeControls();
  }
})();
