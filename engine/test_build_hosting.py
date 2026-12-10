"""Tests for how the application is built and hosted: source size, capabilities, dashboards, services and the registrar.

Run with:  python3 -m unittest engine/test_build_hosting.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cutover_discover as cd  # noqa: E402


def make_repo(files: dict[str, str]) -> tuple[tempfile.TemporaryDirectory, cd.Repo]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    for rel, text in files.items():
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
    return tmp, cd.Repo(root)


class SizeTests(unittest.TestCase):
    def test_counts_source_files_and_lines_and_skips_dependencies_and_bundles(self):
        tmp, repo = make_repo({
            "src/app.ts": "a\nb\nc\n",
            "src/no_newline.ts": "x\ny",
            "node_modules/pkg/index.js": "1\n2\n3\n4\n5\n",
            "public/bundle.min.js": "minified\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_size(repo, out)
        self.assertEqual(out["build.size"]["value"], {"files": 2, "lines": 5})


class CapabilityTests(unittest.TestCase):
    def test_capabilities_come_from_the_readme_sections(self):
        out = {"app.purpose": {"value": {"name": "X", "features": ["SIPHON transfers", "Virtuoso", "AI ready", "virtuoso"]},
                               "evidence": ["README.md"]}}
        cd.detect_capabilities(out)
        self.assertEqual(out["build.capabilities"]["value"], {"count": 3, "names": ["SIPHON transfers", "Virtuoso", "AI ready"]})

    def test_no_readme_sections_means_none_named(self):
        out: dict = {}
        cd.detect_capabilities(out)
        self.assertEqual(out["build.capabilities"]["value"], {"count": 0, "names": []})


class DashboardTests(unittest.TestCase):
    def test_pages_named_or_drawing_charts_are_dashboards(self):
        tmp, repo = make_repo({
            "src/pages/sales-dashboard.tsx": "export default function X() { return null; }",
            "web/reports.html": "<script>new Chart(ctx, {});</script>",
            "web/about.html": "<p>No charts here</p>",
            "node_modules/lib/dashboard.js": "x",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_dashboards(repo, out)
        self.assertEqual(out["ui.dashboards"]["value"]["count"], 2)
        self.assertEqual(out["ui.dashboards"]["value"]["names"], ["Sales dashboard", "Reports"])


class ServiceTests(unittest.TestCase):
    def test_services_are_found_in_code_and_config_but_not_in_prose(self):
        tmp, repo = make_repo({
            "wrangler.toml": 'name = "api"\n',
            ".github/workflows/ci.yml": "on: push\n",
            "src/mail.ts": 'import { Resend } from "resend";\n',
            "README.md": "We use Resend and Supabase for everything.\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_services(repo, out)
        services = out["hosting.services"]["value"]
        self.assertIn("Cloudflare (1 file)", services["Hosting"])
        self.assertIn("GitHub (source code and Actions) (1 file)", services["Hosting"])
        self.assertIn("Resend (1 file)", services["Email"])
        self.assertNotIn("Supabase (1 file)", services.get("Database", []))

    def test_nothing_found_means_no_services_fact(self):
        tmp, repo = make_repo({"src/plain.py": "print('hi')\n"})
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_services(repo, out)
        self.assertNotIn("hosting.services", out)


class RegistrarTests(unittest.TestCase):
    def test_lookup_is_off_by_default_and_nothing_is_queried(self):
        tmp, repo = make_repo({"CNAME": "app.example-clinic.com\n"})
        self.addCleanup(tmp.cleanup)
        original = cd.name_servers
        cd.name_servers = lambda domain: self.fail("the registrar must not be looked up by default")
        self.addCleanup(lambda: setattr(cd, "name_servers", original))
        out: dict = {}
        cd.detect_registrar(repo, out, lookup=False)
        self.assertEqual(out["hosting.domain"]["value"], {"domain": "example-clinic.com", "registrar": "not looked up"})

    def test_lookup_on_reads_the_name_servers_and_names_the_registrar(self):
        tmp, repo = make_repo({"CNAME": "app.example-clinic.com\n"})
        self.addCleanup(tmp.cleanup)
        original = cd.name_servers
        cd.name_servers = lambda domain: ["ns1.domaincontrol.com", "ns2.domaincontrol.com"]
        self.addCleanup(lambda: setattr(cd, "name_servers", original))
        out: dict = {}
        cd.detect_registrar(repo, out, lookup=True)
        self.assertEqual(out["hosting.domain"]["value"]["registrar"], "GoDaddy")

    def test_no_domain_in_the_code_means_no_lookup(self):
        tmp, repo = make_repo({"src/app.py": "print('hi')\n"})
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_registrar(repo, out, lookup=True)
        self.assertIsNone(out["hosting.domain"]["value"])


class SqlTableNameTests(unittest.TestCase):
    def test_a_schema_prefix_is_skipped_so_the_table_is_named(self):
        tmp, repo = make_repo({
            "db/schema.sql": "CREATE TABLE public.visits (id int);\n"
                             "create table if not exists [dbo].[orders] (id int);\n"
                             "CREATE TABLE plain_name (id int);\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_data(repo, out)
        self.assertEqual(out["data.tables"]["value"]["names"], ["orders", "plain_name", "visits"])


class ApiWorkerAgentTests(unittest.TestCase):
    def test_routes_from_several_frameworks_are_counted_once_each(self):
        tmp, repo = make_repo({
            "src/server.ts": "app.get('/api/visits', h);\napp.post('/api/visits', h);\n",
            "api/main.py": "@app.get('/items')\ndef items(): pass\n",
            "src/Controller.java": '@GetMapping("/patients")\n@RequestMapping(value = "/admin")\n',
            "src/Api.cs": '[HttpPost("orders")]\n',
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_apis(repo, out)
        names = out["build.apis"]["value"]["names"]
        self.assertEqual(out["build.apis"]["value"]["count"], 6)
        self.assertIn("GET /api/visits", names)
        self.assertIn("POST orders", names)
        self.assertIn("ANY /admin", names)

    def test_workers_count_jobs_queues_and_cloudflare_crons(self):
        tmp, repo = make_repo({
            "wrangler.toml": '[triggers]\ncrons = ["17 3 * * *", "0 * * * *"]\n',
            "src/jobs.java": "@Scheduled(cron = \"0 0 * * *\")\nvoid run() {}\n",
            "src/listen.java": '@KafkaListener(topics = "x")\nvoid on() {}\n',
            "README.md": "@Scheduled is mentioned here\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_workers(repo, out)
        value = out["build.workers"]["value"]
        self.assertEqual(value["by_kind"]["Scheduled job (Cloudflare cron)"], 2)
        self.assertEqual(value["by_kind"]["Scheduled job"], 1)
        self.assertEqual(value["by_kind"]["Queue consumer"], 1)
        self.assertEqual(value["count"], 4)

    def test_ai_calls_and_named_agents_are_counted_separately(self):
        tmp, repo = make_repo({
            "src/ai.py": "client.chat.completions.create(model='m')\nclass TransferAgent:\n    pass\n",
            "src/ua.ts": "const userAgent = req.headers['user-agent'];\n",
            "db/schema.sql": "create table public.claim_agent_runs (id int);\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_ai_agents(repo, out)
        self.assertEqual(out["build.ai_call_sites"]["value"], {"count": 1, "files": 1})
        self.assertEqual(out["build.ai_agents"]["value"]["names"], ["claim_agent_runs", "TransferAgent"])


class PagePreviewTests(unittest.TestCase):
    def test_an_app_shell_with_no_text_is_marked_scripted(self):
        shell = '<!doctype html><html><head><script type="module" src="/a.js"></script></head><body><div id="root"></div></body></html>'
        self.assertEqual(cd.page_preview(shell)["kind"], "scripted")

    def test_a_page_with_text_is_still_static(self):
        page = "<html><body><h1>Visits</h1><p>Book a visit.</p></body></html>"
        self.assertEqual(cd.page_preview(page)["kind"], "static")


if __name__ == "__main__":
    unittest.main()
