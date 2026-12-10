// Run: node --test service/app/test/page-preview.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("a page drawn by a script says so, instead of showing a blank frame", () => {
  assert.ok(html.includes('pg.kind === "scripted" && !names.length'), "the scripted page branch is there");
  assert.ok(html.includes("A script in the browser draws this page"), "the explanation is shown");
  assert.ok(html.includes('!names.length && !previewHasText(pg.tree)'), "a scripted page with component text is drawn, not blank");
  assert.ok(html.includes('${scripted} drawn by script'), "the chip counts scripted pages");
});

test("a preview with only empty boxes counts as no preview", () => {
  const fn = html.slice(html.indexOf("  function previewHasText"), html.indexOf("  function pageSrcdoc"));
  const previewHasText = new Function(fn + "; return previewHasText;")();
  assert.equal(previewHasText([{ tag: "div", children: [] }]), false);
  assert.equal(previewHasText([{ tag: "div", children: [{ tag: "p", children: ["Hello"] }] }]), true);
  assert.equal(previewHasText(undefined), false);
});
