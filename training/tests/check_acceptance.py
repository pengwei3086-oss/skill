"""Independent acceptance contracts. Failures describe unresolved product defects.

Run: python -m unittest training.tests.check_acceptance -v
No public network, real credentials, or historical database writes.
"""
from __future__ import annotations

import csv
import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from training import store, verify_all
from training.config import CONFIG, set_output_dir
from training.executor import _save_dir_for, verify_file
from training.loader import load_services
from training.models import Condition, OperationSequence, OperationStep
from training.runlog import mask_text


class AcceptanceContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="training-contract-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)
        set_output_dir(self.root)

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.tmp.cleanup()

    def test_step1_loader_preserves_paths_queries_and_sources(self):
        from openpyxl import Workbook
        path = self.root / "input.xlsx"
        book = Workbook()
        book.active.append(["说明"])
        sheet = book.create_sheet("services")
        sheet.append(["域名", "URL", "IP", "国家"])
        sheet.append(["example.com", "https://EXAMPLE.com/Upload?k=A", "", ""])
        sheet.append(["example.com", "https://example.com/upload?k=a", "", ""])
        sheet.append(["example.com", "https://EXAMPLE.com/Upload?k=A", "", ""])
        sheet.append(["", "javascript:alert(1)", "", ""])
        book.save(path)
        loaded = load_services(str(path))
        self.assertEqual(len(loaded.services), 2)
        self.assertEqual(len(loaded.duplicates), 1)
        self.assertEqual(loaded.services[0]["url"], "https://example.com/Upload?k=A")
        self.assertEqual(loaded.services[0]["source_row"], 2)
        self.assertEqual(loaded.sheet, "services")

    def test_step2_legacy_migration_is_idempotent_and_unverified(self):
        c = sqlite3.connect(CONFIG["db_path"])
        c.executescript("""
        CREATE TABLE services(id INTEGER PRIMARY KEY,url TEXT,domain TEXT,ip TEXT,country TEXT,keyword TEXT);
        CREATE TABLE sequences(id INTEGER PRIMARY KEY,service_id INTEGER,site_url TEXT,domain TEXT,
        seq_type TEXT,steps_json TEXT,source TEXT,success INTEGER,error TEXT,created_at TEXT);
        INSERT INTO services VALUES(1,'https://example.com','example.com','','','');
        """)
        payload = json.dumps({"steps": [{"step": 1, "action": "navigate"}]})
        c.execute("INSERT INTO sequences VALUES(1,1,?,?,?,?,?,?,?,?)",
                  ("https://example.com", "example.com", "upload", payload, "rule", 1, "", "2026-11-18"))
        c.commit()
        c.close()
        first = store.init_db()
        second = store.init_db()
        self.assertTrue(first["migrated"])
        self.assertTrue(Path(first["backup"]).is_file())
        self.assertFalse(second["migrated"])
        c = store.connect()
        try:
            rows = c.execute("SELECT status,legacy_success FROM sequences").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0][0], rows[0][1]), ("generated", 1))
        finally:
            c.close()

    def _invalid_pair_store(self, status="generated"):
        seq = OperationSequence(
            site_url="https://example.com", domain="example.com", seq_type="upload",
            status=status, steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")],
            variables=["ENTRY_URL"],
        )
        class FakeStore:
            @staticmethod
            def current_sequence(service_id, seq_type):
                return seq
        return FakeStore()

    def test_verifier_rejects_generated_and_stale_sequences(self):
        case = {"key": "x", "url": "https://example.com", "domain": "example.com", "service_id": "x"}
        for status in ("generated", "stale"):
            with self.subTest(status=status):
                result = verify_all.run_case(
                    case, store=self._invalid_pair_store(status), manager=None,
                    run_dir=self.root, probe={}, offline=True,
                    link_timeout_ms=100, download_timeout_ms=100,
                )
                self.assertEqual(result["status"], "blocked")
                self.assertFalse(result["checks"][1]["ok"])

    def test_verifier_does_not_match_different_path_by_domain(self):
        row = {"entry_url": "https://example.com/Upload?key=A", "domain": "example.com", "service_id": "other"}
        self.assertIsNone(verify_all._match_service(
            "https://example.com/upload?key=a", {}, {"example.com": row}))

    def _case(self, status="passed"):
        return {"key": "x", "url": "https://example.com", "domain": "example.com",
                "service_id": "x", "status": status, "reason": "", "run_ids": {},
                "sequence": {}, "checks": [{"name": n, "ok": True, "reason": ""} for n, _ in verify_all.CHECKS],
                "elapsed": 0}

    def test_coverage_counts_unique_urls_not_repeat_attempts(self):
        totals = verify_all.summarize([self._case(), self._case()], offline=False, listed=1)
        self.assertEqual(totals["rates"]["coverage_rate"]["value"], 1.0)

    def test_offline_csv_and_json_use_same_check_denominator(self):
        case = self._case("ready")
        for chk in case["checks"][3:]:
            chk["ok"] = False
        report = {"schema": "verify_report/1", "generated_at": "2026-12-04", "reproducible": {},
                  "cases": [case], "totals": verify_all.summarize([case], offline=True, listed=1)}
        with patch.object(verify_all, "render_markdown", return_value="test"):
            verify_all.write_reports(report, self.root)
        with (self.root / "cases.csv").open(encoding="utf-8-sig", newline="") as fh:
            row = next(csv.DictReader(fh))
        self.assertEqual(int(row["checks_total"]), report["totals"]["by_url"][0]["checks_total"])

    def test_log_redaction_removes_url_userinfo(self):
        text = mask_text("proxy=https://audit-user:SYNTHETIC-PASSWORD@example.com/share/test")
        self.assertNotIn("SYNTHETIC-PASSWORD", text)
        self.assertNotIn("audit-user", text)

    def test_download_cannot_escape_run_directory(self):
        root = self.root / "downloads"
        outside = self.root / "outside"
        step = OperationStep(1, "download", value="https://example.com/file", params={"save_to": str(outside)})
        try:
            actual = _save_dir_for(step, {"DOWNLOAD_DIR": str(root)})
        except Exception:
            return
        self.assertTrue(actual.resolve().is_relative_to(root.resolve()), str(actual))

    def test_matching_html_artifact_is_valid_file(self):
        data = b"<!doctype html><html><body>user test artifact</body></html>"
        path = self.root / "artifact.html"
        path.write_bytes(data)
        result = verify_file({"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}, path)
        self.assertTrue(result["ok"], result["reasons"])

    def test_unknown_schema_version_rejected(self):
        seq = OperationSequence(site_url="https://example.com", domain="example.com", seq_type="upload",
                                schema_version=999, steps=[OperationStep(1, "navigate", value="https://example.com")])
        self.assertTrue(seq.problems(), "Future schema must not silently execute under v2 semantics")

    def _write_input(self, url="https://example.com"):
        from openpyxl import Workbook
        path = self.root / "cases.xlsx"
        book = Workbook()
        book.active.append(["域名", "URL", "IP", "国家"])
        book.active.append(["example.com", url, "", ""])
        book.save(path)
        return path

    def test_offline_verification_does_not_mutate_source_database(self):
        store.init_db()
        c = store.connect()
        try:
            c.execute("UPDATE schema_meta SET value='review-sentinel' WHERE key='schema_version'")
        finally:
            c.close()
        db = Path(CONFIG["db_path"])
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        with contextlib.redirect_stdout(io.StringIO()):
            verify_all.main(["--offline", "--db", str(db), "--input", str(self._write_input()),
                             "--output-dir", str(self.root / "verify")])
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)

    def test_no_ready_cases_must_not_return_success(self):
        store.init_db()
        with contextlib.redirect_stdout(io.StringIO()):
            code = verify_all.main(["--offline", "--db", str(CONFIG["db_path"]),
                                    "--input", str(self._write_input()),
                                    "--output-dir", str(self.root / "verify")])
        self.assertNotEqual(code, 0, "All skipped is inconclusive, not acceptance success")


if __name__ == "__main__":
    unittest.main(verbosity=2)
