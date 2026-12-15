#!/usr/bin/env python3
"""Unit tests for the England PDF fetcher.

Run with `python3 scripts/test_fetch_pdfs.py`. Needs pdfplumber. No network:
the GOV.UK asset host is a stand-in.

A PDF was saved under its bare file name. Every GOV.UK attachment address now
has the form /media/<24 hex characters>/<name>, so 479 names were shared by
2,018 addresses, 101 of them `Decision.pdf`, and each download replaced the
last. A later run that trusted the saved file could give one decision the text
of another. The fetcher was also left out of the weekly refresh, so a decision
published only as a PDF had no text until someone ran it by hand.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_pdfs  # noqa: E402
from test_scrape_wales_decisions import make_text_pdf  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
HOST = "https://assets.publishing.service.gov.uk/media/"
# Two attachments with the same file name, as GOV.UK serves them.
ALPHA_URL = HOST + "aaaaaaaaaaaaaaaaaaaaaaaa/Decision.pdf"
BRAVO_URL = HOST + "bbbbbbbbbbbbbbbbbbbbbbbb/Decision.pdf"

FILLER = ["The tribunal heard the application at a hearing held in public.",
          "It read the bundle supplied by the parties before the hearing."]
ALPHA_LINES = ["ALPHA HOUSE: the service charge is payable in full."] + FILLER
BRAVO_LINES = ["BRAVO COURT: the application is dismissed."] + FILLER


def pdf_bytes(lines):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fixture.pdf"
        make_text_pdf(path, lines)
        return path.read_bytes()


ALPHA_PDF = pdf_bytes(ALPHA_LINES)
BRAVO_PDF = pdf_bytes(BRAVO_LINES)
# Under OCR_THRESHOLD characters of text: recorded as a scan.
SCAN_PDF = pdf_bytes(["Scan"])


class Reply:
    def __init__(self, content=b"", status=200):
        self.status_code = status
        self.content = content
        self.headers = {"Content-Length": str(len(content))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise fetch_pdfs.requests.HTTPError(str(self.status_code))

    def iter_content(self, chunk_size):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


class Site:
    """Stands in for the asset host: serves the PDFs it is given, 404 otherwise."""

    def __init__(self, pdfs=None):
        self.pdfs = pdfs or {}
        self.requests = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.requests.append(url)
        if url in self.pdfs:
            return Reply(self.pdfs[url])
        return Reply(status=404)


def decision(url, name):
    return {"url": "https://www.gov.uk/" + name, "gov_uk_path": "/" + name,
            "case_reference": name.upper(), "pdf_urls": [url]}


class FetcherTest(unittest.TestCase):
    """Runs the fetcher's main() in a temporary copy of the repository layout."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "scripts").mkdir()
        self.data = self.tmp / "data"
        (self.data / "pdfs").mkdir(parents=True)
        self.dataset = self.data / "tribunal_decisions_full.json"
        self.manifest = self.data / "pdf_manifest.json"

    def write_decisions(self, decisions):
        self.dataset.write_text(json.dumps({"metadata": {}, "decisions": decisions}),
                                encoding="utf-8")

    def write_manifest(self, entries):
        self.manifest.write_text(json.dumps({"metadata": {}, "pdfs": entries}),
                                 encoding="utf-8")

    def decisions(self):
        return json.loads(self.dataset.read_text(encoding="utf-8"))["decisions"]

    def entries(self):
        return json.loads(self.manifest.read_text(encoding="utf-8"))["pdfs"]

    def fetch(self, site):
        """One run of the fetcher. Returns what it printed."""
        printed = io.StringIO()
        with mock.patch.object(sys, "argv", ["fetch_pdfs.py"]), \
             mock.patch.object(fetch_pdfs, "__file__", str(self.tmp / "scripts" / "fetch_pdfs.py")), \
             mock.patch.object(fetch_pdfs.requests, "Session", return_value=site), \
             mock.patch.object(fetch_pdfs.time, "sleep"), \
             contextlib.redirect_stdout(printed):
            fetch_pdfs.main()
        return printed.getvalue()


class TestFileNames(unittest.TestCase):

    def test_two_addresses_with_the_same_file_name_get_different_names(self):
        self.assertNotEqual(fetch_pdfs.pdf_filename_from_url(ALPHA_URL),
                            fetch_pdfs.pdf_filename_from_url(BRAVO_URL))

    def test_an_address_always_gets_the_same_name(self):
        self.assertEqual(fetch_pdfs.pdf_filename_from_url(ALPHA_URL),
                         fetch_pdfs.pdf_filename_from_url(ALPHA_URL))

    def test_the_name_still_says_which_file_it_is(self):
        self.assertTrue(fetch_pdfs.pdf_filename_from_url(ALPHA_URL).endswith("Decision.pdf"))

    def test_the_name_is_safe_to_save_under(self):
        awkward = HOST + "cccccccccccccccccccccccc/" + "Flat 3 & 4 (final) %E2%80%93 décision " * 12 + ".pdf"
        name = fetch_pdfs.pdf_filename_from_url(awkward)
        self.assertRegex(name, r"^[A-Za-z0-9._-]+$")
        self.assertLessEqual(len(name), 200)


class TestEachDecisionGetsItsOwnText(FetcherTest):

    def test_a_decision_published_only_as_a_pdf_gets_its_text(self):
        self.write_decisions([decision(ALPHA_URL, "alpha")])
        self.fetch(Site({ALPHA_URL: ALPHA_PDF}))
        alpha, = self.decisions()
        self.assertIn("ALPHA HOUSE", alpha["full_text"])
        self.assertEqual(alpha["text_source"], "pdf")

    def test_a_later_run_reads_each_decision_s_own_saved_pdf(self):
        site = Site({ALPHA_URL: ALPHA_PDF, BRAVO_URL: BRAVO_PDF})
        self.write_decisions([decision(ALPHA_URL, "alpha"), decision(BRAVO_URL, "bravo")])
        self.fetch(site)
        # The enriched dataset is rebuilt and the first decision has no text again.
        self.write_decisions([decision(ALPHA_URL, "alpha")])
        self.fetch(site)
        alpha, = self.decisions()
        self.assertIn("ALPHA HOUSE", alpha["full_text"])
        self.assertNotIn("BRAVO COURT", alpha["full_text"])

    def test_a_failed_download_never_takes_another_decision_s_text(self):
        site = Site({BRAVO_URL: BRAVO_PDF})  # the first decision's PDF is a 404
        self.write_decisions([decision(ALPHA_URL, "alpha"), decision(BRAVO_URL, "bravo")])
        self.fetch(site)
        self.fetch(site)
        alpha, bravo = self.decisions()
        self.assertFalse(alpha.get("full_text"))
        self.assertIn("BRAVO COURT", bravo["full_text"])

    def test_a_file_saved_under_its_bare_name_is_not_trusted(self):
        # What an earlier version left behind: whichever Decision.pdf came last.
        stale = self.data / "pdfs" / "Decision.pdf"
        stale.write_bytes(BRAVO_PDF)
        self.write_manifest([{"url": ALPHA_URL, "local_path": str(stale),
                              "filename": "Decision.pdf", "ocr_required": False}])
        self.write_decisions([decision(ALPHA_URL, "alpha")])
        site = Site({ALPHA_URL: ALPHA_PDF})
        self.fetch(site)
        alpha, = self.decisions()
        self.assertEqual(site.requests, [ALPHA_URL])
        self.assertIn("ALPHA HOUSE", alpha["full_text"])

    def test_the_manifest_records_no_path_on_the_machine_that_ran_it(self):
        # It is committed and public, and the path is wrong on any other machine.
        self.write_manifest([{"url": BRAVO_URL, "ocr_required": True,
                              "local_path": "/workspaces/somewhere/data/pdfs/Decision.pdf"}])
        self.write_decisions([decision(ALPHA_URL, "alpha"), decision(BRAVO_URL, "bravo")])
        self.fetch(Site({ALPHA_URL: ALPHA_PDF}))
        self.assertEqual(len(self.entries()), 2)
        for entry in self.entries():
            self.assertNotIn("local_path", entry)


class TestScans(FetcherTest):
    """A scan has no text layer and this script has no OCR. On a runner that
    starts with an empty data/pdfs/, every scan was downloaded again each week."""

    def test_a_scan_is_recorded_as_one(self):
        self.write_decisions([decision(ALPHA_URL, "alpha")])
        self.fetch(Site({ALPHA_URL: SCAN_PDF}))
        entry, = self.entries()
        self.assertTrue(entry["ocr_required"])

    def test_a_scan_already_in_the_manifest_is_not_downloaded_again(self):
        recorded = {"url": ALPHA_URL, "ocr_required": True, "char_count": 0,
                    "downloaded_at": "2026-02-22T10:00:00+00:00"}
        self.write_manifest([recorded])
        self.write_decisions([decision(ALPHA_URL, "alpha")])
        site = Site({ALPHA_URL: SCAN_PDF})
        self.fetch(site)
        self.assertEqual(site.requests, [])
        self.assertEqual(self.entries(), [recorded])

    def test_the_summary_says_what_is_still_without_text_and_why(self):
        self.write_manifest([{"url": ALPHA_URL, "ocr_required": True}])
        self.write_decisions([decision(ALPHA_URL, "alpha"), decision(BRAVO_URL, "bravo")])
        printed = self.fetch(Site())  # the second decision's PDF is a 404
        self.assertIn("still no text: 2", printed)
        self.assertIn("need OCR: 1", printed)
        self.assertIn("download failed: 1", printed)


class TestWeeklyRefresh(unittest.TestCase):

    def test_pdfs_are_read_after_enrichment_and_before_field_extraction(self):
        # Enrichment finds the attachments; field extraction needs their text.
        workflow = (REPO / ".github" / "workflows" / "refresh-data.yml").read_text(encoding="utf-8")
        steps = [workflow.find(f"python3 scripts/{name}.py") for name in
                 ("enrich_tribunal_decisions", "fetch_pdfs", "extract_structured_fields")]
        self.assertNotIn(-1, steps, "a stage is missing from the weekly refresh")
        self.assertEqual(steps, sorted(steps))


if __name__ == "__main__":
    unittest.main()
