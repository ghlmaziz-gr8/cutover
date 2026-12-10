// Run: node --test service/app/test/screen-zoom.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("each drawn screen has an Enlarge button that opens it full size", () => {
  assert.ok(html.includes('el("button", "Enlarge", "ghost small-btn")'), "the Enlarge button is on each screen");
  assert.ok(html.includes("function openScreenZoom(sc)"), "the enlarge view is defined");
  assert.ok(html.includes('frame.setAttribute("sandbox", "")'), "the enlarged screen keeps the sandbox");
});

test("the enlarged view closes with its button, a click on the dark area or Escape", () => {
  const start = html.indexOf("function openScreenZoom(sc)");
  const body = html.slice(start, html.indexOf("A screen drawn by the model, as a PNG", start));
  assert.ok(body.includes('e.key === "Escape"'), "Escape closes it");
  assert.ok(body.includes("e.target === overlay"), "a click on the dark area closes it");
  assert.ok(body.includes("document.removeEventListener(\"keydown\", onKey)"), "the key listener is removed on close");
});
