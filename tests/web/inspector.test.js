// The inspector's view tabs and its announced result count, run in jsdom (QA-011).
import assert from "node:assert/strict";
import { test } from "node:test";
import { loadPage } from "./harness.js";

test("the active view is marked for assistive technology", () => {
  const page = loadPage("inspector");
  page.run(`switchTab("documents", false)`);
  const current = [...page.document.querySelectorAll("#tabs button[aria-current=page]")];
  assert.deepEqual(current.map((b) => b.dataset.tab), ["documents"]);
  page.run(`switchTab("memories", false)`);
  const now = [...page.document.querySelectorAll("#tabs button[aria-current=page]")];
  assert.deepEqual(now.map((b) => b.dataset.tab), ["memories"]);
});

test("a search's result count is announced", () => {
  const page = loadPage("inspector");
  page.run(`renderList({ hits: [], chunks: [] })`);
  const announce = page.document.getElementById("announce");
  assert.equal(announce.getAttribute("aria-live"), "polite");
  assert.equal(announce.textContent, "0 memories");
});
