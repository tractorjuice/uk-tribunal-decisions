#!/usr/bin/env python3
"""Unit tests for the England enricher.

Run with `python3 scripts/test_enrich_tribunal_decisions.py`. No network: the
GOV.UK session is a stand-in.

A decision that had left the GOV.UK index was kept and marked
`_retired_from_index`, and nothing read the mark. The site went on publishing
17 such decisions, 14 of which GOV.UK had withdrawn, while PRIVACY.md said a
decision removed at source is always removed here.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import enrich_tribunal_decisions as enrich  # noqa: E402

# Invented addresses. No test names a real decision.
LISTED = "/residential-property-tribunal-decisions/1-example-road-lon-00aa-lsc-2020-0001"
DELISTED = "/residential-property-tribunal-decisions/2-example-road-lon-00aa-lsc-2020-0002"
OTHER = "/residential-property-tribunal-decisions/3-example-road-lon-00aa-lsc-2020-0003"


def record(path, **fields):
    return {"gov_uk_path": path, "url": "https://www.gov.uk" + path,
            "full_text": "The application is dismissed.", **fields}


def database(*decisions):
    return {"metadata": {}, "decisions": list(decisions)}


PDF = "https://assets.publishing.service.gov.uk/media/aaaaaaaaaaaaaaaaaaaaaaaa/Decision.pdf"
# What GOV.UK holds as the text of some decisions published as a PDF.
TITLE_LINE = "1 Example Road, London E1 1AA: LON/00AA/LSC/2020/0001"
FIRST_PAGE_HEADING = (
    "Case reference\t:\tLON/00AA/LSC/2020/0001\n\n"
    "Property\t:\t1 Example Road, London E1 1AA\n\n"
    "Applicant\t:\tExample Freehold Limited\n\n"
    "Representative\t:\tExample and Company, solicitors\n\n"
    "Respondent\t:\tThe leaseholders of 1 Example Road\n\n"
    "Type of application\t:\tLiability to pay service charges\n\n"
    "Tribunal members\t:\tJudge A Example, Mr B Example FRICS\n\n"
    "Date of decision\t:\t1 January 2020\n\nDECISION"
)
A_DECISION = "The Tribunal determines that the service charge is payable in full. " * 20


def document(text="", pdfs=()):
    """What the Content API returns for a decision."""
    return {
        "document_type": enrich.DECISION_DOCUMENT_TYPE,
        "content_id": "x",
        "details": {
            "metadata": {"hidden_indexable_content": text},
            "attachments": [{"title": "Decision", "url": url,
                             "content_type": "application/pdf"} for url in pdfs],
        },
    }


class Response:
    def __init__(self, status_code, document=None, text=None):
        self.status_code = status_code
        self._document = document
        self.text = text if text is not None else json.dumps(document or {})
        self.headers = {}

    def json(self):
        if self._document is None:
            raise json.JSONDecodeError("not json", self.text, 0)
        return self._document

    def raise_for_status(self):
        if self.status_code >= 400:
            raise enrich.requests.HTTPError(f"HTTP {self.status_code}")


class Session:
    """Answers every request with the next of the given responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requested = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


class TestSourceStatus(unittest.TestCase):
    """What GOV.UK serves at the address of a decision that left the index."""

    def setUp(self):
        patcher = mock.patch.object(enrich.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self, *responses):
        return enrich.source_status(DELISTED, Session(*responses))

    def test_http_410_is_withdrawn(self):
        self.assertEqual(self.status(Response(410, {"document_type": "gone"})),
                         enrich.WITHDRAWN)

    def test_http_404_is_withdrawn(self):
        self.assertEqual(self.status(Response(404, text="Not found")), enrich.WITHDRAWN)

    def test_a_gone_document_is_withdrawn(self):
        self.assertEqual(self.status(Response(200, {"document_type": "gone"})),
                         enrich.WITHDRAWN)

    def test_a_redirect_document_is_withdrawn(self):
        document = {"document_type": "redirect",
                    "redirects": [{"path": DELISTED, "type": "exact", "destination": OTHER}]}
        self.assertEqual(self.status(Response(200, document)), enrich.WITHDRAWN)

    def test_the_decision_itself_is_live(self):
        document = {"document_type": "residential_property_tribunal_decision",
                    "base_path": DELISTED}
        self.assertEqual(self.status(Response(200, document)), enrich.LIVE)

    def test_a_server_error_is_unknown(self):
        self.assertEqual(self.status(Response(503, text="Unavailable")), enrich.UNKNOWN)

    def test_a_network_failure_is_unknown(self):
        self.assertEqual(self.status(enrich.requests.ConnectionError("down")),
                         enrich.UNKNOWN)

    def test_a_page_that_is_not_json_is_unknown(self):
        self.assertEqual(self.status(Response(200, text="<html>Sorry</html>")),
                         enrich.UNKNOWN)

    def test_an_http_redirect_is_unknown(self):
        # Only an answer about this decision counts. A redirect of the whole
        # API, during maintenance say, must not read as a withdrawal.
        self.assertEqual(self.status(Response(302, text="")), enrich.UNKNOWN)

    def test_an_unfamiliar_document_type_is_unknown(self):
        self.assertEqual(self.status(Response(200, {"document_type": "placeholder"})),
                         enrich.UNKNOWN)

    def test_a_failure_is_retried_before_giving_up(self):
        session = Session(Response(503, text="Unavailable"),
                          Response(410, {"document_type": "gone"}))
        self.assertEqual(enrich.source_status(DELISTED, session), enrich.WITHDRAWN)


class TestDropWithdrawn(unittest.TestCase):
    """Records that left the index are checked at source and removed if gone."""

    def drop(self, db, statuses, **kwargs):
        asked = []

        def status_of(path):
            asked.append(path)
            return statuses[path]

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            counts = enrich.drop_withdrawn(db, status_of, **kwargs)
        return counts, asked, out.getvalue()

    def test_a_withdrawn_decision_is_removed(self):
        db = database(record(LISTED), record(DELISTED, _retired_from_index=True))
        counts, _, _ = self.drop(db, {DELISTED: enrich.WITHDRAWN})
        self.assertEqual([d["gov_uk_path"] for d in db["decisions"]], [LISTED])
        self.assertEqual(counts[enrich.WITHDRAWN], 1)

    def test_the_number_removed_is_recorded_for_the_release_store(self):
        db = database(record(DELISTED, _retired_from_index=True))
        self.drop(db, {DELISTED: enrich.WITHDRAWN})
        self.assertEqual(db["metadata"]["withdrawn_at_source"], 1)
        self.assertEqual(db["metadata"]["retired_from_index"], 0)

    def test_an_earlier_run_s_count_is_not_carried_forward(self):
        db = database(record(LISTED))
        db["metadata"]["withdrawn_at_source"] = 4
        self.drop(db, {})
        self.assertEqual(db["metadata"]["withdrawn_at_source"], 0)

    def test_a_decision_still_published_at_source_is_kept(self):
        db = database(record(DELISTED, _retired_from_index=True))
        counts, _, _ = self.drop(db, {DELISTED: enrich.LIVE})
        self.assertEqual(len(db["decisions"]), 1)
        self.assertTrue(db["decisions"][0]["_retired_from_index"])
        self.assertEqual(counts[enrich.LIVE], 1)

    def test_a_decision_that_could_not_be_checked_is_kept(self):
        db = database(record(DELISTED, _retired_from_index=True))
        counts, _, _ = self.drop(db, {DELISTED: enrich.UNKNOWN})
        self.assertEqual(len(db["decisions"]), 1)
        self.assertEqual(counts[enrich.UNKNOWN], 1)

    def test_a_record_with_no_address_is_kept_unchecked(self):
        db = database({"url": "", "case_reference": "LON/00AA/LSC/2020/0009",
                       "_retired_from_index": True})
        counts, asked, _ = self.drop(db, {})
        self.assertEqual(len(db["decisions"]), 1)
        self.assertEqual(asked, [])
        self.assertEqual(counts[enrich.UNKNOWN], 1)

    def test_decisions_in_the_index_are_not_checked(self):
        db = database(record(LISTED), record(DELISTED, _retired_from_index=True))
        _, asked, _ = self.drop(db, {DELISTED: enrich.LIVE})
        self.assertEqual(asked, [DELISTED])

    def test_too_many_withdrawals_stop_the_run_and_remove_nothing(self):
        paths = [f"{DELISTED}-{n}" for n in range(3)]
        db = database(*[record(p, _retired_from_index=True) for p in paths])
        with self.assertRaises(SystemExit) as stopped:
            self.drop(db, dict.fromkeys(paths, enrich.WITHDRAWN), limit=2)
        self.assertIn("3", str(stopped.exception))
        self.assertEqual(len(db["decisions"]), 3)

    def test_the_log_gives_counts_and_no_addresses(self):
        # Run logs of a public repository are public, and these are the
        # decisions somebody asked to have taken down.
        db = database(record(DELISTED, _retired_from_index=True),
                      record(OTHER, _retired_from_index=True))
        _, _, printed = self.drop(db, {DELISTED: enrich.WITHDRAWN, OTHER: enrich.LIVE})
        self.assertIn("1", printed)
        self.assertNotIn("example-road", printed)


class EnrichmentRun:
    """Runs main() with the network replaced."""

    def run_main(self, index, enriched, statuses=None, fetched=None, args=(),
                 documents=None):
        """`fetched` is what every fetch returns, already read. `documents`
        gives the Content API's answer for each address instead, and the
        enricher reads it for itself."""
        statuses = statuses or {}
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.json")
            output_path = os.path.join(tmp, "full.json")
            with open(index_path, "w", encoding="utf-8") as f:
                json.dump(index, f)
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(enriched, f)
            argv = ["enrich", "--input", index_path, "--output", output_path, *args]
            fetched = fetched or {"_status": "fetched", "full_text": "The appeal is allowed.",
                                  "attachments": [], "pdf_urls": [], "content_id": "x"}
            if documents is None:
                self.fetches = mock.Mock(side_effect=lambda path, session: dict(fetched))
                network = mock.patch.object(enrich, "process_decision", self.fetches)
            else:
                self.fetches = mock.Mock(side_effect=lambda path, session: documents[path])
                network = mock.patch.object(enrich, "fetch_decision_detail", self.fetches)
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(enrich, "source_status",
                                   side_effect=lambda path, session: statuses[path]), \
                 mock.patch.object(enrich, "REQUEST_DELAY", 0), \
                 network, \
                 contextlib.redirect_stdout(io.StringIO()):
                code = enrich.main()
            with open(output_path, encoding="utf-8") as f:
                return code, json.load(f)

class TestEnrichmentRun(EnrichmentRun, unittest.TestCase):

    def test_a_withdrawn_decision_leaves_the_saved_dataset(self):
        index = database({"gov_uk_path": LISTED, "url": "https://www.gov.uk" + LISTED},
                         {"gov_uk_path": OTHER, "url": "https://www.gov.uk" + OTHER})
        enriched = database(record(LISTED), record(DELISTED))
        _, saved = self.run_main(index, enriched, {DELISTED: enrich.WITHDRAWN})
        self.assertEqual(sorted(d["gov_uk_path"] for d in saved["decisions"]),
                         [LISTED, OTHER])
        self.assertEqual(saved["metadata"]["withdrawn_at_source"], 1)

    def test_it_leaves_even_when_nothing_is_left_to_enrich(self):
        # The run used to return before saving when every record had text.
        index = database({"gov_uk_path": LISTED, "url": "https://www.gov.uk" + LISTED})
        enriched = database(record(LISTED), record(DELISTED))
        _, saved = self.run_main(index, enriched, {DELISTED: enrich.WITHDRAWN})
        self.assertEqual([d["gov_uk_path"] for d in saved["decisions"]], [LISTED])

    def test_a_decision_that_could_not_be_checked_stays_in_the_saved_dataset(self):
        index = database({"gov_uk_path": LISTED, "url": "https://www.gov.uk" + LISTED},
                         {"gov_uk_path": OTHER, "url": "https://www.gov.uk" + OTHER})
        enriched = database(record(LISTED), record(DELISTED))
        _, saved = self.run_main(index, enriched, {DELISTED: enrich.UNKNOWN})
        self.assertIn(DELISTED, [d["gov_uk_path"] for d in saved["decisions"]])


def listed(path, updated_at=None, **fields):
    """An index entry, as the scraper writes it."""
    entry = {"gov_uk_path": path, "url": "https://www.gov.uk" + path, **fields}
    if updated_at:
        entry["updated_at"] = updated_at
    return entry


MONDAY = "2026-12-07T10:00:00.000+00:00"
FRIDAY = "2026-12-11T16:30:00.000+00:00"


class TestChangedDecisionsAreMarked(unittest.TestCase):
    """A decision with text was never fetched again, so a correction or a
    redaction made by the tribunal after the first fetch never arrived here.
    The index now records when GOV.UK last changed each decision, and the
    merge marks the ones where that has moved."""

    def merge(self, index_entry, enriched_record):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            db, _, _ = enrich.merge_latest_index(database(index_entry),
                                                 database(enriched_record))
        return db["decisions"][0]

    def test_a_decision_changed_at_source_is_marked(self):
        merged = self.merge(listed(LISTED, FRIDAY), record(LISTED, updated_at=MONDAY))
        self.assertTrue(merged.get(enrich.REFRESH_FLAG))
        self.assertEqual(merged["updated_at"], FRIDAY)

    def test_an_unchanged_decision_is_not_marked(self):
        merged = self.merge(listed(LISTED, MONDAY), record(LISTED, updated_at=MONDAY))
        self.assertNotIn(enrich.REFRESH_FLAG, merged)

    def test_a_decision_never_compared_before_is_marked(self):
        # Fetched before the index recorded the time: nothing says it is current.
        merged = self.merge(listed(LISTED, FRIDAY), record(LISTED))
        self.assertTrue(merged.get(enrich.REFRESH_FLAG))

    def test_an_index_without_the_time_marks_nothing(self):
        merged = self.merge(listed(LISTED), record(LISTED, updated_at=MONDAY))
        self.assertNotIn(enrich.REFRESH_FLAG, merged)

    def test_a_mark_stays_until_the_refresh_succeeds(self):
        # The earlier run stored the new time and then failed to fetch.
        merged = self.merge(listed(LISTED, FRIDAY),
                            record(LISTED, updated_at=FRIDAY, _refresh_from_source=True))
        self.assertTrue(merged.get(enrich.REFRESH_FLAG))

    def test_a_changed_decision_takes_its_date_from_the_index_again(self):
        # A repaired value was carried forward for good, so a date GOV.UK
        # corrected never replaced the one first seen. Stage 3 repairs it anew.
        merged = self.merge(listed(LISTED, FRIDAY, decision_date="2025-03-04"),
                            record(LISTED, updated_at=MONDAY, decision_date="2024-03-04"))
        self.assertEqual(merged["decision_date"], "2025-03-04")

    def test_a_reference_the_index_does_not_give_is_kept(self):
        # The title has no reference, so the index has none, and the one held
        # was found in the decision's text. Taking the index's emptiness lost
        # 24 references in a trial against the live data.
        for seen in (MONDAY, FRIDAY):
            with self.subTest(changed=seen != MONDAY):
                merged = self.merge(listed(LISTED, seen, case_reference=""),
                                    record(LISTED, updated_at=MONDAY,
                                           case_reference="LON/00AB/LSC/2026/0001"))
                self.assertEqual(merged["case_reference"], "LON/00AB/LSC/2026/0001")


class TestAValueHeldThatIsNoReference(unittest.TestCase):
    """A value held beats the index until GOV.UK changes the decision. An
    older title parser took whatever followed the last colon of a title, so
    about 200 decisions held an address, a note or a mistyped reference. When
    the parser was put right the index gave the real reference, and the value
    held went on beating it."""

    merge = TestChangedDecisionsAreMarked.merge
    REAL = "LON/00AB/LSC/2026/0001"

    def held_against_index(self, held, given=REAL):
        merged = self.merge(listed(LISTED, MONDAY, case_reference=given),
                            record(LISTED, updated_at=MONDAY, case_reference=held))
        return merged["case_reference"]

    def test_an_address_held_as_the_reference_gives_way_to_the_real_one(self):
        self.assertEqual(self.held_against_index("1 Example Road, London E1 1AA"), self.REAL)

    def test_so_does_a_note_or_a_mistyped_reference(self):
        for held in ("PAPERREMOTE", "Various Properties", "lon/00ab/lsc/2026/0001",
                     "LON/ 00AB/LSC/2026/0001", "\u200bLON/00AB/LSC/2026/0001",
                     "LON_00AB_LSC_2026_0001", "00AB/LSC/LON/2026/0001"):
            with self.subTest(held=held):
                self.assertEqual(self.held_against_index(held), self.REAL)

    def test_a_reference_found_in_the_text_is_not_replaced_by_the_titles(self):
        # About 750 titles give a reference that the decision itself does
        # not. Which is right is not known, so an unchanged decision keeps
        # the one it has.
        self.assertEqual(self.held_against_index("LON/00XY/LSC/2026/0001"),
                         "LON/00XY/LSC/2026/0001")

    def test_a_lands_chamber_reference_is_a_reference(self):
        self.assertEqual(self.held_against_index("LC-2023-000710", given="LC-2023-000711"),
                         "LC-2023-000710")

    def test_a_region_held_is_not_judged_by_the_reference(self):
        merged = self.merge(
            listed(LISTED, MONDAY, case_reference=self.REAL, region_code="LON"),
            record(LISTED, updated_at=MONDAY, case_reference="PAPERREMOTE", region_code="CAM"))
        self.assertEqual(merged["region_code"], "CAM")

    def test_an_unchanged_decision_keeps_its_repaired_date(self):
        merged = self.merge(listed(LISTED, MONDAY, decision_date="3034-03-04"),
                            record(LISTED, updated_at=MONDAY, decision_date="2034-03-04"))
        self.assertEqual(merged["decision_date"], "2034-03-04")


class TestApplyRefresh(unittest.TestCase):
    """What a fresh answer from GOV.UK does to a record that already has text."""

    OLD_PDF = "https://assets.publishing.service.gov.uk/media/aaaaaaaaaaaaaaaaaaaaaaaa/Decision.pdf"
    NEW_PDF = "https://assets.publishing.service.gov.uk/media/bbbbbbbbbbbbbbbbbbbbbbbb/Decision.pdf"

    def marked(self, **fields):
        return record(LISTED, _refresh_from_source=True, **fields)

    def answer(self, text="", pdfs=()):
        return {"full_text": text, "content_id": "x", "pdf_urls": list(pdfs),
                "attachments": [{"url": url, "title": "Decision"} for url in pdfs]}

    def test_newer_text_replaces_the_old(self):
        decision = self.marked(full_text="Mr A Tenant of 1 Example Road applied.")
        outcome = enrich.apply_refresh(decision, self.answer("The applicant applied."))
        self.assertEqual(decision["full_text"], "The applicant applied.")
        self.assertNotIn(enrich.REFRESH_FLAG, decision)
        self.assertEqual(outcome, "text changed")

    def test_the_same_text_is_reported_as_unchanged(self):
        decision = self.marked(full_text="The appeal is allowed.")
        outcome = enrich.apply_refresh(decision, self.answer("The appeal is allowed."))
        self.assertEqual(outcome, "unchanged")
        self.assertNotIn(enrich.REFRESH_FLAG, decision)

    def test_a_failed_fetch_keeps_the_text_and_the_mark(self):
        decision = self.marked(full_text="The appeal is allowed.")
        outcome = enrich.apply_refresh(decision, None)
        self.assertEqual(decision["full_text"], "The appeal is allowed.")
        self.assertTrue(decision[enrich.REFRESH_FLAG])
        self.assertEqual(outcome, "failed")

    def test_text_read_from_a_pdf_is_kept_while_the_pdf_is_the_same(self):
        # GOV.UK holds no text for these: the answer is empty every time.
        decision = self.marked(full_text="Read from the PDF.", text_source="pdf",
                               pdf_urls=[self.OLD_PDF])
        outcome = enrich.apply_refresh(decision, self.answer(pdfs=[self.OLD_PDF]))
        self.assertEqual(decision["full_text"], "Read from the PDF.")
        self.assertEqual(decision["text_source"], "pdf")
        self.assertEqual(outcome, "unchanged")

    def test_a_replaced_pdf_has_its_old_text_dropped_to_be_read_again(self):
        decision = self.marked(full_text="Read from the old PDF.", text_source="pdf",
                               pdf_urls=[self.OLD_PDF])
        outcome = enrich.apply_refresh(decision, self.answer(pdfs=[self.NEW_PDF]))
        self.assertFalse(decision["full_text"])
        self.assertNotIn("text_source", decision)
        self.assertEqual(decision["pdf_urls"], [self.NEW_PDF])
        self.assertEqual(outcome, "attachment replaced")

    def test_text_gov_uk_now_holds_replaces_text_read_from_a_pdf(self):
        decision = self.marked(full_text="Read from the PDF.", text_source="pdf",
                               pdf_urls=[self.OLD_PDF])
        enrich.apply_refresh(decision, self.answer("Text held by GOV.UK.", [self.OLD_PDF]))
        self.assertEqual(decision["full_text"], "Text held by GOV.UK.")
        self.assertNotIn("text_source", decision)

    def test_the_attachment_list_follows_the_source(self):
        decision = self.marked(pdf_urls=[self.OLD_PDF], attachments=[{"url": self.OLD_PDF}])
        enrich.apply_refresh(decision, self.answer("The appeal is allowed.", [self.NEW_PDF]))
        self.assertEqual(decision["pdf_urls"], [self.NEW_PDF])
        self.assertEqual([a["url"] for a in decision["attachments"]], [self.NEW_PDF])


class TestRefreshRun(EnrichmentRun, unittest.TestCase):
    """The whole run, for decisions that already have text."""

    NEWER = {"_status": "fetched", "full_text": "The applicant applied.",
             "attachments": [], "pdf_urls": [], "content_id": "x"}

    def test_a_changed_decision_is_fetched_again_and_its_text_replaced(self):
        _, saved = self.run_main(database(listed(LISTED, FRIDAY)),
                                 database(record(LISTED, updated_at=MONDAY)),
                                 fetched=self.NEWER)
        decision, = saved["decisions"]
        self.assertEqual(decision["full_text"], "The applicant applied.")
        self.assertEqual(decision["updated_at"], FRIDAY)
        self.assertNotIn(enrich.REFRESH_FLAG, decision)

    def test_an_unchanged_decision_is_not_fetched(self):
        self.run_main(database(listed(LISTED, MONDAY)),
                      database(record(LISTED, updated_at=MONDAY)))
        self.fetches.assert_not_called()

    def test_a_failed_refresh_keeps_the_text_and_is_tried_at_the_next_run(self):
        failed = {"_status": "error", "_enrichment_error": True}
        _, saved = self.run_main(database(listed(LISTED, FRIDAY)),
                                 database(record(LISTED, updated_at=MONDAY)),
                                 fetched=failed)
        decision, = saved["decisions"]
        self.assertEqual(decision["full_text"], "The application is dismissed.")
        self.assertTrue(decision[enrich.REFRESH_FLAG])
        self.assertNotIn("_enrichment_error", decision)

    def test_a_limit_spreads_the_refresh_over_several_runs(self):
        paths = [LISTED, DELISTED, OTHER]
        _, saved = self.run_main(database(*[listed(p, FRIDAY) for p in paths]),
                                 database(*[record(p, updated_at=MONDAY) for p in paths]),
                                 fetched=self.NEWER, args=["--max-refresh", "1"])
        self.assertEqual(self.fetches.call_count, 1)
        self.assertEqual(sum(1 for d in saved["decisions"] if d.get(enrich.REFRESH_FLAG)), 2)

    def test_a_limit_never_holds_back_a_decision_with_no_text(self):
        _, saved = self.run_main(database(listed(LISTED, FRIDAY), listed(OTHER, FRIDAY)),
                                 database(record(LISTED, updated_at=MONDAY)),
                                 fetched=self.NEWER, args=["--max-refresh", "0"])
        fetched_paths = [call.args[0] for call in self.fetches.call_args_list]
        self.assertEqual(fetched_paths, [OTHER])


class TestAStubIsNotTheText(unittest.TestCase):
    """For some decisions published as a PDF, GOV.UK holds a line or two where
    the text should be: the title, a file name, the heading of the first page.
    It was taken as the decision's text, so the PDF was never read."""

    def read(self, text, pdfs=()):
        with mock.patch.object(enrich.time, "sleep"):
            return enrich.process_decision(LISTED, Session(Response(200, document(text, pdfs))))

    def test_a_line_held_beside_a_pdf_is_not_taken_as_the_text(self):
        fields = self.read(TITLE_LINE, [PDF])
        self.assertEqual(fields["full_text"], "")
        self.assertEqual(fields["pdf_urls"], [PDF])

    def test_nor_is_the_heading_of_the_first_page(self):
        fields = self.read(FIRST_PAGE_HEADING, [PDF])
        self.assertEqual(fields["full_text"], "")
        self.assertNotIn("application_type", fields)

    def test_a_decision_given_in_full_is_taken_though_it_has_a_pdf(self):
        self.assertEqual(self.read(A_DECISION, [PDF])["full_text"], A_DECISION)

    def test_a_short_text_is_kept_where_there_is_no_pdf_to_read(self):
        self.assertEqual(self.read(FIRST_PAGE_HEADING)["full_text"], FIRST_PAGE_HEADING)


class TestStubRun(EnrichmentRun, unittest.TestCase):
    """The whole run, for decisions GOV.UK holds only a stub of."""

    FROM_THE_PDF = "The Tribunal, having read the PDF, determines as follows. " * 30

    def test_text_read_from_the_pdf_survives_a_refresh_that_brings_a_stub(self):
        # 17 decisions lost their text this way on 15 December 2026. The stub
        # replaced the text of the PDF, the PDF fetcher passed over a decision
        # that had text, and the extractor dropped the stub as too short.
        held = record(LISTED, updated_at=MONDAY, full_text=self.FROM_THE_PDF,
                      text_source="pdf", pdf_urls=[PDF])
        _, saved = self.run_main(database(listed(LISTED, FRIDAY)), database(held),
                                 documents={LISTED: document(TITLE_LINE, [PDF])})
        decision, = saved["decisions"]
        self.assertEqual(decision["full_text"], self.FROM_THE_PDF)
        self.assertEqual(decision["text_source"], "pdf")
        self.assertNotIn(enrich.REFRESH_FLAG, decision)

    def test_a_new_decision_with_a_stub_is_left_for_its_pdf_to_be_read(self):
        # fetch_pdfs.py reads the PDF of any decision that has one and no text.
        _, saved = self.run_main(database(listed(LISTED, FRIDAY)), database(),
                                 documents={LISTED: document(TITLE_LINE, [PDF])})
        decision, = saved["decisions"]
        self.assertFalse(decision["full_text"])
        self.assertEqual(decision["pdf_urls"], [PDF])

    def test_a_stub_an_earlier_run_took_as_text_is_fetched_again(self):
        # Nothing about the decision has changed at GOV.UK, so nothing else
        # would fetch it, and it would keep the stub for good.
        held = record(LISTED, updated_at=MONDAY, full_text=FIRST_PAGE_HEADING, pdf_urls=[PDF])
        _, saved = self.run_main(database(listed(LISTED, MONDAY)), database(held),
                                 documents={LISTED: document(FIRST_PAGE_HEADING, [PDF])})
        decision, = saved["decisions"]
        self.assertFalse(decision["full_text"])

    def test_a_short_text_read_from_the_pdf_is_no_stub(self):
        # A notice of a few lines, read from its PDF. Fetching it again would
        # find nothing at GOV.UK and throw away what the PDF gave.
        held = record(LISTED, updated_at=MONDAY, full_text="The application is withdrawn. " * 5,
                      text_source="pdf", pdf_urls=[PDF])
        _, saved = self.run_main(database(listed(LISTED, MONDAY)), database(held),
                                 documents={LISTED: document("", [PDF])})
        self.fetches.assert_not_called()
        self.assertEqual(saved["decisions"][0]["full_text"], held["full_text"])


if __name__ == "__main__":
    unittest.main()
