"""Tests for edge functions, separate programs, email, personal data and feature names.

Run with:  python3 -m unittest test_components.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cutover_discover as cd  # noqa: E402


def make_repo(files: dict[str, str]):
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    for rel, text in files.items():
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
    return tmp, cd.Repo(root)


class EdgeFunctionTests(unittest.TestCase):
    def test_functions_are_named_and_shared_code_is_kept_apart(self):
        tmp, repo = make_repo({
            "supabase/functions/transfer-worker/index.ts": "export {}",
            "supabase/functions/browse-connector/index.ts": "export {}",
            "supabase/functions/_shared/email.ts": "export {}",
            "netlify/functions/report.js": "export {}",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_edge_functions(repo, out)
        value = out["build.edge_functions"]["value"]
        self.assertEqual(value["count"], 3)
        self.assertIn("transfer-worker (Supabase)", value["names"])
        self.assertIn("report (Netlify)", value["names"])
        self.assertEqual(value["shared"], ["_shared (Supabase)"])


class SeparateProgramTests(unittest.TestCase):
    def test_a_sub_folder_with_its_own_manifest_is_a_program_and_polling_is_flagged(self):
        tmp, repo = make_repo({
            "package.json": "{}",
            "agent/package.json": "{}",
            "agent/src/poll.js": "setInterval(async () => { await fetch('https://example.com/work'); }, 5000);\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_separate_programs(repo, out)
        value = out["build.programs"]["value"]
        self.assertEqual(value["count"], 1)
        self.assertEqual(value["names"], ["agent (Node program, polls for work over outbound HTTPS)"])


class EmailTests(unittest.TestCase):
    def test_the_sending_file_and_its_sender_setting_are_named(self):
        tmp, repo = make_repo({
            "supabase/functions/transfer-worker/index.ts":
                "await fetch('https://api.resend.com/emails', { from: Deno.env.get('MAIL_FROM') });\n",
            "README.md": "We send mail through api.resend.com\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_email(repo, out)
        value = out["build.email"]["value"]
        self.assertEqual(value["providers"], ["Resend"])
        self.assertEqual(value["count"], 1)
        self.assertIn("(sender from MAIL_FROM)", value["senders"][0])


class PersonalDataTests(unittest.TestCase):
    def test_personal_columns_audit_tables_and_sign_in_accounts_are_found(self):
        tmp, repo = make_repo({
            "db/schema.sql":
                "CREATE TABLE public.messages (id uuid primary key, sender_email text, body text);\n"
                "CREATE TABLE project_invites (\n  email text not null,\n  role text,\n  amount numeric(10,2),\n  primary key (email)\n);\n"
                "CREATE TABLE audit_events (actor text, action text);\n",
            "db/policies.sql": "select * from auth.users;\n",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_personal_data(repo, out)
        value = out["data.personal"]["value"]
        tables = {t["table"]: t["columns"] for t in value["tables"]}
        self.assertEqual(tables["messages"], ["sender_email"])
        self.assertEqual(tables["project_invites"], ["email"])
        self.assertEqual(value["audit_tables"], ["audit_events"])
        self.assertTrue(value["sign_in_accounts"])


class FeatureNameTests(unittest.TestCase):
    def test_a_word_repeated_across_files_and_tables_becomes_a_feature_name(self):
        tmp, repo = make_repo({
            "vede/run-query.ts": "",
            "vede/test-connection.ts": "",
            "src/vede-helpers.ts": "",
            "db/schema.sql": "CREATE TABLE vede_connections (id int);\n",
            "src/readme-utils.ts": "",
        })
        self.addCleanup(tmp.cleanup)
        out: dict = {}
        cd.detect_capability_names(repo, out)
        names = out["build.capability_names"]["value"]["names"]
        self.assertTrue(any(n.startswith("Vede (") for n in names), names)


if __name__ == "__main__":
    unittest.main()
