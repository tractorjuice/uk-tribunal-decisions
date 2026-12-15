#!/usr/bin/env python3
"""Unit tests for the England index scraper.

Run with `python3 scripts/test_scrape_tribunal_decisions.py`. No network: the
GOV.UK Search API is a stand-in.

The crawl stopped quietly when a batch came back empty and wrote whatever it
had, over the index already on disk. A decision missing from the index is what
the enricher asks GOV.UK about as possibly withdrawn, so a short index has to
stop the run, not pass for a complete one.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scrape_tribunal_decisions as scraper  # noqa: E402


def result(n):
    """A Search API result for an invented decision."""
    return {
        "title": f"{n} Example Road, London: LON/00AA/LSC/2020/{n:04d}",
        "link": f"/residential-property-tribunal-decisions/{n}-example-road-lon-00aa-lsc-2020-{n:04d}",
        "public_timestamp": "2020-01-01T00:00:00Z",
        "tribunal_decision_category": "leasehold-disputes-management",
        "tribunal_decision_decision_date": "2020-01-01",
    }


class SearchApi:
    """Stands in for fetch_batch. `crawls` holds what the index looks like on
    each crawl in turn: a list of results, or a function of (start, count).
    The last one is served for any further crawl."""

    def __init__(self, *crawls, totals=None):
        self.crawls = list(crawls)
        self.totals = totals  # the total reported on each request, in order
        self.crawl = -1
        self.requests = []

    def __call__(self, start, count, session):
        self.requests.append((start, count))
        if start == 0 and count == 1 and len(self.requests) > 1 and self.after_crawl:
            self.after_crawl = False  # the check at the end of a crawl
        elif start == 0 and count == 1:
            self.crawl = min(self.crawl + 1, len(self.crawls) - 1)
            self.after_crawl = True
        index = self.crawls[max(self.crawl, 0)]
        if callable(index):
            return index(start, count)
        total = self.totals.pop(0) if self.totals else len(index)
        return {"total": total, "results": index[start:start + count]}

    after_crawl = False


def crawl(api, batch_size=2):
    with mock.patch.object(scraper, "fetch_batch", api), \
         mock.patch.object(scraper.time, "sleep"), \
         contextlib.redirect_stdout(io.StringIO()):
        return scraper.scrape_all_decisions(batch_size=batch_size)


class TestCrawl(unittest.TestCase):

    def test_a_complete_crawl_returns_every_decision(self):
        db = crawl(SearchApi([result(n) for n in range(5)]))
        self.assertEqual(len(db["decisions"]), 5)
        self.assertEqual(db["metadata"]["total_decisions"], 5)

    def test_an_empty_batch_before_the_end_stops_the_run(self):
        def cut_short(start, count):
            every = [result(n) for n in range(6)]
            return {"total": 6, "results": every[start:start + count] if start < 2 else []}

        with self.assertRaises(SystemExit):
            crawl(SearchApi(cut_short))

    def test_a_crawl_short_of_the_reported_total_stops_the_run(self):
        def one_missing(start, count):
            every = [result(n) for n in range(5)]
            return {"total": 6, "results": every[start:start + count]}

        with self.assertRaises(SystemExit):
            crawl(SearchApi(one_missing))

    def test_an_index_reported_as_empty_stops_the_run(self):
        with self.assertRaises(SystemExit):
            crawl(SearchApi([]))

    def test_a_decision_returned_twice_means_the_crawl_is_run_again(self):
        # The windows moved under the crawl: one decision came back twice and
        # another was skipped.
        shifted = [result(0), result(1), result(1), result(3)]
        settled = [result(n) for n in range(4)]
        api = SearchApi(shifted, settled)
        db = crawl(api)
        self.assertEqual(sorted(d["url"] for d in db["decisions"]),
                         sorted(scraper.BASE_URL + result(n)["link"] for n in range(4)))

    def test_an_index_that_changed_during_the_crawl_is_crawled_again(self):
        # Four decisions when the crawl started, five when it finished.
        grown = [result(n) for n in range(5)]
        api = SearchApi(grown[:4], grown, totals=[4, 4, 4, 5])
        db = crawl(api)
        self.assertEqual(len(db["decisions"]), 5)

    def test_it_gives_up_after_a_few_crawls(self):
        api = SearchApi([result(0), result(0)])
        with self.assertRaises(SystemExit):
            crawl(api)
        crawls_started = sum(1 for r in api.requests if r == (0, 1)) / 2
        self.assertLessEqual(crawls_started, scraper.CRAWL_ATTEMPTS)


class TestIndexEntry(unittest.TestCase):

    def test_the_api_is_asked_when_each_decision_last_changed(self):
        self.assertIn("updated_at", scraper.FIELDS)

    def test_the_entry_keeps_when_gov_uk_last_changed_the_decision(self):
        # The enricher fetches a decision again when this moves.
        entry = scraper.process_result({**result(1), "updated_at": "2026-12-11T16:30:00.000+00:00"})
        self.assertEqual(entry["updated_at"], "2026-12-11T16:30:00.000+00:00")


class TestRun(unittest.TestCase):
    """main(), with the index on disk in a temporary directory."""

    def run_main(self, api, existing, *args):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "tribunal_decisions.json"
            if existing is not None:
                output.write_text(json.dumps(existing), encoding="utf-8")
            argv = ["scrape", "--output", str(output), "--batch-size", "50", *args]
            stopped = None
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(scraper, "fetch_batch", api), \
                 mock.patch.object(scraper.time, "sleep"), \
                 contextlib.redirect_stdout(io.StringIO()):
                try:
                    scraper.main()
                except SystemExit as exc:
                    stopped = exc
            written = json.loads(output.read_text(encoding="utf-8")) if output.exists() else None
            return stopped, written

    def index_of(self, count):
        return {"metadata": {}, "decisions": [{"url": f"https://www.gov.uk/{n}"}
                                              for n in range(count)]}

    def test_an_incomplete_crawl_leaves_the_index_on_disk_alone(self):
        def cut_short(start, count):
            return {"total": 200, "results": [result(n) for n in range(50)] if start == 0 else []}

        before = self.index_of(200)
        stopped, written = self.run_main(SearchApi(cut_short), before)
        self.assertTrue(stopped and stopped.code)
        self.assertEqual(written, before)

    def test_an_index_that_has_lost_many_decisions_is_not_written(self):
        # A crawl that agrees with the API can still be wrong, if the API is.
        before = self.index_of(200)
        stopped, written = self.run_main(SearchApi([result(n) for n in range(100)]), before)
        self.assertTrue(stopped and stopped.code)
        self.assertEqual(written, before)

    def test_it_is_written_when_the_loss_is_allowed(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(100)]),
                                         self.index_of(200), "--allow-shrink")
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 100)

    def test_a_few_withdrawn_decisions_do_not_hold_the_index_back(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(197)]),
                                         self.index_of(200))
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 197)

    def test_a_first_crawl_needs_no_index_on_disk(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(3)]), None)
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 3)


if __name__ == "__main__":
    unittest.main()
