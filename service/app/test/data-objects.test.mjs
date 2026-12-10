// Run: node --test service/app/test/data-objects.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("the data card lists every table and the other objects, each category with its own icon", () => {
  const start = html.indexOf('const DS_ICON = { table:');
  const body = html.slice(start, html.indexOf('details.appendChild(body);', start));
  assert.ok(start > 0, "the icons are defined");
  for (const key of ["table", "view", "procedure", "function", "migration", "dialect"]) {
    assert.ok(body.includes(`{ key: "${key}"`), `the ${key} group is listed`);
  }
  assert.ok(body.includes("mergeNames(codeTables && codeTables.names, usedInCode && usedInCode.names, entities && entities.table_names)"),
    "tables from the scripts, the code and the entity mappings are merged");
  assert.ok(body.includes('li.appendChild(el("span", DS_ICON[g.key], "ds-icon"))'), "each name has its category icon");
});
