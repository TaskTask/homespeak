// The firmware's UI in a browser page (or Node): draws what the NSPanel Lovelace UI add-on sends to a
// nightstand-screen panel exactly as the panel does, with the firmware's own LVGL code built by
// tools/web/build.sh. See tools/web/README.md.
//
//   import { createScreen, boardForScreen } from "./nightstand-ui.js";
//   const screen = await createScreen("crowpanel-7");
//   screen.feed(["pageType~cardData", "entityUpd~...", "sectionUpd~..."]);
//   screen.draw(canvas);   // the canvas becomes the panel's size (800x480 here)

// Boards (core/screen.h kBoardName): the build drawing their geometry and the icon font they embed.
export const BOARDS = {
  "sunton-4.3": { label: "Sunton 4.3\" (800×480)", geometry: "800x480", icons: "mdi.ttf" },
  "crowpanel-7": { label: "Elecrow CrowPanel 7.0 (800×480)", geometry: "800x480", icons: "mdi_subset.ttf" },
  "waveshare-7b": { label: "Waveshare 7B (1024×600)", geometry: "1024x600", icons: "mdi.ttf" },
  // The Raspberry Pi screen app (homespeak-hardware src/linux) draws the 7B's geometry with the full icon font.
  "rpi-hdmi-1024x600": { label: "Raspberry Pi screen (1024×600)", geometry: "1024x600", icons: "mdi.ttf" },
};

// The boards whose panel is `screen` ("800x480", as the startup event's screen= says).
export function boardsForScreen(screen) {
  return Object.keys(BOARDS).filter((b) => BOARDS[b].geometry === String(screen || "").trim());
}

// The board for a device's startup announce: its board= when it sends one, else the only board with
// that screen size, else null (800x480 is either the 4.3" or the CrowPanel).
export function boardForScreen(screen, board) {
  if (board && BOARDS[board]) return board;
  const boards = boardsForScreen(screen);
  return boards.length === 1 ? boards[0] : null;
}

const base = new URL(".", import.meta.url);
const fontCache = new Map();

async function fetchBytes(name) {
  if (!fontCache.has(name)) {
    const url = new URL(name, base);
    fontCache.set(name, (async () => {
      if (url.protocol === "file:") {
        const { readFile } = await import("node:fs/promises");
        return new Uint8Array(await readFile(url));
      }
      const response = await fetch(url);
      if (!response.ok) throw new Error(`${name}: HTTP ${response.status}`);
      return new Uint8Array(await response.arrayBuffer());
    })());
  }
  return fontCache.get(name);
}

class Screen {
  constructor(board, module) {
    this.board = board;
    this.m = module;
    this.width = module._ns_width();
    this.height = module._ns_height();
  }

  _string(text, fn) {
    const ptr = this.m.stringToNewUTF8(String(text));
    try {
      return fn(ptr);
    } finally {
      this.m._free(ptr);
    }
  }

  // Forget everything the add-on sent, like a reboot (the startup page until a page arrives).
  reset() {
    this.m._ns_reset();
    return this;
  }

  // One payload or a list, each as on cmnd/<panel>/CustomSend ("pageType~cardGrid", "entityUpd~...").
  feed(payloads) {
    for (const p of Array.isArray(payloads) ? payloads : [payloads]) {
      this._string(p, (ptr) => this.m._ns_feed(ptr));
    }
    return this;
  }

  // The panel opens a detail popup itself (popupLight, popupShutter), as a tap on an item does.
  openDetail(page, entity) {
    this._string(page, (p) => this._string(entity, (e) => this.m._ns_open_detail(p, e)));
    return this;
  }

  // A doorbell camera frame (a baseline JPEG, Uint8Array) for the doorbell page (pageType~cardDoorbell).
  // Returns true when it was drawn.
  image(jpeg) {
    const bytes = jpeg instanceof Uint8Array ? jpeg : new Uint8Array(jpeg);
    const ptr = this.m._malloc(bytes.length);
    try {
      this.m.HEAPU8.set(bytes, ptr);
      return this.m._ns_image(ptr, bytes.length) === 1;
    } finally {
      this.m._free(ptr);
    }
  }

  // Lets `ms` of panel time pass (timers, animations, a touch's gesture).
  advance(ms) {
    this.m._ns_advance(ms | 0);
    return this;
  }

  // The current frame as RGBA bytes (width * height * 4), a copy.
  pixels() {
    const ptr = this.m._ns_frame();
    return this.m.HEAPU8.slice(ptr, ptr + this.width * this.height * 4);
  }

  // Draws the frame on a canvas, sized to the panel (scale it with CSS).
  draw(canvas) {
    if (canvas.width !== this.width) canvas.width = this.width;
    if (canvas.height !== this.height) canvas.height = this.height;
    const image = new ImageData(new Uint8ClampedArray(this.pixels().buffer), this.width, this.height);
    canvas.getContext("2d").putImageData(image, 0, 0);
    return this;
  }

  // A finger at panel pixel (x, y), or lifted (pressed false). Call advance() to let the UI see it.
  touch(x, y, pressed) {
    this.m._ns_touch(x | 0, y | 0, pressed ? 1 : 0);
    return this;
  }

  // A tap at (x, y): press, hold briefly, release. Returns the events the UI sent.
  tap(x, y) {
    this.touch(x, y, true).advance(60).touch(x, y, false).advance(60);
    return this.events();
  }

  // Events the UI sent to the add-on since the last call ("event,buttonPress2,navigate.x,button", ...).
  events() {
    return this.m.UTF8ToString(this.m._ns_events()).split("\n").filter(Boolean);
  }

  // Text on the shown page that does not show in full (cut off, off screen, covered); [] when clean.
  lint() {
    return this.m.UTF8ToString(this.m._ns_lint()).split("\n").filter(Boolean);
  }
}

// A new panel of `board` (a key of BOARDS), showing the startup page. Each screen has its own instance.
export async function createScreen(board) {
  const info = BOARDS[board];
  if (!info) throw new Error(`Unknown board ${board}`);
  const [{ default: factory }, regular, medium, icons, brand] = await Promise.all([
    import(new URL(`nightstand-ui-${info.geometry}.mjs`, base).href),
    fetchBytes("fonts/roboto_regular.ttf"),
    fetchBytes("fonts/roboto_medium.ttf"),
    fetchBytes(`fonts/${info.icons}`),
    // Optional: a copy of the build from before the wordmark font draws it in Roboto Medium instead.
    fetchBytes("fonts/brand_wordmark.ttf").catch(() => null),
  ]);
  const module = await factory();
  [regular, medium, icons, brand].forEach((bytes, face) => {
    if (!bytes) return;
    const ptr = module._malloc(bytes.length);  // kept for the life of the screen: the fonts read from it
    module.HEAPU8.set(bytes, ptr);
    module._ns_set_font(face, ptr, bytes.length);
  });
  module._ns_init();
  return new Screen(board, module);
}
