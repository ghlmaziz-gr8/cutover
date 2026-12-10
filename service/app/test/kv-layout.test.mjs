// Run: node --test service/app/test/kv-layout.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("key-value rows give the value its share of the card, not one narrow column", () => {
  assert.ok(html.includes(".kv{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr)"), "the value column can shrink to content");
  assert.ok(!/\.kv\{display:grid;grid-template-columns:auto 1fr/.test(html), "the auto label column is gone");
  assert.ok(html.includes("@media (max-width:520px){.kv{grid-template-columns:minmax(0,1fr)}"), "narrow cards stack label above value");
});
