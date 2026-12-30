import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import subprocess
import pymupdf as pdf
import storage
import jobs


def create(path, lines):
    with pdf.open() as d:
        for line in lines:
            d.new_page().insert_text((50, 80), line)
        d.save(path)


class Production(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            PDF_ROOT=str(base),
            PDF_STATE_DIR=str(base / "private"),
            PDF_TENANT="alice",
            PDF_UPLOAD_HOURS="0",
        )
        env.start()
        self.addCleanup(env.stop)
        self.name = "test.pdf"
        for tenant in ("alice", "bob"):
            (base / tenant).mkdir()
            create(
                base / tenant / self.name,
                ["Late fee is $35.", "No annual fee applies."],
            )
        self.path = base / "alice" / self.name

    def test_cache(self):
        get = lambda: storage.batch(self.name, 1, 1, False)
        self.assertEqual(get()["cacheHits"], 0)
        self.assertEqual(get()["cacheHits"], 1)
        with patch.dict(os.environ, PDF_TENANT="bob"):
            self.assertEqual(get()["cacheHits"], 0)
        self.path.unlink()
        create(self.path, ["Different terms."])
        self.assertEqual(get()["cacheHits"], 0)
        self.assertNotEqual(get()["pages"][0]["blocks"][0]["text"], "Late fee is $35.")
        with storage.snapshot(self.name) as snap:
            self.assertIsNone(storage.cached(snap[0], 1, True))

    def test_recovery(self):
        j = jobs.submit(self.name)
        self.assertEqual(j, jobs.submit(self.name))
        with patch.dict(os.environ, PDF_TENANT="bob"), self.assertRaises(ValueError):
            jobs.status(j)
        jobs.claim()
        self.assertFalse(jobs.step())
        with storage.db(True) as c:
            c.execute("UPDATE jobs SET ready=0")
        jobs.step()
        self.assertEqual(jobs.status(j)["processedPages"], 1)
        jobs.step()
        self.assertTrue(jobs.status(j)["coverageComplete"])
        jobs.delete(self.name)
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            jobs.status(j)

    def test_timeout(self):
        j = jobs.submit(self.name)
        with patch.dict(os.environ, PDF_TIMEOUT=".001"):
            for _ in range(3):
                with storage.db(True) as c:
                    c.execute("UPDATE jobs SET ready=0")
                jobs.step()
        self.assertEqual(jobs.status(j)["state"], "failed")
        self.assertEqual(jobs.status(j)["error"], "TimeoutExpired")

    def test_retention(self):
        storage.batch(self.name, 1, 1, False)
        with patch.dict(os.environ, PDF_CACHE_HOURS="0"):
            jobs.sweep()
        self.assertTrue(self.path.exists())
        with storage.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM pages").fetchone()[0], 0)
        jobs.submit(self.name)
        with patch.dict(os.environ, PDF_UPLOAD_HOURS=".00000001"):
            jobs.sweep()
        self.assertFalse(self.path.exists())

    def test_traversal(self):
        link = self.path.parent / "bad.pdf"
        link.symlink_to(self.path)
        for name in ("bad.pdf", "../bob/test.pdf", "/etc/passwd"):
            with self.assertRaises((ValueError, OSError)):
                storage.read(name)

    def test_audit(self):
        import audit
        from server import Evidence

        self.path.unlink()
        create(
            self.path,
            [
                "Late payment fee is $35. See Section 7 and Appendix B.",
                "Section 7: Late fee is $50.",
                "",
            ],
        )
        info = storage.batch(self.name, 1, 1, False)
        checks = [
            Evidence(pageNo=1, blockIndex=0, quote=s) for s in ("$35", "$3", "$36")
        ]
        first = audit.audit(self.name, checks, set())
        self.assertFalse(first["coverageComplete"])
        self.assertEqual(first["missingPages"], [2, 3])
        self.assertEqual(first["citationChecks"], [True, False, False])
        storage.batch(self.name, 2, 2, False)
        last = audit.audit(self.name, [], set(), info["documentHash"])
        self.assertEqual(last["failedPages"], [3])
        self.assertEqual(len(last["possibleContradictions"]), 1)
        self.assertEqual(
            [x["reference"] for x in last["unresolvedReferences"]], ["Appendix B"]
        )
        self.assertFalse(last["coverageComplete"])
        with self.assertRaises(ValueError):
            audit.audit(self.name, [], set(), "bad-hash")

    def test_visual(self):
        from audit import compare_visual, contains_exact

        body = {
            "blocks": [
                {"type": "text", "text": "Fee: $35.00. Rate: 1.5%. Other fee $35."}
            ]
        }
        self.assertEqual(
            compare_visual(body, ["$35", "1.5%", "$35"])["state"], "values_match"
        )
        diff = compare_visual(body, ["$35", "15%"])
        self.assertEqual(len(diff["unconfirmedExtracted"]), 2)
        self.assertEqual(diff["imageOnly"][0]["value"], "15")
        self.assertFalse(contains_exact("15%", "5%"))
        self.assertFalse(contains_exact("$35.50", "$35"))
        self.assertFalse(contains_exact("1.5%", "5%"))

    def test_concurrent(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            hits = list(
                pool.map(
                    lambda _: storage.batch(self.name, 1, 1, False)["cacheHits"],
                    range(2),
                )
            )
        self.assertEqual(sorted(hits), [0, 1])

    def test_negation(self):
        import audit

        self.path.unlink()
        create(
            self.path,
            [
                "Coverage is provided for accidents.",
                "Coverage is not provided for accidents.",
            ],
        )
        storage.batch(self.name, 1, 2, False)
        self.assertEqual(
            len(audit.audit(self.name, [], set())["possibleContradictions"]), 1
        )

    def test_changed_upload_before_worker(self):
        j = jobs.submit(self.name)
        self.path.unlink()
        create(self.path, ["Replacement document"])
        jobs.step()
        self.assertEqual(jobs.status(j)["state"], "failed")

    def test_memory_bound(self):
        with (
            patch.dict(os.environ, PDF_MEMORY_MB="16"),
            self.assertRaises(RuntimeError),
        ):
            storage.batch(self.name, 1, 1, False)

    def test_shared_cache_delete(self):
        other = self.path.with_name("copy.pdf")
        other.write_bytes(self.path.read_bytes())
        original = storage.batch(self.name, 1, 1, False)
        self.assertEqual(storage.batch(other.name, 1, 1, False)["cacheHits"], 1)
        jobs.delete(self.name)
        self.assertEqual(storage.batch(other.name, 1, 1, False)["cacheHits"], 1)
        jobs.delete(other.name)
        self.assertIsNone(storage.cached(original["documentHash"], 1))

    def test_signed_values_and_grouping(self):
        import audit

        body = {
            "blocks": [
                {"type": "text", "text": "Refund: -$35, change: −1.5%, cap: ₹1,00,000."}
            ]
        }
        values = ["$-35.00", "-1.50%", "₹100000"]
        self.assertEqual(audit.compare_visual(body, values)["state"], "values_match")
        values[0] = "$35"
        self.assertEqual(audit.compare_visual(body, values)["state"], "discrepancy")
        self.assertEqual(audit.occurrence_count("$35, -$35, $350 and $35.50", "$35"), 1)
        self.assertFalse(audit.contains_exact("−1.5%", "1.5%"))

    def test_reference_at_line_start(self):
        import audit

        self.path.unlink()
        create(
            self.path,
            ["Section 7 applies to all transfers. See Section 3.", "Section 3: Fees"],
        )
        storage.batch(self.name, 1, 2, False)
        self.assertEqual(
            [
                ref["reference"]
                for ref in audit.audit(self.name, [], set())["unresolvedReferences"]
            ],
            ["Section 7"],
        )

    def test_cli_and_invalid_input(self):
        import json, sys

        def cli(*args):
            return subprocess.run(
                [sys.executable, str(Path(__file__).with_name("export_pdf.py")), *args],
                capture_output=True,
                text=True,
                timeout=45,
            )

        target = self.path.parent / "out.json"
        self.assertEqual(
            cli(self.name, "--format", "json", "-o", str(target)).returncode, 0
        )
        self.assertNotEqual(cli(self.name, "-o", str(target)).returncode, 0)
        pages = json.loads(target.read_text())
        self.assertEqual(
            [json.loads(row) for row in cli(self.name).stdout.splitlines()], pages
        )
        self.assertEqual(len(pages), 2)
        self.path.write_bytes(b"%PDF-1.5\nnot a document")
        with self.assertRaises(ValueError):
            storage.batch(self.name, 1, 1, False)

    def test_out_of_range_and_locked(self):
        for start, limit in [(0, 1), (1, 26), (1, 0), (3, 1)]:
            with self.assertRaises(ValueError):
                storage.batch(self.name, start, limit, False)
        with pdf.open(self.path) as d:
            d.save(
                self.path.with_name("locked.pdf"),
                encryption=pdf.PDF_ENCRYPT_AES_256,
                user_pw="sample",
                owner_pw="example",
            )
        with self.assertRaises(ValueError):
            storage.batch("locked.pdf", 1, 1, False)

    def test_exhausted_page_does_not_hide_good_pages(self):
        job = jobs.submit(self.name)
        jobs.step()
        digest = jobs.status(job)["documentHash"]
        with patch.object(jobs, "page", side_effect=TimeoutError):
            for _ in range(3):
                with storage.db(True) as c:
                    c.execute("UPDATE jobs SET ready=0")
                jobs.step()
        self.assertEqual(jobs.status(job)["state"], "partial")
        self.assertIsNotNone(storage.cached(digest, 1))
        self.assertIsNone(jobs.failed_page(self.name, digest, 1))
        self.assertEqual(
            jobs.failed_page(self.name, digest, 2)[1]["error"], "retries_exhausted"
        )
        self.assertIsNone(storage.cached(digest, 2))
        jobs.submit(self.name)
        self.assertIsNone(jobs.failed_page(self.name, digest, 2))

    def test_rate_range(self):
        import audit

        body = {"blocks": [{"type": "text", "text": "Rate: 10%-15%. Fee: $20 - $40."}]}
        comparison = audit.compare_visual(body, ["10%", "15%", "$20", "$40"])
        self.assertEqual(comparison["state"], "values_match")
