// Run: node --test service/app/test/review-cards.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const start = html.indexOf("  function summaryRows(shown, role) {");
const end = html.indexOf("  // Three summary cards from the demo", start);
assert.ok(start > 0 && end > start, "summaryRows is in the page");
// sees() is the page's own role rule; here only the two roles the tests use.
const sandbox = { sees: (role, cat) => role === "platform_engineer" || (role === "security_officer" && cat === "security") };
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end).replace("  function summaryRows", "function summaryRows"), sandbox);
const summaryRows = sandbox.summaryRows;
const f = (value) => ({ value, confidence: "verified" });

test("the application facts sit on What it is, and the hosting fact on How it is hosted", () => {
  const out = summaryRows({
    "app.purpose": f({ name: "ManageIt", summary: "Clinic scheduling" }),
    "runtime.java": f("11"),
    "ui.endpoints": f({ endpoint_annotations: 41, controllers: 6 }),
    "ui.client_facing": f("yes"),
    "infrastructure.as_code": f({ terraform: 3 }),
  }, "platform_engineer");
  const labels = out.app.map((r) => r[0]);
  assert.equal(JSON.stringify(labels), JSON.stringify(["Name", "Purpose", "Runtime", "Entry points", "Client-facing"]));
  assert.equal(JSON.stringify(out.hosting), JSON.stringify([["Infrastructure as code", "3 files"]]));
  assert.ok(!labels.includes("Hosting"), "the duplicate Hosting row is gone");
});

test("with one database type, only the quantity of databases is shown", () => {
  const out = summaryRows({
    "legacy.databases": f([
      "Microsoft Access (tier 1): db/a.mdb (by file signature)",
      "Microsoft Access (tier 1): db/b.mdb (by file signature)",
    ]),
  }, "platform_engineer");
  assert.equal(JSON.stringify(out.data), JSON.stringify([["Databases found", "2"]]));
});

test("with several database types, the quantity and the types are both shown", () => {
  const out = summaryRows({
    "legacy.databases": f([
      "Microsoft Access (tier 1): db/a.mdb (by file signature)",
      "SQLite (tier 1): data/app.db (by file signature)",
      "SQLite (tier 1): data/cache.db (by file signature)",
    ]),
  }, "platform_engineer");
  assert.equal(JSON.stringify(out.data), JSON.stringify([
    ["Databases found", "3"],
    ["Database types", "2 types: Microsoft Access, SQLite"],
  ]));
});

test("an unidentified .db file counts as a database but not as a type", () => {
  const out = summaryRows({
    "legacy.databases": f([
      "Microsoft Access (tier 1): db/a.mdb (by file signature)",
      "Unrecognised .db file (tier 3): x/y.db (not identified; contents not read)",
    ]),
  }, "platform_engineer");
  assert.equal(JSON.stringify(out.data), JSON.stringify([["Databases found", "2"]]));
});

test("a role that cannot see the data gets no database rows", () => {
  const out = summaryRows({ "legacy.databases": f(["Microsoft Access (tier 1): a.mdb (x)"]) }, "security_officer");
  assert.equal(out.data.length, 0);
});

test("the What it is row shows the number of roles, and the names stay in the findings", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.includes('item.id === "security.roles" && Array.isArray(item.value)'));
  assert.ok(html.includes("The names stay in \"Show findings\"."));
});

test("the names under Show the names are a bulleted list, one name per bullet", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.includes('list.className = "ds-names-list";'));
  assert.ok(html.includes("for (const n of item.value.names) list.appendChild(el(\"li\", n));"));
  assert.ok(html.includes("list-style:disc"));
});

test("lists and multi-part objects are shown as bullets, and single values stay as text", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.includes("function valueNode(v, depth = 0)"));
  assert.ok(html.includes('ul.className = "vlist";'));
  assert.ok(html.includes("const value = el(\"span\", null, \"kv-value\");"));
  assert.ok(html.includes("value.appendChild(item.id === \"security.roles\" ? document.createTextNode(kvValue(item)) : valueNode(v));"));
  assert.ok(html.includes('summaryBox.appendChild(valueNode(summary));'));
  assert.ok(html.includes(".vlist{list-style:disc"));
});

test("a list value gets the full width of its card, with its label above it", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.includes('kv.append(el("span", item.title, "kv-label kv-wide"));'));
  assert.ok(html.includes(".kv-wide{grid-column:1 / -1}"));
});

test("on the findings page, Data structure comes before the History card", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.indexOf("// Data structure: counts of tables") < html.indexOf("// Age and history: the origin comes from"));
});

test("the target language card is drawn under the approach, with the options from the server", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.ok(html.includes('<div class="card" id="targetCard" hidden'));
  assert.ok(html.includes("function renderTarget(row)"));
  assert.ok(html.includes("renderTarget(cur);"));
  assert.ok(html.includes("row.target_options || []).filter((o) => o.approaches.includes(row.modern_template))"));
  assert.ok(html.includes("/target/approve`"));
  assert.ok(html.includes("`/api/analyses/${row.id}/target`"));
});

test("the header counts the analysis steps only, and shows the estimate once the analysis runs", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  const start = html.indexOf("  const STAGES = [");
  const block = html.slice(start, html.indexOf("];", start) + 2);
  assert.ok(!block.includes("s-login") && !block.includes("s-role"), "sign in and the role are not counted");
  const weights = [...block.matchAll(/w: (\d+)/g)].map((m) => Number(m[1]));
  assert.equal(weights.reduce((a, b) => a + b, 0), 100, "the weights add up to 100");
  assert.ok(html.includes('const ETA_FROM = "s-run";'));
  assert.ok(html.includes("idx >= etaStart ? etaFrom(idx) : \"\""));
});

test("each screen's own step label matches the header: Name is step 1 of 7, through Advance with Cutover as step 6, and Modernization as step 7", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  const label = (id) => { const i = html.indexOf(`id="${id}"`); return html.slice(i, html.indexOf("</p>", i)).match(/eyebrow">([^<]+)/)[1]; };
  assert.equal(label("s-name"), "Step 1 of 7");
  assert.equal(label("s-connect"), "Step 2 of 7");
  assert.equal(label("s-rules"), "Step 3 of 7");
  assert.equal(label("s-run"), "Step 4 of 7");
  assert.equal(label("s-review"), "Step 5 of 7");
  assert.equal(label("s-next"), "Step 6 of 7");
  assert.equal(label("s-deeper"), "Step 7 of 7");
});

test("How it is built, the hosting services and the dashboards show their counts and names", () => {
  const out = summaryRows({
    "build.size": f({ files: 12, lines: 3456 }),
    "build.capabilities": f({ count: 2, names: ["SIPHON transfers", "Virtuoso"] }),
    "hosting.services": f({ Hosting: ["Cloudflare (2 files)"], AI: ["OpenAI (1 file)"] }),
    "hosting.domain": f({ domain: "example.com", registrar: "GoDaddy" }),
    "ui.dashboards": f({ count: 2, names: ["Sales dashboard", "Reports"] }),
  }, "platform_engineer");
  assert.equal(JSON.stringify(out.build), JSON.stringify([["Source files", "12 files, 3,456 lines of code"], ["Capabilities (2)", ["SIPHON transfers", "Virtuoso"]]]));
  assert.equal(JSON.stringify(out.hosting), JSON.stringify([["Hosting (1)", ["Cloudflare (2 files)"]], ["AI (1)", ["OpenAI (1 file)"]], ["Domain", "example.com (registrar: GoDaddy)"]]));
  assert.equal(JSON.stringify(out.data), JSON.stringify([["Dashboards", "2"], ["Dashboard names (2)", ["Sales dashboard", "Reports"]]]));
});

test("the APIs, background workers and AI agents show their counts on How it is built", () => {
  const out = summaryRows({
    "build.apis": f({ count: 2, names: ["GET /api/visits", "POST /api/visits"] }),
    "build.workers": f({ count: 3, names: ["Scheduled job: src/jobs.ts", "Queue consumer: src/q.ts"], by_kind: {} }),
    "build.ai_call_sites": f({ count: 4, files: 2 }),
    "build.ai_agents": f({ count: 1, names: ["TransferAgent"] }),
  }, "platform_engineer");
  assert.equal(JSON.stringify(out.build), JSON.stringify([
    ["APIs (2)", ["GET /api/visits", "POST /api/visits"]],
    ["Background workers (3)", ["Scheduled job: src/jobs.ts", "Queue consumer: src/q.ts"]],
    ["AI model calls", "4 in 2 files"],
    ["AI agents (1)", ["TransferAgent"]],
  ]));
});

test("edge functions, programs, email, personal data and feature names show on their cards as lists", () => {
  const out = summaryRows({
    "build.edge_functions": f({ count: 1, names: ["transfer-worker (Supabase)"], shared: ["_shared (Supabase)"] }),
    "build.programs": f({ count: 1, names: ["agent (Node program, polls for work over outbound HTTPS)"] }),
    "build.capability_names": f({ count: 1, names: ["Vede (5 places in the code)"] }),
    "build.email": f({ count: 1, providers: ["Resend"], senders: ["supabase/functions/transfer-worker/index.ts via Resend (sender from MAIL_FROM)"] }),
    "data.personal": f({ count: 1, tables: [{ table: "messages", columns: ["sender_email"] }], audit_tables: ["audit_events"], sign_in_accounts: true }),
  }, "platform_engineer");
  assert.ok(out.build.some((r) => r[0] === "Edge functions (1)" && r[1][0] === "transfer-worker (Supabase)"));
  assert.ok(out.build.some((r) => r[0] === "Shared code (1)" && r[1][0] === "_shared (Supabase)"));
  assert.ok(out.build.some((r) => r[0] === "Separate programs (1)" && r[1][0].includes("polls for work")));
  assert.ok(out.build.some((r) => r[0] === "Feature names found in the code (1)" && r[1][0].includes("Vede")));
  assert.ok(out.hosting.some((r) => r[0] === "Email delivery (1)" && r[1][0].includes("Resend")));
  assert.ok(out.hosting.some((r) => r[0] === "Mail providers" && r[1] === "Resend"));
  assert.ok(out.data.some((r) => r[0] === "Personal data (1 tables)" && r[1][0] === "messages (sender_email)"));
  assert.ok(out.data.some((r) => r[0] === "Sign-in accounts"));
  assert.ok(out.data.some((r) => r[0] === "Audit and usage tables (1)" && r[1][0] === "audit_events"));
});
