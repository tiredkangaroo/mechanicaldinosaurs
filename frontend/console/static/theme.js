(() => {
  "use strict";

  const STORAGE_KEY = "mechanical-dinosaurs.theme-settings.v1";
  const palettes = {
    cloud: {
      name: "Soft cloud",
      background: "#f3f3f3",
      surface: "#ffffff",
      ink: "#18181b",
      accent: "#18181b",
    },
    dusk: {
      name: "Warm dusk",
      background: "#f5f0eb",
      surface: "#fffaf5",
      ink: "#3c312d",
      accent: "#94634e",
    },
    grove: {
      name: "Quiet grove",
      background: "#eef3ef",
      surface: "#fbfdfb",
      ink: "#293a32",
      accent: "#4f7658",
    },
    midnight: {
      name: "Slate",
      background: "#eef1f5",
      surface: "#ffffff",
      ink: "#344252",
      accent: "#536d8a",
    },
    catppuccin: {
      name: "Catppuccin",
      background: "#eff1f5",
      surface: "#ffffff",
      ink: "#4c4f69",
      accent: "#8839ef",
    },
    "rose-pine": {
      name: "Rose Pine",
      background: "#faf4ed",
      surface: "#fffaf3",
      ink: "#575279",
      accent: "#6e5a8a",
    },
    solarized: {
      name: "Solarized",
      background: "#fdf6e3",
      surface: "#eee8d5",
      ink: "#586e75",
      accent: "#268bd2",
    },
    github: {
      name: "GitHub",
      background: "#f6f8fa",
      surface: "#ffffff",
      ink: "#1f2328",
      accent: "#0969da",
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
      const custom = Array.isArray(stored.custom)
        ? stored.custom.filter((theme) => isPalette(theme) && typeof theme.id === "string")
        : [];
      return {
        active:
          typeof stored.active === "string" &&
          (Object.hasOwn(palettes, stored.active) || custom.some((theme) => theme.id === stored.active))
            ? stored.active
            : "cloud",
        custom,
        mode: ["system", "light", "dark"].includes(stored.mode) ? stored.mode : "light",
      };
    } catch {
      return { active: "cloud", custom: [], mode: "light" };
    }
  };

  const settings = loadSettings();
  const allPalettes = () => [
    ...Object.entries(palettes).map(([id, palette]) => ({ ...palette, id, builtIn: true })),
    ...settings.custom.map((palette) => ({ ...palette, builtIn: false })),
  ];
  const getPalette = (id) => allPalettes().find((palette) => palette.id === id) || palettes.cloud;

  const resolveMode = () =>
    settings.mode === "system"
      ? window.matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light"
      : settings.mode;

  const applyPalette = (palette) => {
    const root = document.documentElement;
    const mode = resolveMode();
    const resolvedPalette = mode === "dark" ? darkVariant(palette) : palette;
    const accentStrong = resolvedPalette.accent;
    root.dataset.theme = palette.id || "custom";
    root.dataset.colorMode = mode;
    root.style.setProperty("--app-bg", resolvedPalette.background);
    root.style.setProperty("--app-surface", resolvedPalette.surface);
    root.style.setProperty("--app-ink", resolvedPalette.ink);
    root.style.setProperty("--app-accent", resolvedPalette.accent);
    root.style.setProperty("--app-muted", `color-mix(in srgb, ${resolvedPalette.ink} 62%, ${resolvedPalette.background})`);
    root.style.setProperty("--app-line", `color-mix(in srgb, ${resolvedPalette.ink} 11%, ${resolvedPalette.surface})`);
    root.style.setProperty("--app-accent-strong", accentStrong);
    root.style.setProperty("--app-button-text", contrastText(accentStrong, resolvedPalette));
    delete root.dataset.themeStyle;
    root.style.colorScheme = mode;
  };

  function hexToHsl(hex) {
    const [red, green, blue] = [1, 3, 5].map(
      (offset) => parseInt(hex.slice(offset, offset + 2), 16) / 255,
    );
    const max = Math.max(red, green, blue);
    const min = Math.min(red, green, blue);
    const delta = max - min;
    let hue = 0;
    let saturation = 0;
    const lightness = (max + min) / 2;
    if (delta) {
      saturation = delta / (1 - Math.abs(2 * lightness - 1));
      if (max === red) hue = ((green - blue) / delta) % 6;
      else if (max === green) hue = (blue - red) / delta + 2;
      else hue = (red - green) / delta + 4;
      hue = (hue * 60 + 360) % 360;
    }
    return [hue, saturation, lightness];
  }

  function hslToHex(hue, saturation, lightness) {
    const chroma = (1 - Math.abs(2 * lightness - 1)) * saturation;
    const section = hue / 60;
    const secondary = chroma * (1 - Math.abs((section % 2) - 1));
    const rgb =
      section < 1 ? [chroma, secondary, 0] :
      section < 2 ? [secondary, chroma, 0] :
      section < 3 ? [0, chroma, secondary] :
      section < 4 ? [0, secondary, chroma] :
      section < 5 ? [secondary, 0, chroma] : [chroma, 0, secondary];
    const match = lightness - chroma / 2;
    return `#${rgb.map((channel) => Math.round((channel + match) * 255).toString(16).padStart(2, "0")).join("")}`;
  }

  const NEUTRAL_SATURATION = 0.06;
  const isNeutral = (hex) => hexToHsl(hex)[1] < NEUTRAL_SATURATION;
  // Greys stay grey; anything with a hue is kept within a readable range.
  const tint = (saturation, min, max) =>
    saturation < NEUTRAL_SATURATION ? 0 : Math.min(Math.max(saturation, min), max);

  function darkVariant(palette) {
    const [bgHue, bgSaturation] = hexToHsl(palette.background);
    // A white surface has no hue of its own, so it takes the background's.
    const [surfaceHue, surfaceSaturation] = hexToHsl(isNeutral(palette.surface) ? palette.background : palette.surface);
    const [inkHue, inkSaturation] = hexToHsl(palette.ink);
    const [accentHue, accentSaturation] = hexToHsl(palette.accent);
    return {
      ...palette,
      background: hslToHex(bgHue, tint(bgSaturation, 0.1, 0.32), 0.08),
      surface: hslToHex(surfaceHue, tint(surfaceSaturation, 0.1, 0.32), 0.12),
      ink: hslToHex(inkHue, tint(inkSaturation, 0.08, 0.3), 0.92),
      accent: isNeutral(palette.accent)
        ? hslToHex(accentHue, accentSaturation, 0.92)
        : hslToHex(accentHue, Math.max(accentSaturation, 0.42), 0.72),
    };
  }

  function relativeLuminance(hex) {
    const channels = [1, 3, 5].map((offset) => parseInt(hex.slice(offset, offset + 2), 16) / 255);
    const linear = channels.map((channel) =>
      channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4,
    );
    return linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722;
  }

  function contrastRatio(first, second) {
    const [lighter, darker] = [relativeLuminance(first), relativeLuminance(second)].sort(
      (a, b) => b - a,
    );
    return (lighter + 0.05) / (darker + 0.05);
  }

  function contrastText(background, palette) {
    return ["#ffffff", palette.ink, palette.background, "#111111"].sort(
      (first, second) => contrastRatio(second, background) - contrastRatio(first, background),
    )[0];
  }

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
      const syncActiveSection = (updateHash = false) => {
        let activeSection;
        if (window.scrollY > 0 && window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 3) {
          activeSection = sections[sections.length - 1];
        } else {
          const passed = sections.filter((section) => section.getBoundingClientRect().top <= 150);
          activeSection = passed.at(-1) || sections[0];
        }
        setActiveSection(activeSection.id);
        if (updateHash && window.location.hash !== `#${activeSection.id}`) {
          const url = new URL(window.location.href);
          url.hash = activeSection.id;
          window.history.replaceState(window.history.state, "", url);
        }
      };
      window.addEventListener("scroll", () => syncActiveSection(true), { passive: true });
      window.addEventListener("hashchange", () => syncActiveSection());
      syncActiveSection();
    }

    const dialog = document.getElementById("theme-dialog");
    const select = document.getElementById("theme-select");
    if (!dialog || !select) return;

    const modeSwitch = document.getElementById("theme-mode");
    const modeButtons = [...modeSwitch.querySelectorAll("[data-mode-option]")];
    const colors = [...dialog.querySelectorAll("[data-theme-color]")];
    const customizer = document.getElementById("theme-customizer");
    const nameInput = document.getElementById("theme-name");
    const feedback = document.getElementById("theme-feedback");
    const deleteButton = document.getElementById("delete-theme");
    let previewPalette = null;
    const syncModeSwitch = () => {
      modeSwitch.dataset.mode = settings.mode;
      modeButtons.forEach((button) => {
        const selected = button.dataset.modeOption === settings.mode;
        button.setAttribute("aria-checked", String(selected));
        button.tabIndex = selected ? 0 : -1;
      });
    };
    syncModeSwitch();
    applyPalette(getPalette(settings.active));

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
      const newTheme = document.createElement("option");
      newTheme.value = "__new__";
      newTheme.textContent = "New theme…";
      select.append(newTheme);
      select.value = settings.active;
      syncModeSwitch();
      updateEditor();
    };

    const addOption = (group, palette) => {
      const option = document.createElement("option");
      option.value = palette.id;
      option.textContent = palette.name;
      group.append(option);
    };

    const updateEditor = () => {
      const isNewTheme = select.value === "__new__";
      const palette = getPalette(isNewTheme ? settings.active : select.value);
      colors.forEach((input) => {
        input.value = palette[input.dataset.themeColor];
      });
      customizer.hidden = !isNewTheme;
      deleteButton.hidden = isNewTheme || !!palette.builtIn;
      if (isNewTheme) nameInput.value = "";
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
      if (select.value === "__new__") {
        updateEditor();
        return;
      }
      settings.active = select.value;
      previewPalette = null;
      applyPalette(getPalette(settings.active));
      persist();
      updateEditor();
    });
    modeButtons.forEach((button) =>
      button.addEventListener("click", () => {
        settings.mode = button.dataset.modeOption;
        syncModeSwitch();
        persist();
        applyPalette(previewPalette || getPalette(settings.active));
      }),
    );
    modeSwitch.addEventListener("keydown", (event) => {
      const currentIndex = modeButtons.indexOf(event.target.closest("[data-mode-option]"));
      if (currentIndex < 0) return;
      let nextIndex;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        nextIndex = (currentIndex + 1) % modeButtons.length;
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        nextIndex = (currentIndex - 1 + modeButtons.length) % modeButtons.length;
      } else if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = modeButtons.length - 1;
      } else {
        return;
      }
      event.preventDefault();
      modeButtons[nextIndex].focus();
      modeButtons[nextIndex].click();
    });
    colors.forEach((input) =>
      input.addEventListener("input", () => {
        previewPalette = readEditor();
        applyPalette(previewPalette);
        feedback.textContent = "Previewing changes. Save them as a theme to keep this palette.";
      }),
    );
    document.getElementById("save-theme").addEventListener("click", () => {
      if (select.value !== "__new__") return;
      const name = nameInput.value.trim();
      if (!name) {
        feedback.textContent = "Enter a name for this theme first.";
        nameInput.focus();
        return;
      }
      const palette = { ...readEditor(), name, id: `custom-${Date.now().toString(36)}` };
      settings.custom.push(palette);
      settings.active = palette.id;
      previewPalette = null;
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

  const systemColorScheme = window.matchMedia("(prefers-color-scheme: dark)");
  const handleSystemColorSchemeChange = () => {
    if (settings.mode === "system") {
      applyPalette(getPalette(settings.active));
    }
  };
  if (systemColorScheme.addEventListener) {
    systemColorScheme.addEventListener("change", handleSystemColorSchemeChange);
  } else if (systemColorScheme.addListener) {
    systemColorScheme.addListener(handleSystemColorSchemeChange);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeControls, { once: true });
  } else {
    initializeControls();
  }
})();
