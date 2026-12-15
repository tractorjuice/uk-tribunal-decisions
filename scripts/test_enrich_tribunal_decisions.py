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


class TestEnrichmentRun(unittest.TestCase):
    """The whole run, with the network replaced."""

    def run_main(self, index, enriched, statuses):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.json")
            output_path = os.path.join(tmp, "full.json")
            with open(index_path, "w", encoding="utf-8") as f:
                json.dump(index, f)
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(enriched, f)
            argv = ["enrich", "--input", index_path, "--output", output_path]
            fetched = {"_status": "fetched", "full_text": "The appeal is allowed.",
                       "attachments": [], "pdf_urls": [], "content_id": "x"}
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(enrich, "source_status",
                                   side_effect=lambda path, session: statuses[path]), \
                 mock.patch.object(enrich, "process_decision", return_value=dict(fetched)), \
                 contextlib.redirect_stdout(io.StringIO()):
                code = enrich.main()
            with open(output_path, encoding="utf-8") as f:
                return code, json.load(f)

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


if __name__ == "__main__":
    unittest.main()
