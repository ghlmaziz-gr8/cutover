"""Tests for the discovery engine, run against the synthetic answer-key fixture.

Run with:  python3 -m unittest engine/test_discover.py
"""
import datetime as dt
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cutover_discover as cd  # noqa: E402

FIXTURE = HERE.parent / "fixtures" / "synthetic-epic-app"
EXPECTED = json.loads((FIXTURE / "EXPECTED.json").read_text(encoding="utf-8"))
NOW = dt.datetime(2026, 10, 13, tzinfo=dt.timezone.utc)


class FixtureAnswerKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        repo = cd.Repo(FIXTURE)
        cls.report = cd.analyze(repo, FIXTURE, NOW, {"type": "local", "ref": None})
        cls.findings = cls.report["findings"]

    def test_every_expected_value_matches(self):
        for fid, expected in EXPECTED["findings"].items():
            with self.subTest(finding=fid):
                self.assertIn(fid, self.findings, f"engine did not report {fid}")
                self.assertEqual(self.findings[fid]["value"], expected)

    def test_flags_match(self):
        self.assertEqual(sorted(self.report["flags"]), sorted(EXPECTED["flags"]))

    def test_unverified_findings_are_labelled_inferred_or_verified(self):
        for fid, f in self.findings.items():
            with self.subTest(finding=fid):
                self.assertIn(f["confidence"], ("verified", "inferred"))

    def test_no_history_inside_a_parent_repository(self):
        # The fixture sits inside the Cutover repo, so it is not its own repository root.
        self.assertFalse(self.report["history"]["available"])

    def test_patient_identifiers_never_reach_output(self):
        blob = json.dumps(self.report)
        for secret in EXPECTED["must_not_appear"]:
            self.assertNotIn(secret, blob)


class PurposeTests(unittest.TestCase):
    def _purpose(self, files: dict):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text, encoding="utf-8")
            out: dict = {}
            cd.detect_purpose(cd.Repo(root), out)
            return out.get("app.purpose")

    def test_description_comes_from_package_json(self):
        p = self._purpose({"package.json": '{"name": "ward-board", "description": "Shows bed status for wards."}'})
        self.assertEqual(p["value"]["summary"], "Shows bed status for wards.")
        self.assertEqual(p["value"]["name"], "ward-board")
        self.assertEqual(p["value"]["source"], "package.json")

    def test_readme_gives_summary_and_features_but_not_install_steps(self):
        readme = ("# Ward Board\n\n[![build](x.svg)](y)\n\nA live view of bed status across hospital wards, "
                  "updated as nurses record changes.\n\n## Features\n\n- beds\n\n## Installation\n\nrun it\n\n## Roadmap\n")
        p = self._purpose({"README.md": readme})
        self.assertIn("live view of bed status", p["value"]["summary"])
        self.assertEqual(p["value"]["features"], ["Features"])

    def test_no_description_anywhere_means_no_finding(self):
        self.assertIsNone(self._purpose({"src/Main.java": "class Main {}"}))


class HelperTests(unittest.TestCase):
    def test_origin_comes_from_years_in_the_code_not_from_the_upload_date(self):
        from age import origin_estimate
        files = {
            "a.asp": "' Copyright 1997 Acme\n<html></html>",
            "b.asp": "' Created 2001-03-12\n",
            "c.asp": "no year here",
        }
        history = {"available": True, "first_commit": "2026-10-21", "total_commits": 1}
        est = origin_estimate(files, 2026, history)
        self.assertEqual((est["earliest_year"], est["latest_year"], est["files_with_years"]), (1997, 2001, 2))
        self.assertTrue(any("2026-10-21" in line and "not when the application was built" in line for line in est["evidence"]))

    def test_no_years_means_no_origin(self):
        from age import origin_estimate
        est = origin_estimate({"a.asp": "plain"}, 2026, {"available": False})
        self.assertIsNone(est["earliest_year"])
        self.assertEqual(est["confidence"], "none")

    def test_classic_asp_role_checks_are_read_but_assignments_are_not(self):
        import tempfile
        from cutover_discover import Repo, detect_ui
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "admin.asp").write_text(
                'If session("AdminFlag") = "1" then\n'
                'If session("LoginID") = "superuser" then\n'
                'Session("AdminFlag") = rsLogin("AdminFlag")\n'
                'sql = "SELECT * FROM Login WHERE (Login.Adminflag) <> 3"\n', encoding="utf-8")
            out = {}
            detect_ui(Repo(root), out)
        self.assertEqual(out["security.roles"]["value"], [
            "AdminFlag <> 3 (login table)", "AdminFlag = 1 (session)", "superuser (login ID)"])

    def test_source_files_add_languages_that_build_files_miss(self):
        from cutover_discover import add_source_languages
        out = {"stack.languages": {"value": ["none found"]}}
        records = [
            {"path": "a.asp", "language": "Classic ASP", "kind": "text", "format": None},
            {"path": "b.asp", "language": "Classic ASP include", "kind": "text", "format": None},
            {"path": "site.js", "language": None, "kind": "web", "format": "JavaScript"},
            {"path": "Orders.java", "language": "Java and Spring Boot", "kind": "text", "format": None},
        ]
        add_source_languages(records, out)
        self.assertEqual(out["stack.languages"]["value"], ["Classic ASP", "Java/JVM", "JavaScript/TypeScript"])

    def test_a_java_build_file_is_not_named_twice(self):
        from cutover_discover import add_source_languages
        out = {"stack.languages": {"value": ["Java/JVM"]}}
        add_source_languages([{"path": "A.java", "language": "Java and Spring Boot", "kind": "text", "format": None}], out)
        self.assertEqual(out["stack.languages"]["value"], ["Java/JVM"])

    def test_an_empty_result_is_not_a_point(self):
        from cutover_discover import is_point
        self.assertFalse(is_point({"value": ["none found"]}))
        self.assertFalse(is_point({"value": {"count": 0, "names": []}}))
        self.assertFalse(is_point({"value": "not indicated"}))
        self.assertFalse(is_point({"value": []}))
        self.assertTrue(is_point({"value": ["Java/JVM"]}))
        self.assertTrue(is_point({"value": {"count": 1, "names": []}}))

    def test_a_flagged_finding_is_a_point_even_when_empty(self):
        from cutover_discover import is_point
        self.assertTrue(is_point({"value": {"terraform_files": 0}, "severity": "medium"}))

    def test_resolve_url_accepts_owner_name(self):
        self.assertEqual(cd.resolve_url("acme/app"), "https://github.com/acme/app.git")

    def test_resolve_url_rejects_embedded_credentials(self):
        with self.assertRaises(SystemExit):
            cd.resolve_url("https://user:secret@github.com/acme/app.git")

    def test_token_is_redacted_from_errors(self):
        self.assertEqual(cd._redact("failed with ghp_abc123", "ghp_abc123"), "failed with ***")


class PortalTests(unittest.TestCase):
    """The client-facing portal card: screen names from file names, roles from access rules."""

    def _detect(self, files: dict) -> dict:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel, text in files.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            out: dict = {}
            cd.detect_ui(cd.Repo(root), out)
            return out

    def test_screen_names_come_from_template_file_names(self):
        out = self._detect({
            "web/templates/lab-results.html": "<h1>Lab</h1>",
            "web/templates/appointments.html": "<h1>Appt</h1>",
            "web/templates/secure_messages.html": "<h1>Msg</h1>",
        })
        self.assertIn("ui.screen_names", out)
        value = out["ui.screen_names"]["value"]
        self.assertEqual(value["count"], 3)
        self.assertEqual([x["name"] for x in value["screens"]], ["Appointments", "Lab Results", "Secure Messages"])
        self.assertEqual(value["screens"][0]["name"], "Appointments")
        self.assertEqual(value["screens"][0]["path"], "web/templates/appointments.html")
        self.assertEqual(out["ui.screen_names"]["confidence"], "inferred")

    def test_screen_layout_comes_from_the_markup(self):
        out = self._detect({
            "web/templates/checkin.html": (
                "<h1>Check in</h1><h2>Visit details</h2>"
                "<form><input name='a'><select name='b'></select><button type='submit'>Go</button></form>"
                "<table><thead><tr><th>Name</th><th>Time</th><th>Room</th></tr></thead></table>"
                "<ul><li>One</li></ul><img src='x.png'>"
            ),
        })
        screen = out["ui.screen_names"]["value"]["screens"][0]
        self.assertEqual(screen["name"], "Checkin")
        self.assertEqual(screen["headings"], ["Check in", "Visit details"])
        self.assertEqual((screen["forms"], screen["inputs"], screen["buttons"]), (1, 2, 1))
        self.assertEqual((screen["tables"], screen["table_columns"], screen["lists"], screen["images"]), (1, 3, 1, 1))

    def test_a_one_page_site_is_read_from_its_sections(self):
        out = self._detect({
            "index.html": (
                "<section id='capabilities'><h2>Capabilities</h2><img src='a.jpg'></section>"
                "<section id='rfq'><h2>Request a quote</h2><form><input name='a'>"
                "<button>Send</button></form></section>"
            ),
        })
        self.assertEqual(out["ui.screen_names"]["value"]["count"], 1)
        screen = out["ui.screen_names"]["value"]["screens"][0]
        self.assertEqual(screen["section_count"], 2)
        self.assertEqual([x["title"] for x in screen["sections"]], ["Capabilities", "Request a quote"])
        self.assertEqual((screen["sections"][1]["inputs"], screen["sections"][1]["buttons"]), (1, 1))

    def test_static_page_keeps_text_and_layout(self):
        out = self._detect({
            "index.html": "<html><head><title>Home</title></head><body><nav><a href='/x'>Services</a></nav>"
                          "<h1>Power for sites</h1><p>We build it.</p><form><input type='email' placeholder='Email'>"
                          "<button>Send</button></form></body></html>",
        })
        page = out["ui.page_preview"]["value"]["pages"][0]
        self.assertEqual(page["kind"], "static")
        self.assertEqual(page["reasons"], [])
        blob = json.dumps(page["tree"])
        self.assertIn("Power for sites", blob)
        self.assertIn('"tag": "input"', blob)
        self.assertNotIn("Home", blob)  # the title lives in the head and is not drawn

    def test_dynamic_page_shows_sample_rows_and_values(self):
        out = self._detect({
            "web/templates/appointments.html": (
                "<table><tr th:each='a : ${rows}'><td th:text='${a.time}'>9:00</td></tr></table>"
            ),
        })
        page = out["ui.page_preview"]["value"]["pages"][0]
        self.assertEqual(page["kind"], "dynamic")
        self.assertTrue(page["reasons"])
        table = page["tree"][0]
        self.assertEqual(len(table["children"]), 3)
        self.assertEqual(table["children"][0]["children"][0]["children"], ["Sample value"])

    def test_scripts_and_link_addresses_never_reach_the_preview(self):
        out = self._detect({
            "index.html": "<script>var k='SECRET_TOKEN_123';</script><p><a href='https://secret.example/x'>Go</a></p>",
        })
        blob = json.dumps(out["ui.page_preview"])
        self.assertNotIn("SECRET_TOKEN_123", blob)
        self.assertNotIn("secret.example", blob)

    def test_a_script_drawn_page_shows_the_text_of_its_components(self):
        out = self._detect({
            "index.html": '<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
            "src/pages/Home.tsx": (
                "export default function Home() {\n"
                "  return <main><h1>metoDATO</h1><p>Welcome to the portal</p>"
                "<input placeholder=\"Search cases\" /><span>{count}</span></main>;\n}"
            ),
            "src/lib/api.ts": "export const x = 1;",
        })
        page = out["ui.page_preview"]["value"]["pages"][0]
        self.assertEqual(page["kind"], "scripted")
        texts = [n["children"][0] for n in page["tree"]]
        self.assertEqual(texts, ["metoDATO", "Welcome to the portal", "Search cases"])
        self.assertIn("layout is a guess", page["reasons"][0])

    def test_a_bare_page_reports_no_layout_elements(self):
        out = self._detect({"web/templates/results.html": "<html><body>Results</body></html>"})
        screen = out["ui.screen_names"]["value"]["screens"][0]
        self.assertEqual(screen["inputs"], 0)
        self.assertEqual(screen["tables"], 0)
        self.assertEqual(screen["headings"], [])

    def test_no_screen_finding_when_no_screen_files(self):
        out = self._detect({"src/Main.java": "class Main {}"})
        self.assertNotIn("ui.screen_names", out)

    def test_roles_are_counted_from_access_rules(self):
        out = self._detect({
            "src/PortalController.java": (
                '@PreAuthorize("hasRole(\'PATIENT\')")\nvoid a() {}\n'
                '@RolesAllowed("PATIENT")\nvoid b() {}\n'
            ),
        })
        self.assertIn("ui.roles", out)
        value = out["ui.roles"]["value"]
        self.assertEqual(value["count"], 1)
        self.assertEqual(value["roles"], {"PATIENT": 2})

    def test_staff_only_roles_are_left_out_of_the_portal(self):
        out = self._detect({
            "src/StaffController.java": '@PreAuthorize("hasRole(\'FRONTDESK\')")\nvoid a() {}\n',
            "src/PortalController.java": '@PreAuthorize("hasRole(\'PATIENT\')")\nvoid b() {}\n',
        })
        self.assertEqual(out["ui.roles"]["value"]["roles"], {"PATIENT": 1})
        self.assertEqual(out["ui.roles"]["confidence"], "verified")

    def test_no_roles_finding_without_access_rules(self):
        out = self._detect({"src/Main.java": "class Main {}"})
        self.assertNotIn("ui.roles", out)

    def test_front_end_constants_named_like_roles_are_not_roles(self):
        out = self._detect({
            "src/components/JoinStudio.tsx": "const ROLE_INFO = 1; const ROLE_RANK = {}; export const x = ROLE_LABEL;",
            "src/Service.java": "@PreAuthorize(\"hasRole('ADMIN')\") class Service { String r = \"ROLE_EDITOR\"; }",
        })
        names = out["security.roles"]["value"]
        self.assertEqual(names, ["ADMIN", "EDITOR"])


if __name__ == "__main__":
    unittest.main()
