import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { MemoryLayer } from "../src/index.ts";

// Compiled to build-test/test/, so the README is two levels up.
const README = readFileSync(new URL("../../README.md", import.meta.url), "utf8");

test("README's Methods list matches the client's methods", () => {
  const section = README.split("## Methods")[1]!.split("Errors are")[0]!;
  const listed = new Set([...section.matchAll(/`(\w+)`/g)].map((m) => m[1]!));
  const methods = new Set(
    Object.getOwnPropertyNames(MemoryLayer.prototype).filter((n) => n !== "constructor" && n !== "request"), // request: TypeScript-private
  );
  const options = new Set(["observedAt", "turnsK", "chunksK", "includeSources", "asOf", "validAt", "trust", "includeQuarantined", "where", "documentIds", "forget", "data", "filename", "contentType"]); // add's and search's options, listed alongside
  const notMethods = [...listed].filter((n) => !methods.has(n) && !options.has(n));
  const unlisted = [...methods].filter((n) => !listed.has(n));
  assert.deepEqual(notMethods, [], `clients/typescript/README.md lists ${notMethods}, which MemoryLayer doesn't have`);
  assert.deepEqual(unlisted, [], `add ${unlisted} to the Methods list in clients/typescript/README.md`);
});
