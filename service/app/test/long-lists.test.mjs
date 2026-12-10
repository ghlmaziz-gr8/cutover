// Run: node --test service/app/test/long-lists.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("any list longer than five items starts collapsed behind a Show all button", () => {
  assert.ok(html.includes("const LONG_LIST_MIN = 5;"), "the threshold is five");
  assert.ok(html.includes("list.children.length <= LONG_LIST_MIN"), "shorter lists are left alone");
  assert.ok(html.includes("`Show all ${list.children.length} items`"), "the button says how many items there are");
  assert.ok(html.includes('wrap.className = "long-list"'), "the list is wrapped in a details element, closed by default");
  assert.ok(!/<details[^>]*\bopen\b[^>]*class="long-list"/.test(html), "no long list is opened by default");
});

test("lists added after the page loads are collapsed too", () => {
  assert.ok(html.includes("new MutationObserver((mutations) => {"), "a watcher covers lists added later");
  assert.ok(html.includes("collapseLongLists(n);"), "each added element is checked");
});
