#!/usr/bin/env python3
"""Unit tests for the Wales scraper's PDF phase.

Run with `python3 scripts/test_scrape_wales_decisions.py`. Needs pdfplumber;
the OCR tests also need the `tesseract` binary and are skipped without it.

Some Wales decisions survive only as scanned PDFs with no text layer. The
manifest recorded such a scan as `ocr_required` but kept no text for it, and a
cached entry was used only when it had text, so every weekly refresh
downloaded the same 49 scans again, found nothing again, and appended a fresh
entry for each. After fourteen refreshes the committed manifest held fourteen
copies of every scan, and none of those decisions could be found by search.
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
import scrape_wales_decisions as wales  # noqa: E402

from PIL import Image, ImageDraw, ImageFont  # noqa: E402  (pdfplumber depends on Pillow)

SCAN_URL = (wales.BASE_URL
            + "/sites/residentialproperty/files/2012-06/lvt-decision-scan.pdf")
TEXT_URL = (wales.BASE_URL
            + "/sites/residentialproperty/files/2024-06/lvt-decision-text.pdf")

SCAN_LINES = [
    "LEASEHOLD VALUATION TRIBUNAL",
    "Service charges payable by the leaseholder",
    "The application is dismissed",
]

TESSERACT = shutil.which("tesseract")
needs_tesseract = unittest.skipUnless(TESSERACT, "tesseract is not installed")


def make_scan_pdf(path, lines=SCAN_LINES):
    """An image-only PDF, like a scanned decision: no text layer at all."""
    page = Image.new("L", (2480, 3508), 255)  # A4 at 300 dpi
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=72)
    for i, line in enumerate(lines):
        draw.text((200, 300 + i * 160), line, fill=0, font=font)
    page.save(path, "PDF", resolution=300)


def make_text_pdf(path, lines):
    """A PDF with a real text layer, written by hand so no PDF library is needed."""
    body = " T* ".join(f"({line}) Tj" for line in lines)
    stream = f"BT /F1 10 Tf 14 TL 72 720 Td {body} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    Path(path).write_bytes(out)


class Response:
    def __init__(self, content):
        self.status_code = 200
        self.content = content

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


class ServingSession:
    """Stands in for the Wales site: serves one file and counts the requests."""

    def __init__(self, pdf_path):
        self.content = Path(pdf_path).read_bytes()
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append(url)
        return Response(self.content)


class RefusingSession:
    """Fails the test on any request: the answer should come from the manifest."""

    def get(self, url, **kwargs):
        raise AssertionError(f"downloaded {url} again")


def scan_record():
    return {"url": wales.BASE_URL + "/lvt-scan", "case_reference": "LVT/0001/06/12",
            "pdf_url": SCAN_URL, "legal_acts_cited": []}


def scan_entry(**extra):
    """The manifest entry a refresh wrote for a scan before OCR existed."""
    return {"url": SCAN_URL, "filename": "2012-06_lvt-decision-scan.pdf",
            "case_reference": "LVT/0001/06/12", "page_count": 1, "char_count": 0,
            "ocr_required": True, "downloaded_at": "2026-11-23T04:29:00+00:00",
            **extra}


class PdfPhase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.manifest_path = self.work / "manifest.json"
        self.output_path = self.work / "decisions.json"

    def write_manifest(self, entries):
        self.manifest_path.write_text(json.dumps({"pdfs": entries, "metadata": {}}))

    def manifest_entries(self):
        return json.loads(self.manifest_path.read_text())["pdfs"]

    def run_phase(self, records, session):
        wales.process_pdfs(records, session, str(self.work / "pdfs"),
                           str(self.manifest_path), str(self.output_path), delay=0)


class TestScansAreNotDownloadedAgain(PdfPhase):
    def test_a_known_scan_is_skipped_when_ocr_is_unavailable(self):
        self.write_manifest([scan_entry()])
        record = scan_record()

        with mock.patch.object(wales, "find_tesseract", return_value=None):
            self.run_phase([record], RefusingSession())

        self.assertNotIn("full_text", record)

    def test_a_scan_ocr_found_nothing_in_is_skipped(self):
        self.write_manifest([scan_entry(ocr_attempted=True)])
        record = scan_record()

        with mock.patch.object(wales, "find_tesseract", return_value="/usr/bin/tesseract"):
            self.run_phase([record], RefusingSession())

        self.assertNotIn("full_text", record)


class TestManifestHasOneEntryPerPdf(PdfPhase):
    def test_duplicate_entries_collapse_to_one_keeping_the_one_with_text(self):
        with_text = {"url": TEXT_URL, "filename": "2024-06_lvt-decision-text.pdf",
                     "page_count": 1, "char_count": 4, "ocr_required": False,
                     "text": "kept"}
        self.write_manifest([scan_entry()] * 3 + [with_text, {**with_text, "text": ""}])

        with mock.patch.object(wales, "find_tesseract", return_value=None):
            self.run_phase([scan_record()], RefusingSession())

        entries = self.manifest_entries()
        self.assertEqual([e["url"] for e in entries], [SCAN_URL, TEXT_URL])
        self.assertEqual(entries[1]["text"], "kept")


class TestManifestNamesNoLocalPaths(PdfPhase):
    """The manifest is committed and public. It used to record where each PDF
    was saved, which put the home directory of whoever ran the scraper into
    the repository; nothing read the field."""

    def test_paths_on_the_machine_that_ran_the_scraper_are_not_written(self):
        pdf = self.work / "text.pdf"
        make_text_pdf(pdf, ["The tribunal determines the service charges are payable "
                            "by the leaseholder for each of the years in dispute."])
        self.write_manifest([scan_entry(local_path=str(self.work / "pdfs" / "old.pdf"))])
        record = {**scan_record(), "pdf_url": TEXT_URL}

        with mock.patch.object(wales, "find_tesseract", return_value=None):
            self.run_phase([record], ServingSession(pdf))

        self.assertIn("service charges", record["full_text"])
        self.assertNotIn(str(self.work), self.manifest_path.read_text())


class TestTextLayerPdfs(PdfPhase):
    def test_a_pdf_with_a_text_layer_is_read_without_ocr(self):
        lines = ["The tribunal determines that the service charges are reasonable",
                 "and payable by the leaseholder for the year in question."]
        pdf = self.work / "text.pdf"
        make_text_pdf(pdf, lines)
        record = {**scan_record(), "pdf_url": TEXT_URL}

        with mock.patch.object(wales, "find_tesseract", return_value="/usr/bin/tesseract"), \
             mock.patch.object(wales, "ocr_pdf",
                               side_effect=AssertionError("OCR ran on a text PDF")):
            self.run_phase([record], ServingSession(pdf))

        self.assertIn("service charges are reasonable", record["full_text"])
        self.assertEqual(record["text_source"], "pdf")


@needs_tesseract
class TestScansAreReadWithOcr(PdfPhase):
    def test_a_scanned_pdf_is_read_with_ocr(self):
        pdf = self.work / "scan.pdf"
        make_scan_pdf(pdf)
        record = scan_record()

        self.run_phase([record], ServingSession(pdf))

        text = record["full_text"].lower()
        self.assertIn("leasehold valuation tribunal", text)
        self.assertIn("dismissed", text)
        self.assertEqual(record["text_source"], "ocr")

    def test_a_scan_recorded_before_ocr_is_read_once_and_then_reused(self):
        pdf = self.work / "scan.pdf"
        make_scan_pdf(pdf)
        self.write_manifest([scan_entry(), scan_entry()])
        first = scan_record()

        session = ServingSession(pdf)
        self.run_phase([first], session)

        self.assertEqual(session.requests, [SCAN_URL])
        self.assertIn("dismissed", first["full_text"].lower())
        entries = self.manifest_entries()
        self.assertEqual(len(entries), 1)
        self.assertIn("dismissed", entries[0]["text"].lower())

        # The next refresh starts from the committed manifest, with no PDF cache.
        shutil.rmtree(self.work / "pdfs")
        second = scan_record()
        self.run_phase([second], RefusingSession())

        self.assertEqual(second["full_text"], first["full_text"])
        self.assertEqual(second["text_source"], "ocr")


class TestFieldsAreReadAgainFromStoredText(unittest.TestCase):
    """A decision with text is not fetched again, and its stored record was
    reused as it was. Fields extracted by an older, wrong version of the
    extraction code stayed for good; a run now extracts them again from the
    stored text, as stage 3 does for England."""

    def test_a_run_replaces_fields_from_an_older_extractor(self):
        header = ("RESIDENTIAL PROPERTY TRIBUNAL\r\nLEASEHOLD VALUATION TRIBUNAL\r\n"
                  "Reference: LVT/0002/01/24\r\n")
        named = {"url": wales.BASE_URL + "/named", "pdf_url": TEXT_URL,
                 "full_text": header + "Applicant : Mr K Example\r\nRespondent : Example County Council\r\n",
                 "text_source": "pdf", "applicant": "Landlord", "respondent": "Members of",
                 "legal_acts_cited": ["Housing Act 2004"]}
        unnamed = {"url": wales.BASE_URL + "/unnamed", "pdf_url": SCAN_URL,
                   "full_text": header + "The Applicant objects to the rent.\r\n",
                   "text_source": "ocr", "applicant": "objects to the rent."}

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "wales.json"
            output.write_text(json.dumps({"metadata": {}, "decisions": [named, unnamed]}))
            argv = ["scrape_wales_decisions.py", "--output", str(output), "--skip-pdfs"]
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(wales, "create_session", return_value=RefusingSession()), \
                 mock.patch.object(wales, "scrape_list_pages", return_value=[]), \
                 contextlib.redirect_stdout(io.StringIO()):
                wales.main()
            named, unnamed = json.loads(output.read_text())["decisions"]

        self.assertEqual((named["applicant"], named["respondent"]),
                         ("Mr K Example", "Example County Council"))
        self.assertEqual(named["legal_acts_cited"], ["Housing Act 2004"])  # from the detail page
        self.assertNotIn("applicant", unnamed)
        self.assertEqual(unnamed["text_source"], "ocr")


class StatusSession:
    """Stands in for the Wales site: answers each address with a status code."""

    def __init__(self, statuses):
        self.statuses = statuses
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append(url)
        status = self.statuses[url]
        if isinstance(status, Exception):
            raise status
        response = Response(b"")
        response.status_code = status
        return response


class TestPageStatus(unittest.TestCase):
    """What the Wales site serves at the address of a decision it no longer lists."""

    URL = wales.BASE_URL + "/lvt-example"

    def status(self, answer):
        with mock.patch.object(wales.time, "sleep"):
            return wales.page_status(self.URL, StatusSession({self.URL: answer}))

    def test_an_unpublished_page_is_withdrawn(self):
        # The site answers 403 "Access denied" for a decision it has unpublished.
        self.assertEqual(self.status(403), wales.WITHDRAWN)

    def test_a_missing_page_is_withdrawn(self):
        self.assertEqual(self.status(404), wales.WITHDRAWN)
        self.assertEqual(self.status(410), wales.WITHDRAWN)

    def test_a_page_that_loads_is_live(self):
        self.assertEqual(self.status(200), wales.LIVE)

    def test_a_server_error_is_unknown(self):
        self.assertEqual(self.status(503), wales.UNKNOWN)

    def test_a_network_failure_is_unknown(self):
        self.assertEqual(self.status(wales.requests.ConnectionError("down")), wales.UNKNOWN)

    def test_a_redirect_is_unknown(self):
        self.assertEqual(self.status(302), wales.UNKNOWN)


class TestWithdrawnDecisionsAreRemoved(unittest.TestCase):
    """The crawl merges into what is on disk, so a decision the tribunal took
    down stayed here for good: in the dataset, on the site, and as text in the
    committed PDF manifest. One had been unpublished at source and was still
    published here."""

    LISTED = {"url": wales.BASE_URL + "/lvt-listed", "case_reference": "LVT/0001/01/24",
              "pdf_url": TEXT_URL, "full_text": "The application is dismissed.",
              "text_source": "pdf"}
    DELISTED = {"url": wales.BASE_URL + "/lvt-delisted", "case_reference": "LVT/0002/01/24",
                "pdf_url": SCAN_URL, "full_text": "The appeal is allowed.",
                "text_source": "ocr"}
    ENTRY = {"slug": "/lvt-listed", "case_reference": "LVT/0001/01/24"}

    def run_main(self, delisted_status, listed_status=200, extra_args=(), unread_pages=0,
                 existing=None):
        existing = existing if existing is not None else [self.LISTED, self.DELISTED]
        statuses = {self.LISTED["url"]: listed_status}
        statuses.update({r["url"]: delisted_status for r in existing
                         if r["url"] != self.LISTED["url"]})
        session = StatusSession(statuses)

        def list_pages(session, delay, unread=None):
            unread.extend(["a list page"] * unread_pages)
            return [dict(self.ENTRY)]

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            (data / "wales_pdfs").mkdir(parents=True)
            (Path(tmp) / "scripts").mkdir()  # main() reaches data/ through ../
            output = data / "wales.json"
            output.write_text(json.dumps({"metadata": {}, "decisions": existing}))
            manifest = data / "wales_pdf_manifest.json"
            manifest.write_text(json.dumps({"metadata": {}, "pdfs": [
                {"url": TEXT_URL, "text": "The application is dismissed."},
                {"url": SCAN_URL, "text": "The appeal is allowed."},
            ]}))
            saved_pdf = data / "wales_pdfs" / wales.pdf_filename_from_url(SCAN_URL)
            saved_pdf.write_bytes(b"%PDF-1.4")
            argv = ["scrape_wales_decisions.py", "--output", str(output), "--skip-pdfs",
                    "--recheck", "0", *extra_args]
            printed = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(wales, "SCRIPT_DIR", str(Path(tmp) / "scripts")), \
                 mock.patch.object(wales, "create_session", return_value=session), \
                 mock.patch.object(wales, "scrape_list_pages", side_effect=list_pages), \
                 mock.patch.object(wales.time, "sleep"), \
                 contextlib.redirect_stdout(printed):
                code = wales.main()
            return {
                "code": code,
                "urls": [d["url"] for d in json.loads(output.read_text())["decisions"]],
                "manifest": [e["url"] for e in json.loads(manifest.read_text())["pdfs"]],
                "pdf_on_disk": saved_pdf.exists(),
                "requests": session.requests,
                "printed": printed.getvalue(),
            }

    def test_a_decision_unpublished_at_source_leaves_the_dataset(self):
        result = self.run_main(delisted_status=403)
        self.assertEqual(result["urls"], [self.LISTED["url"]])
        self.assertFalse(result["code"])  # a smaller dataset is expected, not an error

    def test_its_text_leaves_the_manifest_and_its_pdf_the_disk(self):
        result = self.run_main(delisted_status=403)
        self.assertEqual(result["manifest"], [TEXT_URL])
        self.assertFalse(result["pdf_on_disk"])

    def test_a_decision_still_published_but_unlisted_is_kept(self):
        result = self.run_main(delisted_status=200)
        self.assertEqual(len(result["urls"]), 2)
        self.assertEqual(result["manifest"], [TEXT_URL, SCAN_URL])
        self.assertTrue(result["pdf_on_disk"])

    def test_a_decision_that_could_not_be_checked_is_kept(self):
        result = self.run_main(delisted_status=503)
        self.assertEqual(len(result["urls"]), 2)

    def test_nothing_is_checked_when_a_list_page_could_not_be_read(self):
        # The decision may be missing only because its list page was.
        result = self.run_main(delisted_status=403, unread_pages=1)
        self.assertEqual(len(result["urls"]), 2)
        self.assertEqual(result["requests"], [])

    def test_nothing_is_checked_on_a_sample_run(self):
        result = self.run_main(delisted_status=403, extra_args=["--sample", "1"])
        self.assertEqual(len(result["urls"]), 2)
        self.assertEqual(result["requests"], [])

    def test_a_refusal_counts_only_if_a_listed_decision_still_loads(self):
        # A firewall that starts refusing the scraper answers 403 for every page.
        result = self.run_main(delisted_status=403, listed_status=403)
        self.assertEqual(len(result["urls"]), 2)

    def test_too_many_withdrawals_stop_the_run_and_write_nothing(self):
        gone = [{"url": f"{wales.BASE_URL}/lvt-gone-{n}", "full_text": "Dismissed."}
                for n in range(3)]
        result = self.run_main(delisted_status=404, existing=[self.LISTED, *gone],
                               extra_args=["--max-withdrawn", "2"])
        self.assertEqual(result["code"], 1)
        self.assertEqual(len(result["urls"]), 4)

    def test_the_log_gives_counts_and_no_addresses(self):
        result = self.run_main(delisted_status=403)
        self.assertIn("1 withdrawn", result["printed"])
        self.assertNotIn("lvt-delisted", result["printed"])


class PageSession:
    """Stands in for the Wales site: serves detail pages and PDFs by address.
    Any other address fails, as an unreachable page does."""

    def __init__(self, pages=None, pdfs=None):
        self.pages = pages or {}
        self.pdfs = pdfs or {}
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append(url)
        if url in self.pages:
            response = Response(b"")
            response.text = self.pages[url]
            response.encoding = "utf-8"
            return response
        if url in self.pdfs:
            return Response(self.pdfs[url])
        raise wales.requests.ConnectionError(f"cannot reach {url}")


def detail_page(pdf_url):
    path = pdf_url[len(wales.BASE_URL):]
    return ('<div class="field--name-body"><p><strong>Property:</strong> 1 Example Road</p>'
            '<p><strong>Case type:</strong> Service charges</p></div>'
            f'<a href="{path}">Decision</a>')


def text_pdf(lines):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fixture.pdf"
        make_text_pdf(path, lines)
        return path.read_bytes()


class TestDetailPagesAreCheckedAgain(unittest.TestCase):
    """A decision with text was never looked at again, so a PDF the tribunal
    replaced, with a correction or a redaction, never arrived here. Each run
    now reads again the detail pages checked longest ago."""

    URL = wales.BASE_URL + "/lvt-example"
    OLD_PDF = wales.BASE_URL + "/sites/residentialproperty/files/2024-06/lvt-example.pdf"
    NEW_PDF = wales.BASE_URL + "/sites/residentialproperty/files/2026-12/lvt-example_0.pdf"
    ENTRY = {"slug": "/lvt-example", "case_reference": "LVT/0001/06/24", "type_id": 2,
             "property_address": "1 Example Road"}
    OLD_TEXT = "Mr A Tenant of 1 Example Road applied. The application is dismissed."
    NEW_LINES = ["LEASEHOLD VALUATION TRIBUNAL", "Reference: LVT/0001/06/24",
                 "The Applicant applied for a determination of the service charge.",
                 "The application is dismissed and no order is made as to costs."]

    def held(self, **fields):
        return {"url": self.URL, "case_reference": "LVT/0001/06/24", "pdf_url": self.OLD_PDF,
                "full_text": self.OLD_TEXT, "text_source": "pdf", **fields}

    def run_main(self, session, existing=None, entries=None, args=()):
        existing = existing if existing is not None else [self.held()]
        entries = entries if entries is not None else [dict(self.ENTRY)]
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            (data / "wales_pdfs").mkdir(parents=True)
            (Path(tmp) / "scripts").mkdir()
            output = data / "wales_tribunal_decisions.json"
            output.write_text(json.dumps({"metadata": {}, "decisions": existing}))
            manifest = data / "wales_pdf_manifest.json"
            manifest.write_text(json.dumps({"metadata": {}, "pdfs": [
                {"url": self.OLD_PDF, "text": self.OLD_TEXT, "text_source": "pdf"}]}))
            argv = ["scrape_wales_decisions.py", "--delay", "0", *args]
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(wales, "SCRIPT_DIR", str(Path(tmp) / "scripts")), \
                 mock.patch.object(wales, "create_session", return_value=session), \
                 mock.patch.object(wales, "scrape_list_pages",
                                   side_effect=lambda session, delay, unread=None: entries), \
                 mock.patch.object(wales, "find_tesseract", return_value=None), \
                 mock.patch.object(wales.time, "sleep"), \
                 contextlib.redirect_stdout(io.StringIO()):
                wales.main()
            decisions = json.loads(output.read_text())["decisions"]
            return decisions, [e["url"] for e in json.loads(manifest.read_text())["pdfs"]]

    def test_a_replaced_pdf_is_read_and_its_text_replaces_the_old(self):
        session = PageSession({self.URL: detail_page(self.NEW_PDF)},
                              {self.NEW_PDF: text_pdf(self.NEW_LINES)})
        (decision,), manifest = self.run_main(session)
        self.assertEqual(decision["pdf_url"], self.NEW_PDF)
        self.assertIn("The Applicant applied", decision["full_text"])
        self.assertNotIn("Mr A Tenant", decision["full_text"])
        self.assertEqual(manifest, [self.NEW_PDF])  # the old text is out of the manifest too

    def test_a_decision_whose_pdf_is_the_same_keeps_its_text(self):
        session = PageSession({self.URL: detail_page(self.OLD_PDF)})
        (decision,), manifest = self.run_main(session)
        self.assertEqual(decision["full_text"], self.OLD_TEXT)
        self.assertEqual(decision["text_source"], "pdf")
        self.assertEqual(session.requests, [self.URL])  # the PDF is not downloaded again
        self.assertEqual(manifest, [self.OLD_PDF])

    def test_a_check_is_recorded_so_others_get_their_turn(self):
        session = PageSession({self.URL: detail_page(self.OLD_PDF)})
        (decision,), _ = self.run_main(session)
        self.assertRegex(decision["source_checked"], r"^\d{4}-\d{2}-\d{2}$")

    def test_a_detail_page_that_cannot_be_read_changes_nothing(self):
        (decision,), manifest = self.run_main(PageSession())
        self.assertEqual(decision, self.held())
        self.assertEqual(manifest, [self.OLD_PDF])

    def test_a_replacement_that_cannot_be_downloaded_leaves_the_record_for_next_time(self):
        session = PageSession({self.URL: detail_page(self.NEW_PDF)})  # the PDF itself fails
        (decision,), manifest = self.run_main(session)
        self.assertEqual(decision, self.held())  # unchecked, so the next run tries again
        self.assertEqual(manifest, [self.OLD_PDF])

    def test_a_replacement_that_is_a_scan_still_ends_the_old_text(self):
        # The tribunal has replaced the file. What was read from the old one
        # is no longer the decision, whether or not the new one can be read.
        with tempfile.TemporaryDirectory() as tmp:
            make_scan_pdf(Path(tmp) / "scan.pdf")
            scan = (Path(tmp) / "scan.pdf").read_bytes()
        session = PageSession({self.URL: detail_page(self.NEW_PDF)}, {self.NEW_PDF: scan})
        (decision,), manifest = self.run_main(session)
        self.assertEqual(decision["pdf_url"], self.NEW_PDF)
        self.assertFalse(decision.get("full_text"))
        self.assertEqual(manifest, [self.NEW_PDF])

    def test_the_decisions_checked_longest_ago_go_first(self):
        urls = [f"{wales.BASE_URL}/lvt-example-{n}" for n in range(3)]
        checked = ["2026-12-01", "2026-10-01", "2026-11-01"]
        existing = [self.held(url=url, source_checked=when) for url, when in zip(urls, checked)]
        entries = [dict(self.ENTRY, slug=url[len(wales.BASE_URL):]) for url in urls]
        session = PageSession({url: detail_page(self.OLD_PDF) for url in urls})
        self.run_main(session, existing, entries, args=["--recheck", "1"])
        self.assertEqual(session.requests, [urls[1]])

    def test_a_decision_never_checked_goes_before_any_that_has_been(self):
        urls = [f"{wales.BASE_URL}/lvt-example-{n}" for n in range(2)]
        existing = [self.held(url=urls[0], source_checked="2026-10-01"), self.held(url=urls[1])]
        entries = [dict(self.ENTRY, slug=url[len(wales.BASE_URL):]) for url in urls]
        session = PageSession({url: detail_page(self.OLD_PDF) for url in urls})
        self.run_main(session, existing, entries, args=["--recheck", "1"])
        self.assertEqual(session.requests, [urls[1]])

    def test_a_sample_run_checks_nothing_again(self):
        session = PageSession({self.URL: detail_page(self.NEW_PDF)})
        (decision,), _ = self.run_main(session, args=["--sample", "1"])
        self.assertEqual(session.requests, [])
        self.assertEqual(decision, self.held())


if __name__ == "__main__":
    unittest.main(verbosity=2)
