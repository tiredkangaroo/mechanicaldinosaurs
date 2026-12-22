// The VM page's display: a VNC client (noVNC) over a WebSocket, through the console's proxy.
import RFB from "./novnc/core/rfb.js";

const panel = document.getElementById("vm-display");
const screen = panel.querySelector("[data-screen]");
const cover = panel.querySelector("[data-cover]");
const coverText = panel.querySelector("[data-cover-text]");
const openButton = panel.querySelector("[data-open]");
const controls = panel.querySelector("[data-controls]");
const typeDialog = document.getElementById("type-text-dialog");
const typeForm = typeDialog.querySelector("form[data-type-form]");
const csrfToken = document.querySelector("[name=csrfmiddlewaretoken]").value;

let rfb = null;
let connected = false;

function showCover(message, button) {
  cover.hidden = false;
  controls.hidden = true;
  coverText.textContent = message;
  coverText.classList.toggle("is-error", Boolean(button) && message !== "");
  openButton.hidden = !button;
  openButton.textContent = button || "";
}

function isLoopback(host) {
  return host === "localhost" || host === "[::1]" || host.endsWith(".localhost") || host.startsWith("127.");
}

async function requestSession() {
  const response = await fetch(panel.dataset.displayUrl, {
    method: "POST",
    headers: { "X-CSRFToken": csrfToken, Accept: "application/json" },
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || `The console answered with status ${response.status}.`);
  const url = new URL(body.websocket_url);
  if (location.protocol === "https:" && url.protocol === "ws:" && !isLoopback(url.hostname)) {
    throw new Error(
      "Browsers block unencrypted connections from an HTTPS page. Set PROXY_WEBSOCKET_URL on the console to a wss:// address of the proxy.",
    );
  }
  return url.href;
}

async function open() {
  if (rfb) return;
  showCover("Connecting…");
  let url;
  try {
    url = await requestSession();
  } catch (error) {
    showCover(error.message, "Try again");
    return;
  }

  let failure = "";
  const client = new RFB(screen, url, { shared: true });
  rfb = client;
  client.scaleViewport = true;
  client.background = "#000";

  client.addEventListener("connect", () => {
    connected = true;
    cover.hidden = true;
    controls.hidden = false;
    client.focus();
    document.dispatchEvent(new CustomEvent("vm-display-state", { detail: { connected } }));
  });
  client.addEventListener("credentialsrequired", () => {
    failure = "This VM's display asks for a password, which the console doesn't support.";
    client.disconnect();
  });
  client.addEventListener("securityfailure", (event) => {
    failure = `The VM's display refused the connection${event.detail.reason ? `: ${event.detail.reason}` : "."}`;
  });
  client.addEventListener("disconnect", () => {
    const wasConnected = connected;
    rfb = null;
    connected = false;
    if (document.fullscreenElement) document.exitFullscreen();
    showCover(
      failure || (wasConnected ? "The display was disconnected." : "Could not connect to the display through the proxy."),
      wasConnected && !failure ? "Reconnect" : "Try again",
    );
    document.dispatchEvent(new CustomEvent("vm-display-state", { detail: { connected } }));
  });
}

// --- typing text into the VM ---------------------------------------------------
// The VM only has a keyboard, so text is sent as key presses on a US layout.

const SHIFT = 0xffe1;
const KEYS = new Map([
  ["\n", ["Enter", 0xff0d, false]],
  ["\t", ["Tab", 0xff09, false]],
  [" ", ["Space", 0x20, false]],
]);
const addKeys = (codes, plain, shifted) =>
  codes.forEach((code, i) => {
    KEYS.set(plain[i], [code, plain.charCodeAt(i), false]);
    KEYS.set(shifted[i], [code, shifted.charCodeAt(i), true]);
  });
const letters = "abcdefghijklmnopqrstuvwxyz";
addKeys([...letters].map((c) => `Key${c.toUpperCase()}`), letters, letters.toUpperCase());
addKeys([..."1234567890"].map((d) => `Digit${d}`), "1234567890", "!@#$%^&*()");
addKeys(
  ["Minus", "Equal", "BracketLeft", "BracketRight", "Backslash", "Semicolon", "Quote", "Backquote", "Comma", "Period", "Slash"],
  "-=[]\\;'`,./",
  "_+{}|:\"~<>?",
);

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let typing = Promise.resolve();

async function typeText(text) {
  const client = rfb;
  const send = async (keysym, code, down) => {
    if (rfb !== client) throw new Error("The display was disconnected while typing.");
    client.sendKey(keysym, code, down);
    await pause(12); // a virtual keyboard only remembers a few key presses at a time
  };
  for (const character of text) {
    const [code, keysym, shift] = KEYS.get(character);
    if (shift) await send(SHIFT, "ShiftLeft", true);
    await send(keysym, code, true);
    await send(keysym, code, false);
    if (shift) await send(SHIFT, "ShiftLeft", false);
  }
}

function startTyping(text) {
  if (!connected) return "Open the display first.";
  text = text.replace(/\r\n?/g, "\n");
  const unknown = [...new Set(text)].filter((character) => !KEYS.has(character));
  if (unknown.length) return `These characters can't be typed: ${unknown.join(" ")}`;
  typing = typing.then(() => typeText(text)).catch((error) => console.warn(error.message));
  rfb.focus();
  return "";
}

typeForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const problem = startTyping(typeForm.elements.text.value);
  const error = typeDialog.querySelector("[data-type-error]");
  error.textContent = problem;
  error.hidden = !problem;
  if (!problem) {
    typeForm.reset();
    typeDialog.close();
    rfb.focus();
  }
});
typeDialog.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => typeDialog.close()));

// The shared folder panel asks for its setup command to be typed.
document.addEventListener("vm-type-text", (event) => {
  if (!startTyping(event.detail.text)) panel.scrollIntoView({ behavior: "smooth", block: "start" });
});

// --- controls ------------------------------------------------------------------

openButton.addEventListener("click", open);
panel.querySelector("[data-disconnect]").addEventListener("click", () => rfb?.disconnect());
panel.querySelector("[data-ctrl-alt-del]").addEventListener("click", () => {
  rfb?.sendCtrlAltDel();
  rfb?.focus();
});
panel.querySelector("[data-type-text]").addEventListener("click", () => typeDialog.showModal());
panel.querySelector("[data-fullscreen]").addEventListener("click", async () => {
  if (document.fullscreenElement) await document.exitFullscreen();
  else await panel.querySelector("[data-frame]").requestFullscreen();
  rfb?.focus();
});

// the launch page sends people here to see their new VM
if (new URLSearchParams(location.search).get("display") === "open") open();
