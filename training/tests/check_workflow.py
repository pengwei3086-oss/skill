"""Tests for the new orchestration layer; no public network."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from training import store
from training.config import CONFIG, set_output_dir
from training.models import OperationSequence, OperationStep
from training.workflow import PROJECT, _selected_input, audit_database, fingerprint, main, snapshot_database


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="training-workflow-")
        self.root = Path(self.temp.name)
        self.old = dict(CONFIG)
        set_output_dir(self.root / "state")

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.temp.cleanup()

    def test_snapshot_includes_committed_wal_and_preserves_source(self):
        source = self.root / "source.db"
        conn = sqlite3.connect(source)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE items(value TEXT)")
            conn.execute("INSERT INTO items VALUES('committed WAL record')")
            conn.commit()
            before = fingerprint(source)
            destination = self.root / "snapshot.db"
            snapshot_database(source, destination)
            copied = sqlite3.connect(destination)
            try:
                self.assertEqual(copied.execute("SELECT value FROM items").fetchone()[0], "committed WAL record")
            finally:
                copied.close()
            self.assertEqual(before, fingerprint(source))
        finally:
            conn.close()

    def test_static_audit_does_not_promote_generated_and_preserves_database(self):
        store.init_db()
        service_id = store.upsert_service({"url": "https://example.com/Upload", "domain": "example.com"})
        for kind in ("upload", "download"):
            seq = OperationSequence(site_url="https://example.com/Upload", domain="example.com", seq_type=kind,
                                    steps=[OperationStep(1, "navigate", value="https://example.com/Upload")])
            store.save_sequence(service_id, seq)
        db = Path(CONFIG["db_path"])
        before = fingerprint(db)
        audit = audit_database(db)
        self.assertEqual(audit["ready_services"], [])
        self.assertEqual(before, fingerprint(db))

    def test_target_selection_rejects_domain_ambiguity_and_preserves_case(self):
        from openpyxl import Workbook
        path = self.root / "cases.xlsx"
        book = Workbook()
        book.active.append(["域名", "URL", "IP", "国家"])
        book.active.append(["example.com", "https://example.com/Upload?key=A", "", ""])
        book.active.append(["example.com", "https://example.com/upload?key=a", "", ""])
        book.save(path)
        with self.assertRaises(ValueError):
            _selected_input(path, ["example.com"], self.root / "ambiguous.xlsx")
        picked = _selected_input(path, ["https://example.com/Upload?key=A"], self.root / "selected.xlsx")
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["url"], "https://example.com/Upload?key=A")

    def test_public_operations_require_explicit_scope(self):
        for mode in ("verify", "train", "replay", "batch"):
            with self.subTest(mode=mode), self.assertRaises(SystemExit) as caught:
                main(["--mode", mode, "--output-dir", str(self.root / "out")])
            self.assertEqual(caught.exception.code, 2)
        self.assertFalse((self.root / "out").exists())

    def test_preparation_error_still_writes_summary(self):
        code = main(["--mode", "verify", "--only", "example.com", "--db", str(self.root / "missing.db"),
                     "--input", str(self.root / "missing.xlsx"), "--output-dir", str(self.root / "out")])
        self.assertEqual(code, 3)
        summary_path = next((self.root / "out").glob("*/workflow.json"))
        result = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["product_release_approved"])

    def test_skill_script_routes_to_repository_and_forwards_help(self):
        script = PROJECT / "skills/file-share-training/scripts/run_workflow.py"
        proc = subprocess.run([sys.executable, str(script), "--project-root", str(PROJECT), "--python", sys.executable,
                               "--mode", "acceptance", "--help"], cwd=self.root,
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b"--mode", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
