"""Tests for the deeper assessment. Run from the engine folder: python3 -m unittest test_deeper_docs"""
import unittest

import deeper_docs as dd


def finding(fid, category, value):
    return {"id": fid, "category": category, "title": fid, "value": value, "confidence": "verified", "evidence_count": 1, "evidence": []}


def report(*items, **extra):
    base = {"findings": {f["id"]: f for f in items}, "history": {"available": False}}
    base.update(extra)
    return base


class BuildTests(unittest.TestCase):
    def test_an_empty_report_gives_empty_sections_and_the_limits(self):
        doc = dd.build({"findings": {}})
        self.assertEqual([s["id"] for s in doc["sections"]], ["business", "systems", "data", "workflows"])
        self.assertTrue(all(s["points"] == [] for s in doc["sections"]))
        self.assertEqual(doc["architecture"]["layers"], [])
        self.assertEqual(doc["limits"], dd.LIMITS)

    def test_every_point_names_its_finding_and_category(self):
        doc = dd.build(report(finding("data.tables", "data", {"count": 2, "names": ["visits", "orders"]})))
        point = doc["sections"][2]["points"][0]
        self.assertEqual(point["basis"], "data.tables")
        self.assertEqual(point["category"], "data")
        self.assertEqual(point["text"], "2 tables in the SQL scripts: visits, orders.")

    def test_long_name_lists_are_shortened(self):
        names = [f"t{i}" for i in range(20)]
        doc = dd.build(report(finding("data.tables", "data", {"count": 20, "names": names})))
        text = doc["sections"][2]["points"][0]["text"]
        self.assertIn("and 8 more", text)
        self.assertNotIn("t19", text)

    def test_screens_are_described_by_their_counts_and_capped(self):
        screens = [{"name": f"Screen {i}", "forms": 1, "inputs": 2, "buttons": 1} for i in range(20)]
        doc = dd.build(report(finding("ui.screens", "ui_portal", {"count": 20, "screens": screens})))
        self.assertEqual(len(doc["sections"][3]["points"]), dd.MAX_SCREENS)
        self.assertEqual(doc["sections"][3]["points"][0]["text"], 'Screen "Screen 0": 1 forms, 2 inputs, 1 buttons.')

    def test_addresses_in_the_findings_are_never_copied_into_the_document(self):
        host = "https://vendor-internal.example.test/fhir/Patient"
        doc = dd.build(report(
            finding("ui.endpoints", "ui_portal", {"count": 3, "endpoints": [host]}),
            finding("epic.fhir_endpoints", "epic", {"count": 1, "endpoints": [host]}),
        ))
        self.assertNotIn("vendor-internal", repr(doc))
        self.assertNotIn("/fhir/", repr(doc))

    def test_architecture_layers_follow_the_findings(self):
        doc = dd.build(report(
            finding("ui.roles", "ui_portal", {"count": 2, "roles": {"nurse": 1, "admin": 2}}),
            finding("ui.screens", "ui_portal", 4),
            finding("data.tables", "data", {"count": 9, "names": []}),
        ))
        layers = [(layer["layer"], layer["detail"]) for layer in doc["architecture"]["layers"]]
        self.assertEqual(layers, [("Users", "nurse, admin"), ("Screens", "4 screens"), ("Data", "9 tables")])

    def test_roles_from_the_security_list_give_the_users_layer_when_no_access_rules_name_them(self):
        doc = dd.build(report(
            finding("security.roles", "security", ["admin", "nurse", "viewer", "owner"]),
        ))
        layer = doc["architecture"]["layers"][0]
        self.assertEqual((layer["layer"], layer["detail"], layer["basis"]), ("Users", "admin, nurse, viewer, owner", "security.roles"))

    def test_a_finding_that_says_none_was_found_draws_no_layer(self):
        doc = dd.build(report(
            finding("ui.endpoints", "ui_portal", {"controllers": 0, "endpoint_annotations": 0, "names": []}),
            finding("ui.screens", "ui_portal", 0),
            finding("containers.images", "containers", []),
            finding("infrastructure.as_code", "infrastructure", {"terraform_files": 0, "bicep_files": 0, "helm_charts": 0,
                                                                 "cloudformation_templates": 0, "kubernetes_manifests": 0}),
        ))
        self.assertEqual(doc["architecture"]["layers"], [])

    def test_hosting_names_only_what_the_code_shows(self):
        doc = dd.build(report(
            finding("containers.images", "containers", [{"file": "Dockerfile", "image": "node:20"}]),
            finding("infrastructure.as_code", "infrastructure", {"terraform_files": 0, "bicep_files": 0, "helm_charts": 2,
                                                                 "cloudformation_templates": 0, "kubernetes_manifests": 0}),
        ))
        hosting = [layer for layer in doc["architecture"]["layers"] if layer["layer"] == "Hosting"][0]
        self.assertEqual(hosting["detail"], "infrastructure as code and containers")
        self.assertEqual(hosting["basis"], "infrastructure.as_code")

    def test_the_services_layer_uses_the_endpoint_counts_and_names(self):
        doc = dd.build(report(
            finding("ui.endpoints", "ui_portal", {"controllers": 2, "endpoint_annotations": 41, "names": ["AccountController", "VisitController"]}),
        ))
        layer = doc["architecture"]["layers"][0]
        self.assertEqual(layer["layer"], "Services")
        self.assertEqual(layer["detail"], "41 endpoints in 2 controllers")
        self.assertEqual(layer["items"], ["AccountController", "VisitController"])

    def test_the_history_is_described_without_a_category(self):
        doc = dd.build({"findings": {}, "history": {"available": True, "application_age_years": 3.5, "total_commits": 400, "days_since_last_commit": 10}})
        point = doc["sections"][0]["points"][0]
        self.assertEqual(point["text"], "Version history: about 3.5 years, 400 commits, last change 10 days ago.")
        self.assertIsNone(point["category"])


class ModernizeTests(unittest.TestCase):
    def test_there_are_always_three_proposals_in_order_of_effort(self):
        doc = dd.build({"findings": {}})
        self.assertEqual([p["id"] for p in doc["modernize"]], ["keep", "containerize", "managed"])
        self.assertEqual([p["effort"] for p in doc["modernize"]], ["low", "medium", "high"])

    def test_a_proposal_names_the_findings_it_relies_on_and_their_categories(self):
        doc = dd.build(report(
            finding("containers.images", "containers", {"count": 2}),
            finding("data.tables", "data", {"count": 9, "names": []}),
        ))
        keep, containerize, managed = doc["modernize"]
        self.assertEqual(keep["basis"], ["containers.images"])
        self.assertEqual(keep["categories"], ["containers"])
        self.assertEqual(managed["basis"], ["data.tables"])
        self.assertIn("9 tables", managed["points"][0])

    def test_a_proposal_says_it_is_not_costed_by_its_trade_offs_and_is_never_empty(self):
        for proposal in dd.build({"findings": {}})["modernize"]:
            self.assertTrue(proposal["tradeoffs"])
            self.assertTrue(proposal["points"])
            self.assertEqual(proposal["categories"], [])


if __name__ == "__main__":
    unittest.main()
