// The console's keyboard, focus and screen-reader behaviour, run in jsdom (QA-011).
import assert from "node:assert/strict";
import { test } from "node:test";
import { key, loadPage, tick } from "./harness.js";

const MEMORY = {
  id: "11111111-1111-1111-1111-111111111111",
  text: "Asha moved to Pune.",
  status: "active",
  trust: "user",
  kind: "fact",
  user_id: "asha",
  agent_id: null,
  session_id: null,
  version: 1,
  confidence: 0.9,
  entities: [],
  metadata: {},
  created_at: "2026-12-01T10:00:00Z",
  access_count: 0,
};
const EXPLAIN = { memory: MEMORY, sources: [], conflicts: [], next_versions: [], previous_version: null, created_by: null, last_ranking: null };
const HISTORY = { versions: [{ id: MEMORY.id, version: 1, status: "active", text: MEMORY.text, created_at: MEMORY.created_at }], audit: [] };
const routes = {
  [`GET /memories/${MEMORY.id}/explain`]: EXPLAIN,
  [`GET /memories/${MEMORY.id}/history`]: HISTORY,
};

function signedIn(page) {
  page.document.getElementById("gate").hidden = true;
  page.document.getElementById("app").hidden = false;
}

test("an error stays on screen and is announced; a confirmation is a status", () => {
  const page = loadPage("console");
  page.run(`toast("Couldn't save.", true)`);
  const box = page.document.getElementById("toast");
  assert.equal(box.getAttribute("role"), "alert");
  assert.equal(box.hidden, false);
  const close = box.querySelector("button");
  assert.ok(close, "an error has a Close button");
  close.click();
  assert.equal(box.hidden, true);

  page.run(`toast("Saved.")`);
  assert.equal(box.getAttribute("role"), "status");
  assert.equal(box.querySelector("button"), null);
});

test("single-key shortcuts can be turned off, Ctrl K still works", () => {
  const on = loadPage("console");
  signedIn(on);
  key(on.window, on.document.body, "?");
  assert.equal(on.document.getElementById("modal").open, true, "? opens the shortcuts list");

  const off = loadPage("console", { storage: { mr_shortcuts: "off" } });
  signedIn(off);
  key(off.window, off.document.body, "?");
  assert.equal(off.document.getElementById("modal").open, false, "? does nothing when off");
  key(off.window, off.document.body, "k", { ctrlKey: true });
  assert.equal(off.document.getElementById("palette").open, true, "Ctrl K still opens the palette");
});

test("the shortcuts dialog's checkbox saves the choice", () => {
  const page = loadPage("console");
  signedIn(page);
  page.run("showHelp()");
  const box = page.document.getElementById("shortcuts-on");
  assert.equal(box.checked, true);
  box.checked = false;
  box.dispatchEvent(new page.window.Event("change"));
  assert.equal(page.window.localStorage.getItem("mr_shortcuts"), "off");
});

test("the memory panel takes focus and gives it back on close", async () => {
  const page = loadPage("console", { routes });
  signedIn(page);
  const opener = page.document.createElement("button");
  page.document.body.append(opener);
  opener.focus();
  await page.run(`openMemory(${JSON.stringify(MEMORY.id)})`);
  const drawer = page.document.getElementById("drawer");
  assert.equal(drawer.hidden, false);
  assert.equal(page.document.activeElement, drawer);

  key(page.window, page.document.body, "Escape");
  assert.equal(drawer.hidden, true);
  assert.equal(page.document.activeElement, opener);
});

test("the panel's tabs are a tab list: arrows, Home and End move the selection", async () => {
  const page = loadPage("console", { routes });
  signedIn(page);
  await page.run(`openMemory(${JSON.stringify(MEMORY.id)})`);
  const tabs = [...page.document.querySelectorAll("#drawer-tabs [role=tab]")];
  assert.equal(tabs.length, 5);
  const selected = () => tabs.filter((t) => t.getAttribute("aria-selected") === "true").map((t) => t.dataset.tab);
  assert.deepEqual(selected(), ["summary"]);
  assert.deepEqual(tabs.map((t) => t.tabIndex), [0, -1, -1, -1, -1], "one tab stop");
  for (const tab of tabs) assert.equal(tab.getAttribute("aria-controls"), "drawer-body");

  key(page.window, tabs[0], "ArrowRight");
  assert.deepEqual(selected(), ["sources"]);
  assert.equal(page.document.getElementById("drawer-body").getAttribute("aria-labelledby"), "drawer-tab-sources");
  key(page.window, tabs[1], "End");
  assert.deepEqual(selected(), ["audit"]);
  key(page.window, tabs[4], "Home");
  assert.deepEqual(selected(), ["summary"]);
  key(page.window, tabs[0], "ArrowLeft");
  assert.deepEqual(selected(), ["audit"], "Left on the first tab wraps to the last");
  assert.equal(page.document.activeElement, tabs[4], "focus follows the selection");
});

test("a memory that can't load says so to a screen reader", async () => {
  const page = loadPage("console"); // no routes: the API answers 404
  signedIn(page);
  await page.run(`openMemory(${JSON.stringify(MEMORY.id)})`);
  await tick(page.window);
  const alert = page.document.querySelector("#drawer-body [role=alert]");
  assert.ok(alert, "the failure is an alert");
});

test("Enter and Space activate a clickable row; other keys don't", () => {
  const page = loadPage("console");
  let runs = 0;
  page.window.__ran = () => runs++;
  page.run(`window.__row = el("tr", { tabindex: 0, onkeydown: activate(() => window.__ran()) })`);
  const row = page.window.__row;
  assert.equal(key(page.window, row, "Enter").defaultPrevented, true);
  key(page.window, row, " ");
  key(page.window, row, "a");
  assert.equal(runs, 2);
});

test("memory text is never parsed as HTML", () => {
  const page = loadPage("console");
  page.run(`window.__node = el("p", {}, "<img src=x onerror=alert(1)>")`);
  assert.equal(page.window.__node.querySelector("img"), null);
  assert.equal(page.window.__node.textContent, "<img src=x onerror=alert(1)>");
});
