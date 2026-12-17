// Loads a page (console or inspector) as served: its index.html, then its app.js run in
// a jsdom window, with fetch answered from a table instead of a server (QA-011).
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src", "memory_layer");

// routes: { "GET /path": body | (request) => body }; a missing route answers 404.
export function loadPage(page, { routes = {}, storage = {} } = {}) {
  const html = readFileSync(join(ROOT, page, "index.html"), "utf8")
    .replace(/<script src="[^"]+" defer><\/script>/, ""); // added below, once shimmed
  // Only this page's own script runs (none other is in index.html), from this repo.
  const dom = new JSDOM(html, { url: "http://localhost/", runScripts: "dangerously", pretendToBeVisual: true });
  const { window } = dom;
  shim(window);
  for (const [key, value] of Object.entries(storage)) window.localStorage.setItem(key, value);
  const calls = [];
  window.fetch = async (path, init = {}) => {
    const method = init.method || "GET";
    const url = new URL(path, "http://localhost/");
    calls.push({ method, path: url.pathname + url.search });
    const route = routes[`${method} ${url.pathname}`];
    if (route === undefined) return response(window, 404, { detail: "not found" });
    const body = typeof route === "function" ? route({ method, url, init }) : route;
    return response(window, 200, body);
  };
  // As a script element, not eval: strict-mode eval would keep its functions private.
  const script = window.document.createElement("script");
  script.textContent = readFileSync(join(ROOT, page, "app.js"), "utf8");
  window.document.body.append(script);
  window.document.dispatchEvent(new window.Event("DOMContentLoaded"));
  return { window, document: window.document, calls, run: (code) => window.eval(code) };
}

function response(window, status, body) {
  return {
    ok: status < 400,
    status,
    statusText: status < 400 ? "OK" : "Not Found",
    headers: new window.Headers(),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

// What jsdom leaves out and the pages use.
function shim(window) {
  const proto = window.HTMLDialogElement.prototype;
  if (!proto.showModal) {
    proto.showModal = function () { this.setAttribute("open", ""); };
    proto.show = proto.showModal;
    proto.close = function () {
      if (!this.hasAttribute("open")) return;
      this.removeAttribute("open");
      this.dispatchEvent(new window.Event("close"));
    };
  }
  if (!("open" in proto)) {
    Object.defineProperty(proto, "open", { get() { return this.hasAttribute("open"); } });
  }
  window.Element.prototype.scrollIntoView ??= () => {};
  window.CSS ??= {};
  window.CSS.escape ??= (value) => String(value).replace(/[^\w-]/g, (c) => `\\${c}`);
  window.matchMedia ??= () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  window.setInterval = () => 0; // no polling during a test
}

export const tick = (window, ms = 0) => new Promise((resolve) => window.setTimeout(resolve, ms));

export function key(window, target, name, extra = {}) {
  const event = new window.KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true, ...extra });
  target.dispatchEvent(event);
  return event;
}
